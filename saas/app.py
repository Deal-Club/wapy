"""API FastAPI de la plateforme Wapy.

P1 : auth + webhook multi-tenant.
P2 : endpoints d'onboarding (config, modèle Excel, import xlsx, WhatsApp connect/qr/status).
"""
import asyncio
import io
import logging
import os
import random
import sys
import uuid
from datetime import datetime, timedelta

from fastapi import BackgroundTasks, Body, Depends, FastAPI, Header, HTTPException, Request, UploadFile, File
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, EmailStr

MEDIA_DIR = os.environ.get("MEDIA_DIR", "media")
OTP_TTL = timedelta(minutes=15)
PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://wapy.51.210.108.173.sslip.io")
logger = logging.getLogger("wapy.saas")

# Issues de `handle_message` qui n'envoient RIEN au client : après elles, il faut
# retirer l'indicateur « écrit… », sinon il reste affiché sans réponse derrière.
_STATUTS_MUETS = {
    "ignored", "duplicate", "handback", "staff-idle", "relayed",
    "handed_off", "optout", "forwarded", "blocked",
}


def _sans_erreur(fn, *args):
    """Exécute un effet de bord cosmétique sans jamais propager son échec."""
    try:
        return fn(*args)
    except Exception:
        logger.debug("Indicateur d'écriture indisponible", exc_info=True)
        return None


# Limiteur de débit en mémoire pour le chat public du widget (anti-abus / coût LLM).
_WIDGET_HITS: dict = {}
_WIDGET_WINDOW = 60.0
_WIDGET_MAX = 12  # messages / minute / clé de session


def _widget_rate_ok(key: str) -> bool:
    import time as _t
    now = _t.time()
    hits = [t for t in _WIDGET_HITS.get(key, []) if now - t < _WIDGET_WINDOW]
    if len(hits) >= _WIDGET_MAX:
        _WIDGET_HITS[key] = hits
        return False
    hits.append(now)
    _WIDGET_HITS[key] = hits
    return True

from saas.db import SessionLocal, init_db
from saas import auth, config_repo, costs, debit, models, phone, pont, sectors, suppression, telegram, usage, wa
from saas.bot import process_incoming
from saas.debounce import Regroupeur, fusionner
from saas.store_db import DbStore

# Générateur du modèle Excel (dossier tools/).
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from generate_fiche_xlsx import build_workbook  # noqa: E402

WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "http://api:8000/webhook")


# --- Schémas ---
class SignupIn(BaseModel):
    email: EmailStr
    password: str
    resto_nom: str


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class AiGenIn(BaseModel):
    sector: str = ""
    description: str = ""


class SettingsIn(BaseModel):
    staff_numbers: str | None = None
    staff_inbound_ids: str | None = None
    wapy_model: str | None = None


class ReplyIn(BaseModel):
    chat_id: str
    text: str


class CloseIn(BaseModel):
    chat_id: str


class StaffVerifyStartIn(BaseModel):
    number: str
    dialcode: str = ""


class StaffVerifyConfirmIn(BaseModel):
    code: str


class StaffExcludeIn(BaseModel):
    chat_id: str


class InviteIn(BaseModel):
    email: EmailStr
    phone: str = ""
    dialcode: str = ""


class ChangePasswordIn(BaseModel):
    new_password: str


class MotDePasseOublieIn(BaseModel):
    email: EmailStr


class ReinitialiserIn(BaseModel):
    token: str
    mot_de_passe: str


class AdminTenantIn(BaseModel):
    plan: str | None = None
    status: str | None = None
    wapy_model: str | None = None


class SubscribeIn(BaseModel):
    plan: str
    addons: list[str] = []


class AddonIn(BaseModel):
    addon: str


# --- Helpers config ---
def parse_workbook(data: bytes) -> dict:
    """Parse un .xlsx en config JSON flexible.

    'Infos' (2 colonnes) -> infos[{label,value}] ; 'FAQ' -> faq ;
    tout autre onglet (hors 'Lisez-moi') -> une table avec ses en-têtes comme colonnes.
    """
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)

    def sheet_rows(name):
        out = []
        for row in wb[name].iter_rows(values_only=True):
            out.append([("" if c is None else str(c)).strip() for c in row])
        return out

    infos, faq, tables = [], [], []
    for name in wb.sheetnames:
        low = name.strip().lower()
        if low in ("lisez-moi", "lisezmoi", "readme"):
            continue
        rows = sheet_rows(name)
        if not rows:
            continue
        header = rows[0]
        body = rows[1:]
        if low == "infos":
            infos = [{"label": r[0], "value": r[1] if len(r) > 1 else ""} for r in body if r and r[0]]
        elif low == "faq":
            faq = [{"question": r[0], "reponse": r[1] if len(r) > 1 else ""} for r in body if r and r[0]]
        else:
            cols = [h for h in header if h] or [f"Col{i+1}" for i in range(len(header))]
            trows = []
            for r in body:
                if not any(r):
                    continue
                trows.append({cols[i]: (r[i] if i < len(r) else "") for i in range(len(cols))})
            tables.append({"name": name, "columns": cols, "rows": trows})
    return {"infos": infos, "tables": tables, "faq": faq, "consignes": []}


def create_app(session_factory=None, channel_factory=None, brain=None, wa_module=None, ai_generate=None, ai_learn=None, vision_analyze=None, transcribe=None, init=False):
    app = FastAPI(title="Wapy Platform")
    sf = session_factory or SessionLocal
    # Exposée pour les tests, qui préparent l'état d'un compte (adresse
    # vérifiée, par exemple) sans rejouer tout le parcours e-mail.
    app.state.session_factory = sf
    wam = wa_module or wa
    # Tampon des messages en rafale, propre à cette application (un seul worker
    # uvicorn : l'état en mémoire suffit et reste cohérent).
    regroupeur = Regroupeur(echelle=float(os.environ.get("WAPY_REGROUPEMENT", "1")))

    # Fichiers média (images des catalogues) servis publiquement + accessibles à WAHA.
    os.makedirs(MEDIA_DIR, exist_ok=True)
    app.mount("/media", StaticFiles(directory=MEDIA_DIR), name="media")

    if init:
        # Sans configuration, Python n'émet qu'à partir de WARNING via son handler
        # de dernier recours, et sans horodatage ni niveau : les `logger.info` du
        # bot (message entrant, message écarté) n'atteignaient jamais les logs.
        logging.basicConfig(
            level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            format="%(asctime)s %(levelname)s %(name)s : %(message)s",
            force=True,
        )

        @app.on_event("startup")
        def _startup():
            init_db()
            # Telegram rappelle cette URL quand l'opérateur presse un bouton.
            # Au mieux : sans bot configuré, rien ne se passe.
            try:
                telegram.installer_webhook(f"{PUBLIC_URL}/telegram/webhook")
            except Exception:
                logger.exception("Telegram : installation du webhook impossible")
            # Sessions de pont ouvertes avant `message.ack` : on leur demande
            # les accusés de remise. Au mieux, en arrière-plan.
            import threading

            def _aligner_sessions_pont():
                s = sf()
                try:
                    for a in s.query(models.PontApp).filter(models.PontApp.session_name != "").all():
                        issue = wam.aligner_webhooks_pont(a.session_name, WEBHOOK_URL)
                        if issue != "deja-a-jour":
                            logger.info("Pont %s : webhooks WAHA %s", a.session_name, issue)
                finally:
                    s.close()

            threading.Thread(target=_aligner_sessions_pont, daemon=True).start()

        @app.on_event("startup")
        async def _start_health():
            import asyncio
            from saas.health import run_health_loop
            asyncio.create_task(run_health_loop(sf, wam))

    def db():
        s = sf()
        try:
            yield s
        finally:
            s.close()

    # --- Limitation de débit des routes d'authentification ---
    #
    # Une seule instance par application. Les bornes sont larges pour une
    # personne et étroites pour une boucle : dix mots de passe en dix minutes
    # sur une même adresse, c'est quelqu'un qui cherche ; trois demandes de
    # réinitialisation par heure, c'est déjà beaucoup pour une boîte mail.
    limiteur = debit.Limiteur()

    def _borner(request: Request, nom: str, ip: tuple[int, int] | None = None,
                cle: str = "", par_cle: tuple[int, int] | None = None) -> None:
        attentes = []
        if ip:
            attentes.append(limiteur.verifier(f"{nom}:ip:{debit.ip_client(request)}", *ip))
        if cle and par_cle:
            attentes.append(limiteur.verifier(f"{nom}:cle:{cle.strip().lower()}", *par_cle))
        attente = max(attentes, default=0.0)
        if attente > 0:
            secondes = int(attente) + 1
            raise HTTPException(
                status_code=429,
                detail=f"Trop de tentatives. Réessayez dans {secondes} s.",
                headers={"Retry-After": str(secondes)},
            )

    DIX_MIN, UNE_HEURE = 600, 3600

    def _decode(authorization):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="token manquant")
        try:
            return auth.decode_token(authorization[7:])
        except Exception:
            raise HTTPException(status_code=401, detail="token invalide")

    def current_tenant(authorization: str = Header(None), s=Depends(db)):
        tenant = s.get(models.Tenant, _decode(authorization).get("tid"))
        if not tenant:
            raise HTTPException(status_code=401, detail="tenant introuvable")
        return tenant

    def claims(authorization: str = Header(None)) -> dict:
        return _decode(authorization)

    def current_user(authorization: str = Header(None), s=Depends(db)):
        d = _decode(authorization)
        user = s.get(models.User, d.get("uid"))
        if not user:
            raise HTTPException(status_code=401, detail="utilisateur introuvable")
        if not auth.session_valide(d, user):
            raise HTTPException(status_code=401, detail="session révoquée")
        return user

    def require_owner(user=Depends(current_user)):
        if user.role != "owner" and not auth.is_admin(user.email):
            raise HTTPException(status_code=403, detail="Réservé au propriétaire du compte")
        return user

    def require_admin(user=Depends(current_user)):
        if not auth.is_admin(user.email):
            raise HTTPException(status_code=403, detail="Accès administrateur requis")
        return user

    def owner_tenant(tenant=Depends(current_tenant), user=Depends(current_user)):
        """Tenant courant, mais réservé au propriétaire (les agents ne configurent pas)."""
        if user.role != "owner" and not auth.is_admin(user.email):
            raise HTTPException(status_code=403, detail="Réservé au propriétaire du compte")
        return tenant

    # --- Santé ---
    @app.get("/health")
    def health():
        return {"status": "ok", "service": "Wapy Platform"}

    # --- Auth ---
    def _ouvrir_etablissement(s, email: str, password: str, resto_nom: str):
        """Compte + établissement + essai gratuit. Commun au formulaire et à Google."""
        from saas import billing
        user, tenant = auth.signup(s, email, password, resto_nom)
        # Essai gratuit de 30 jours (tout inclus) à l'inscription.
        s.add(models.Subscription(
            tenant_id=tenant.id, plan="", addons=[], status="trial",
            current_period_end=datetime.utcnow() + timedelta(days=billing.TRIAL_DAYS),
        ))
        # L'essai tourne sur le modèle annoncé par TRIAL_ENT, et non sur le défaut
        # de la colonne (le moins cher). Ces trente jours sont ceux qui décident de
        # l'abonnement : les faire tourner sur le modèle le plus faible, c'est se
        # juger sur son plus mauvais jour. Le volume d'un essai est négligeable.
        tenant.wapy_model = billing.TRIAL_ENT["model"] or tenant.wapy_model
        s.commit()
        return user, tenant

    # --- Vérification de l'adresse ---
    #
    # Sans elle, n'importe qui ouvre un compte au nom d'autrui. Le compte existe
    # dès l'inscription (on peut préparer sa fiche), mais rien de ce qui engage
    # un numéro WhatsApp ou une clé d'API n'est possible avant le clic.

    def _envoyer_verification(espace: str, compte) -> bool:
        from saas import notify
        token = auth.sign_verification(espace, compte.id, compte.email)
        url = f"{PUBLIC_URL}/auth/verifier?token={token}"
        quoi = "générer votre clé d'API" if espace == "pont" else "connecter votre numéro WhatsApp"
        lignes = [
            f"Confirmez que cette adresse est bien la vôtre pour {quoi}.",
            "Le lien est valable trois jours.",
            "Si vous n'avez pas ouvert de compte Wapy, ignorez cet e-mail.",
        ]
        ok = notify.send_email(
            compte.email,
            "Wapy — confirmez votre adresse",
            "Confirmez votre adresse\n\n" + "\n".join(lignes) + f"\n\n{url}\n",
            notify.render_email("Confirmez votre adresse", "Bienvenue sur Wapy.", lignes, "Confirmer mon adresse", url),
        )
        if not ok:
            logger.error("E-mail de vérification non envoyé (%s, %s)", espace, auth.masquer_email(compte.email))
        return ok

    def _exiger_verification(compte) -> None:
        if not auth.est_verifie(compte):
            raise HTTPException(status_code=403, detail="email-non-verifie")

    @app.get("/auth/verifier")
    def verifier_adresse(token: str = "", s=Depends(db)):
        trouve = auth.compte_pour_verification(s, token)
        if not trouve:
            return RedirectResponse(f"{PUBLIC_URL}/login?verifie=erreur", status_code=302)
        espace, compte = trouve
        if not compte.email_verifie_le:
            compte.email_verifie_le = datetime.utcnow()
            s.commit()
        page = "/developpeurs/console" if espace == "pont" else "/dashboard"
        return RedirectResponse(f"{PUBLIC_URL}{page}?verifie=1", status_code=302)

    @app.post("/auth/verification/renvoyer")
    def renvoyer_verification(request: Request, authorization: str = Header(None), s=Depends(db)):
        """Accepte la session de l'un ou l'autre espace : le bandeau qui appelle
        cette route ne sait pas dans lequel il est affiché."""
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="token manquant")
        brut = authorization[7:].strip()
        compte = pont.app_pour_token(s, brut)
        espace = "pont"
        if not compte:
            try:
                d = auth.decode_token(brut)
            except Exception:
                raise HTTPException(status_code=401, detail="token invalide")
            compte = s.get(models.User, d.get("uid"))
            espace = "etablissement"
            if not compte or not auth.session_valide(d, compte):
                raise HTTPException(status_code=401, detail="session révoquée")
        if auth.est_verifie(compte):
            return {"status": "deja-verifie"}
        _borner(request, "verif", cle=f"{espace}:{compte.id}", par_cle=(3, UNE_HEURE))
        _envoyer_verification(espace, compte)
        return {"status": "envoye"}

    @app.post("/auth/signup")
    def signup(request: Request, body: SignupIn, fond: BackgroundTasks, s=Depends(db)):
        _borner(request, "signup", ip=(10, UNE_HEURE))
        try:
            user, tenant = _ouvrir_etablissement(s, body.email, body.password, body.resto_nom)
        except auth.SignupError as e:
            raise HTTPException(status_code=400, detail=str(e))
        _envoyer_verification("etablissement", user)
        # Après la réponse : l'inscrit n'attend pas que Telegram réponde.
        fond.add_task(telegram.inscription_etablissement, user, tenant)
        return {"token": auth.token_pour(user), "tenant": {"id": tenant.id, "name": tenant.name}}

    @app.post("/auth/login")
    def login(request: Request, body: LoginIn, s=Depends(db)):
        _borner(request, "login", ip=(30, DIX_MIN), cle=body.email, par_cle=(10, DIX_MIN))
        user = auth.authenticate(s, body.email, body.password)
        if not user:
            # Le journal dit pourquoi, sans livrer l'adresse ni le mot de passe.
            # Le 12/09/2026, douze refus d'affilée sur cette route venaient d'un
            # développeur qui se connectait ici avec son compte de pont : sans
            # cette ligne, rien ne le distinguait d'une faute de frappe.
            comptes = dict(auth.comptes_par_email(s, body.email))
            if "etablissement" in comptes:
                raison = "mot de passe incorrect"
            elif "pont" in comptes:
                raison = "compte développeur (pont), pas d'établissement"
            else:
                raison = "compte inconnu"
            logger.warning("Connexion refusée pour %s : %s", auth.masquer_email(body.email), raison)
            raise HTTPException(status_code=401, detail="identifiants invalides")
        return {"token": auth.token_pour(user)}

    # --- Mot de passe oublié ---
    #
    # Une seule route pour les deux espaces : la personne qui a oublié son mot de
    # passe ne sait pas toujours si elle tient un établissement ou un compte de
    # pont, et n'a pas à le savoir. Chaque compte trouvé reçoit son propre lien.

    @app.post("/auth/mot-de-passe-oublie")
    def mot_de_passe_oublie(request: Request, body: MotDePasseOublieIn, s=Depends(db)):
        from saas import notify
        _borner(request, "oubli", ip=(10, UNE_HEURE), cle=body.email, par_cle=(3, UNE_HEURE))
        for espace, compte in auth.comptes_par_email(s, body.email):
            token = auth.sign_reset(espace, compte.id, compte.password_hash)
            url = f"{PUBLIC_URL}/reinitialiser?token={token}"
            quoi = "la console développeurs" if espace == "pont" else "le tableau de bord de votre assistant"
            lignes = [
                f"Ce lien ouvre {quoi} et vous laisse choisir un nouveau mot de passe.",
                "Il est valable une heure et ne sert qu'une fois.",
                "Si vous n'êtes pas à l'origine de cette demande, ignorez cet e-mail : votre mot de passe reste inchangé.",
            ]
            envoye = notify.send_email(
                compte.email,
                "Wapy — réinitialiser votre mot de passe",
                "Réinitialiser votre mot de passe Wapy\n\n" + "\n".join(lignes) + f"\n\n{url}\n",
                notify.render_email("Réinitialiser votre mot de passe", "Vous avez demandé un nouveau mot de passe.",
                                    lignes, "Choisir un nouveau mot de passe", url),
            )
            if not envoye:
                logger.error("E-mail de réinitialisation non envoyé (%s, %s)", espace, auth.masquer_email(compte.email))
        # Toujours la même réponse : elle ne dit pas si l'adresse a un compte.
        return {"status": "ok"}

    @app.post("/auth/reinitialiser")
    def reinitialiser(request: Request, body: ReinitialiserIn, s=Depends(db)):
        _borner(request, "reinit", ip=(20, UNE_HEURE))
        if len(body.mot_de_passe or "") < 8:
            raise HTTPException(status_code=400, detail="Mot de passe de 8 caractères au minimum.")
        trouve = auth.compte_pour_reset(s, body.token)
        if not trouve:
            raise HTTPException(status_code=400, detail="Ce lien n'est plus valable. Demandez-en un nouveau.")
        espace, compte = trouve
        compte.password_hash = auth.hash_password(body.mot_de_passe)
        # Qui réinitialise son mot de passe veut que les sessions ouvertes
        # ailleurs, peut-être par quelqu'un d'autre, tombent avec l'ancien.
        auth.revoquer_sessions(compte)
        # Le lien a été reçu à cette adresse : elle est vérifiée de fait.
        compte.email_verifie_le = compte.email_verifie_le or datetime.utcnow()
        if espace == "etablissement":
            compte.must_change_password = False
            token = auth.token_pour(compte)
        else:
            token = pont.token_pour(compte)
        s.commit()
        return {"token": token, "espace": espace}

    # --- Connexion Google ---
    #
    # Deux routes, pas de session intermédiaire : l'espace demandé voyage dans
    # le `state` signé, et le jeton de session repart dans le fragment de l'URL
    # (`#token=`), que le navigateur n'envoie ni au serveur ni dans les journaux.

    # Le `state` est signé, mais une signature valide ne dit pas QUI a lancé le
    # flux. Un cookie posé au départ et relu au retour lie le flux au navigateur
    # qui l'a commencé : le retour d'un flux lancé par un tiers est refusé.
    COOKIE_NONCE = "wapy_google_nonce"

    @app.get("/auth/google")
    def google_debut(espace: str = "etablissement"):
        import secrets as _secrets
        from saas import google_login
        if not google_login.enabled():
            raise HTTPException(status_code=503, detail="Connexion Google non configurée (opérateur)")
        nonce = _secrets.token_urlsafe(32)
        state = auth.sign_state(0, 0, google_login.purpose(espace), nonce=nonce)
        rep = RedirectResponse(google_login.auth_url(state), status_code=302)
        rep.set_cookie(COOKIE_NONCE, nonce, max_age=auth.STATE_TTL, httponly=True, samesite="lax",
                       secure=PUBLIC_URL.startswith("https://"), path="/auth/google")
        return rep

    def _state_valide(state: str, purpose: str, nonce: str) -> bool:
        try:
            d = auth.verify_state(state, purpose)
        except Exception:
            return False
        return bool(nonce) and d.get("nonce") == nonce

    @app.get("/auth/google/callback")
    def google_fin(request: Request, fond: BackgroundTasks, code: str = "", state: str = "", s=Depends(db)):
        from saas import google_login
        nonce = request.cookies.get(COOKIE_NONCE, "")
        espace = next((e for e in google_login.ESPACES if _state_valide(state, google_login.purpose(e), nonce)), None)
        try:
            if not espace:
                raise ValueError("state invalide ou flux lancé depuis un autre navigateur")
            tokens = google_login.exchange_code(code)
            p = google_login.profil(tokens.get("access_token", ""))
            email = (p.get("email") or "").strip().lower()
            if not email or not p.get("verified_email", p.get("email_verified")):
                raise ValueError("adresse Google absente ou non vérifiée")
            nom = (p.get("name") or email.split("@", 1)[0]).strip()
            comptes = dict(auth.comptes_par_email(s, email))
            if espace == "pont":
                compte = comptes.get("pont")
                if not compte:
                    compte = pont.inscrire(s, nom, email, auth.gen_password(24))
                    fond.add_task(telegram.inscription_pont, compte)
            else:
                compte = comptes.get("etablissement")
                if not compte:
                    compte, tenant_neuf = _ouvrir_etablissement(s, email, auth.gen_password(24), nom)
                    fond.add_task(telegram.inscription_etablissement, compte, tenant_neuf)
            if not auth.est_verifie(compte):
                # Google atteste l'adresse. Si le compte existait sans avoir été
                # vérifié, il a pu être ouvert par un tiers au nom de cette
                # personne : le mot de passe posé alors et les sessions ouvertes
                # avec ne valent plus rien. Le compte est à qui détient l'adresse.
                compte.password_hash = auth.hash_password(auth.gen_password(24))
                auth.revoquer_sessions(compte)
                compte.email_verifie_le = datetime.utcnow()
                if espace == "etablissement":
                    compte.must_change_password = False
            s.commit()
            token = pont.token_pour(compte) if espace == "pont" else auth.token_pour(compte)
            rep = RedirectResponse(f"{PUBLIC_URL}/connexion-google#token={token}&espace={espace}", status_code=302)
        except Exception:
            logger.exception("Échec de la connexion Google")
            page = "/developpeurs" if espace == "pont" else "/login"
            rep = RedirectResponse(f"{PUBLIC_URL}{page}?google=erreur", status_code=302)
        rep.delete_cookie(COOKIE_NONCE, path="/auth/google")
        return rep

    @app.get("/api/me")
    def me(user=Depends(current_user), d=Depends(claims), s=Depends(db)):
        tenant = s.get(models.Tenant, user.tenant_id)
        out = {
            "email": user.email,
            "role": user.role,
            "is_admin": auth.is_admin(user.email),
            "must_change_password": bool(user.must_change_password),
            "email_verifie": auth.est_verifie(user),
            "tenant": {"id": tenant.id, "name": tenant.name} if tenant else None,
        }
        # Renouvellement glissant : un jeton d'un jour ou plus est remplacé, le
        # navigateur range le nouveau. Qui revient régulièrement reste connecté.
        if auth.a_renouveler(d):
            out["token_renouvele"] = auth.token_pour(user)
        return out

    @app.post("/api/change-password")
    def change_password(body: ChangePasswordIn, user=Depends(current_user), s=Depends(db)):
        if len(body.new_password or "") < 6:
            raise HTTPException(status_code=400, detail="Mot de passe trop court (6 caractères minimum)")
        auth.revoquer_sessions(user)
        auth.set_password(s, user, body.new_password)
        # Les autres sessions tombent avec l'ancien mot de passe ; celle-ci
        # continue avec un jeton neuf.
        return {"status": "changed", "token": auth.token_pour(user)}

    @app.post("/api/sessions/revoquer")
    def revoquer_sessions(user=Depends(current_user), s=Depends(db)):
        """Déconnexion de partout : tout jeton émis jusqu'ici est refusé."""
        auth.revoquer_sessions(user)
        s.commit()
        return {"token": auth.token_pour(user)}

    # --- Équipe (owner invite des agents) ---
    @app.get("/api/team")
    def list_team(user=Depends(require_owner), s=Depends(db)):
        rows = s.query(models.User).filter_by(tenant_id=user.tenant_id).order_by(models.User.id).all()
        return {"members": [{"id": u.id, "email": u.email, "role": u.role} for u in rows]}

    @app.post("/api/team/invite")
    def invite_member(body: InviteIn, user=Depends(require_owner), s=Depends(db)):
        tenant = s.get(models.Tenant, user.tenant_id)
        ent = _entitlements(tenant, s)
        lim = ent["limits"].get("agents", 0)
        if lim:  # 0 = illimité
            agents = s.query(models.User).filter_by(tenant_id=user.tenant_id, role="agent").count()
            if agents >= lim:
                raise HTTPException(status_code=403, detail=f"Limite de {lim} agent(s) atteinte (votre abonnement)")
        pw = auth.gen_password()
        try:
            agent = auth.create_agent(s, user.tenant_id, body.email, pw, must_change=True)
        except auth.SignupError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # Envoi des identifiants sur le WhatsApp de l'invité (via la session du tenant).
        sent = False
        if body.phone.strip():
            channel = (channel_factory or wam.channel_for)(tenant)
            jid = None
            for num in phone.candidate_numbers(body.phone, body.dialcode):
                if hasattr(channel, "resolve_chat_id"):
                    jid = channel.resolve_chat_id(num)
                jid = jid or (num + "@c.us")
                if jid:
                    break
            msg = (
                f"Bonjour 👋 Vous avez été ajouté(e) comme agent sur Wapy pour "
                f"« {tenant.name} ».\n\n"
                f"Connexion : {PUBLIC_URL}/login\n"
                f"Email : {agent.email}\n"
                f"Mot de passe provisoire : {pw}\n\n"
                "Vous devrez le changer à votre première connexion. 🔒"
            )
            try:
                channel.send_text(jid, msg)
                sent = True
            except Exception:
                sent = False
        # Le mot de passe est renvoyé au propriétaire en secours (si l'envoi WhatsApp échoue).
        return {"id": agent.id, "email": agent.email, "role": agent.role, "password": pw, "sent": sent}

    @app.delete("/api/team/{uid}")
    def remove_member(uid: int, user=Depends(require_owner), s=Depends(db)):
        target = s.get(models.User, uid)
        if not target or target.tenant_id != user.tenant_id:
            raise HTTPException(status_code=404, detail="Membre introuvable")
        if target.id == user.id:
            raise HTTPException(status_code=400, detail="Impossible de se retirer soi-même")
        s.delete(target)
        s.commit()
        return {"status": "removed"}

    # --- Super-admin plateforme (opérateur Wapy) ---
    @app.get("/api/admin/tenants")
    def admin_tenants(_=Depends(require_admin), s=Depends(db)):
        out = []
        for t in s.query(models.Tenant).order_by(models.Tenant.id).all():
            u = usage.totals(s, t.id)
            sess = s.query(models.WaSession).filter_by(tenant_id=t.id).first()
            owner = s.query(models.User).filter_by(tenant_id=t.id, role="owner").first()
            out.append({
                "id": t.id, "name": t.name,
                "plan": t.plan, "status": getattr(t, "status", "active") or "active",
                "model": t.wapy_model,
                # Coût IA du mois : sans lui, l'admin voit un volume de messages
                # mais pas la marge, alors que c'est la seule question qui compte.
                "cout_ia_xof": costs.detail_du_mois(s, t.id)["total_xof"],
                "owner": owner.email if owner else "",
                "messages_in": u.get("messages_in", 0), "messages_out": u.get("messages_out", 0),
                "wa_status": sess.status if sess else "—",
                "last_seen": sess.last_seen.isoformat() if sess and sess.last_seen else "",
                "staff_ok": bool(t.staff_numbers),
            })
        return {"tenants": out}

    @app.get("/api/admin/incidents")
    def admin_incidents(page: int = 1, par_page: int = 20, _=Depends(require_admin), s=Depends(db)):
        """Incidents du plus récent au plus ancien, par pages. Une page hors
        bornes retombe sur la dernière : la liste ne renvoie jamais d'erreur
        parce qu'une purge a fait disparaître des lignes entre deux clics."""
        from saas import health
        par_page = max(1, min(par_page, 100))
        total = s.query(models.SessionIncident).count()
        pages = max(1, -(-total // par_page))
        page = max(1, min(page, pages))
        names = {t.id: t.name for t in s.query(models.Tenant).all()}
        rows = (
            s.query(models.SessionIncident)
            .order_by(models.SessionIncident.id.desc())
            .offset((page - 1) * par_page).limit(par_page).all()
        )
        return {
            "incidents": [
                {"tenant": names.get(r.tenant_id, str(r.tenant_id)), "status": r.status,
                 "note": r.note, "at": r.created_at.isoformat() if r.created_at else ""}
                for r in rows
            ],
            "total": total, "page": page, "pages": pages, "par_page": par_page,
            "retention_jours": health.RETENTION_INCIDENTS_JOURS,
        }

    @app.put("/api/admin/tenants/{tid}")
    def admin_update_tenant(tid: int, body: AdminTenantIn, _=Depends(require_admin), s=Depends(db)):
        t = s.get(models.Tenant, tid)
        if not t:
            raise HTTPException(status_code=404, detail="Tenant introuvable")
        if body.plan is not None:
            t.plan = body.plan
        if body.status is not None:
            t.status = body.status
        if body.wapy_model is not None:
            t.wapy_model = body.wapy_model
        s.commit()
        return {"status": "saved"}

    @app.delete("/api/admin/tenants/{tid}")
    def admin_delete_tenant(tid: int, _=Depends(require_admin), s=Depends(db)):
        """Suppression définitive : comptes de test, inscriptions mortes.

        La session WhatsApp est déconnectée d'abord : un numéro qui resterait
        lié à une session orpheline continuerait de recevoir des messages que
        plus personne ne lit.
        """
        t = s.get(models.Tenant, tid)
        if not t:
            raise HTTPException(status_code=404, detail="Tenant introuvable")
        try:
            wam.logout(t)
        except Exception:
            logger.exception("Session WhatsApp de l'établissement #%s non fermée", tid)
        try:
            compte = suppression.supprimer_tenant(s, tid, est_admin=auth.is_admin)
        except suppression.Refus as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"status": "supprime", "lignes": compte}

    # --- Administration du pont développeurs -------------------------------
    #
    # Un compte de pont s'inscrit librement mais n'émet rien avant validation.
    # Sans cet écran, personne ne pourrait jamais émettre : c'est la seule porte.
    @app.get("/api/admin/pont")
    def admin_pont_liste(_=Depends(require_admin), s=Depends(db)):
        from datetime import timedelta as _td

        maintenant = datetime.utcnow()
        out = []
        for a in s.query(models.PontApp).order_by(models.PontApp.id.desc()).all():
            peut, motif = pont.peut_emettre(a)
            out.append({
                "id": a.id, "nom": a.nom, "email": a.email, "statut": a.statut,
                "peut_emettre": peut, "blocage": motif,
                "conditions_acceptees": pont.conditions_acceptees(a),
                "conditions_le": a.conditions_le.isoformat() if a.conditions_le else "",
                "cle_emise": bool(a.prefixe_cle),
                "session": a.session_name,
                "cree_le": a.created_at.isoformat() if a.created_at else "",
                # Le volume récent est le seul signal d'abus visible d'ici : on ne
                # stocke ni contenu ni destinataire, donc c'est là-dessus qu'on juge.
                "envois_24h": pont._compter(s, a.id, maintenant - _td(days=1)),
                "envois_7j": pont._compter(s, a.id, maintenant - _td(days=7)),
            })
        return {"comptes": out, "waha_isole": wa.pont_isole()}

    @app.put("/api/admin/pont/{pid}")
    def admin_pont_statut(pid: int, body: dict = Body(...), _=Depends(require_admin), s=Depends(db)):
        a = s.get(models.PontApp, pid)
        if not a:
            raise HTTPException(status_code=404, detail="Compte de pont introuvable")
        statut = (body.get("statut") or "").strip()
        if statut not in ("en_attente", "actif", "suspendu"):
            raise HTTPException(status_code=400, detail="Statut inconnu.")
        # Valider un compte qui n'a pas accepté les conditions le ferait émettre
        # sous des règles qu'il n'a pas lues : `peut_emettre` l'en empêcherait de
        # toute façon, mais le refuser ici évite un écran qui ment.
        if statut == "actif" and not pont.conditions_acceptees(a):
            raise HTTPException(status_code=400,
                                detail="Ce compte n'a pas encore accepté les conditions.")
        a.statut = statut
        s.commit()
        return {"statut": a.statut}

    # --- Retour Telegram : un bouton pressé par l'opérateur -----------------
    #
    # Même règle que l'écran admin : pas d'activation sans conditions
    # acceptées. Le secret d'en-tête et le chat de l'opérateur sont vérifiés
    # avant de lire quoi que ce soit.
    @app.post("/telegram/webhook")
    def telegram_webhook(update: dict = Body(...), s=Depends(db),
                         x_telegram_bot_api_secret_token: str = Header(None)):
        lu = telegram.lire_action(update)
        chat = ((lu[3] if lu else {}).get("chat") or {}).get("id")
        if not telegram.requete_legitime(x_telegram_bot_api_secret_token, chat):
            raise HTTPException(status_code=403, detail="refusé")
        if not lu:
            return {"ok": True}
        id_cb, action, pid, message = lu
        a = s.get(models.PontApp, pid)
        if not a:
            telegram.repondre_callback(id_cb, "Compte introuvable (supprimé ?).")
            return {"ok": True}
        if action == "valider":
            if not pont.conditions_acceptees(a):
                telegram.repondre_callback(id_cb, "Il n'a pas encore accepté les conditions : à revoir plus tard.")
                return {"ok": True}
            a.statut = "actif"
            verdict = "✅ Validé depuis Telegram."
        elif action == "suspendre":
            a.statut = "suspendu"
            verdict = "⛔ Suspendu depuis Telegram."
        else:
            telegram.repondre_callback(id_cb, "Action inconnue.")
            return {"ok": True}
        s.commit()
        logger.warning("Pont #%s « %s » : %s", pid, a.nom, verdict)
        telegram.repondre_callback(id_cb, verdict)
        telegram.conclure_message(message, verdict)
        return {"ok": True, "statut": a.statut}

    @app.delete("/api/admin/pont/{pid}")
    def admin_pont_supprimer(pid: int, _=Depends(require_admin), s=Depends(db)):
        a = s.get(models.PontApp, pid)
        if not a:
            raise HTTPException(status_code=404, detail="Compte de pont introuvable")
        if a.session_name:
            try:
                wam.supprimer_session_pont(a.session_name)
            except Exception:
                logger.exception("Session WhatsApp du pont #%s non fermée", pid)
        try:
            compte = suppression.supprimer_pont(s, pid)
        except suppression.Refus as e:
            raise HTTPException(status_code=400, detail=str(e))
        return {"status": "supprime", "lignes": compte}

    @app.get("/api/admin/tenants/{tid}/conversations")
    def admin_tenant_conversations(tid: int, _=Depends(require_admin), s=Depends(db)):
        t = s.get(models.Tenant, tid)
        if not t:
            raise HTTPException(status_code=404, detail="Tenant introuvable")
        rows = (
            s.query(models.Conversation).filter_by(tenant_id=tid)
            .order_by(models.Conversation.id.desc()).limit(400).all()
        )
        seen: dict = {}
        for r in rows:
            if r.chat_id not in seen:
                seen[r.chat_id] = {"chat_id": r.chat_id, "last": (r.content or "")[:140]}
        return {"conversations": list(seen.values())}

    # --- Secteurs ---
    @app.get("/api/sectors")
    def list_sectors():
        return {"sectors": sectors.SECTORS}

    # --- Config (JSON flexible) ---
    def _linked_number(s, tenant_id: int) -> str:
        row = s.query(models.WaSession).filter_by(tenant_id=tenant_id).first()
        return (row.linked_number if row else "") or ""

    @app.get("/api/config")
    def get_config(tenant=Depends(current_tenant), s=Depends(db)):
        cfg = config_repo.get_config(s, tenant.id)
        cfg["staff_numbers"] = tenant.staff_numbers or ""
        cfg["staff_inbound_ids"] = tenant.staff_inbound_ids or ""
        cfg["wapy_model"] = tenant.wapy_model
        cfg["linked_number"] = _linked_number(s, tenant.id)
        from saas import billing
        cfg["ai_remaining"] = max(0, billing.AI_GENERATE_PER_MONTH - usage.ai_gen_count(s, tenant.id))
        cfg["ai_limit"] = billing.AI_GENERATE_PER_MONTH
        return cfg

    @app.put("/api/config")
    def put_config(body: dict = Body(...), tenant=Depends(owner_tenant), s=Depends(db)):
        # Numéro du responsable : OBLIGATOIRE et DIFFÉRENT du numéro WhatsApp connecté
        # (sinon le bot s'enverrait ses propres alertes).
        if "staff_numbers" in body:
            jids = phone.to_jids_csv(body.get("staff_numbers") or "")
            if not jids:
                raise HTTPException(status_code=400, detail="Le numéro WhatsApp du responsable est obligatoire.")
            linked = _linked_number(s, tenant.id)
            if linked and any(phone.same_number(j, linked) for j in jids.split(",")):
                raise HTTPException(status_code=400, detail="Le numéro du responsable doit être différent du numéro WhatsApp connecté au bot.")
            tenant.staff_numbers = jids
        cfg = {k: body.get(k) for k in ("sector", "description", "infos", "tables", "consignes", "faq", "booking") if k in body}
        config_repo.save_config(s, tenant.id, {**config_repo.get_config(s, tenant.id), **cfg})
        if body.get("staff_inbound_ids") is not None:
            tenant.staff_inbound_ids = body["staff_inbound_ids"]
        if body.get("wapy_model"):
            tenant.wapy_model = body["wapy_model"]
        s.commit()
        return {"status": "saved"}

    # --- Numéros exclus (le bot ne répond jamais à ces numéros) ---
    @app.get("/api/blocklist")
    def blocklist_get(tenant=Depends(owner_tenant), s=Depends(db)):
        return {"numbers": config_repo.get_config(s, tenant.id).get("blocked_numbers") or []}

    @app.put("/api/blocklist")
    def blocklist_put(body: dict = Body(...), tenant=Depends(owner_tenant), s=Depends(db)):
        nums = [str(x).strip() for x in (body.get("numbers") or []) if str(x).strip()]
        nums = list(dict.fromkeys(nums))[:200]
        cfg = config_repo.get_config(s, tenant.id)
        cfg["blocked_numbers"] = nums
        config_repo.save_config(s, tenant.id, cfg)
        return {"status": "saved", "numbers": nums}

    # --- Génération assistée par l'IA ---
    @app.post("/api/ai/generate")
    def ai_generate_config(body: AiGenIn, tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing
        used = usage.ai_gen_count(s, tenant.id)
        if used >= billing.AI_GENERATE_PER_MONTH:
            raise HTTPException(
                status_code=429,
                detail=f"Limite atteinte : {billing.AI_GENERATE_PER_MONTH} générations IA par mois. "
                       "Réessayez le mois prochain, ou remplissez/éditez manuellement.",
            )
        gen = ai_generate
        if gen is None:
            import anthropic
            from saas.ai_config import generate_config

            client = anthropic.Anthropic()
            modele = costs.modele_tache("config", tenant.wapy_model)
            data = generate_config(client, modele, body.sector, body.description, tenant.name)
        else:
            data = gen(tenant, body.sector, body.description)
        remaining = max(0, billing.AI_GENERATE_PER_MONTH - usage.ai_gen_bump(s, tenant.id))
        return {"config": data, "ai_remaining": remaining, "ai_limit": billing.AI_GENERATE_PER_MONTH}

    @app.put("/api/settings")
    def put_settings(body: SettingsIn, tenant=Depends(owner_tenant), s=Depends(db)):
        if body.staff_numbers is not None:
            tenant.staff_numbers = phone.to_jids_csv(body.staff_numbers)
        if body.staff_inbound_ids is not None:
            tenant.staff_inbound_ids = body.staff_inbound_ids
        if body.wapy_model:
            tenant.wapy_model = body.wapy_model
        s.commit()
        return {"status": "saved"}

    # --- Vérification du numéro staff par code (OTP envoyé sur WhatsApp) ---
    @app.post("/api/staff/verify/start")
    def staff_verify_start(body: StaffVerifyStartIn, tenant=Depends(owner_tenant), s=Depends(db)):
        channel = (channel_factory or wam.channel_for)(tenant)
        # Résout le VRAI chatId via WAHA (WhatsApp normalise ; ex. Bénin 229... -> 8 chiffres).
        # Envoyer au chatId canonique = délivrance garantie, sans deviner le format.
        resolved: list[str] = []
        for num in phone.candidate_numbers(body.number, body.dialcode):
            jid = None
            if hasattr(channel, "resolve_chat_id"):
                jid = channel.resolve_chat_id(num)
            jid = jid or (num + "@c.us")  # repli si WAHA ne répond pas
            if jid not in resolved:
                resolved.append(jid)
        if not resolved:
            raise HTTPException(status_code=400, detail="Numéro invalide")
        # Le responsable doit être un numéro DIFFÉRENT de celui connecté au bot
        # (sinon le bot s'enverrait ses propres alertes).
        linked = _linked_number(s, tenant.id)
        if linked and any(phone.same_number(j, linked) for j in resolved):
            raise HTTPException(status_code=400, detail="Ce numéro est celui connecté au bot. Utilisez un numéro différent pour le responsable.")
        code = f"{random.randint(0, 9999):04d}"
        row = s.get(models.StaffVerification, tenant.id)
        if row:
            row.jid, row.code, row.created_at = ",".join(resolved), code, datetime.utcnow()
        else:
            s.add(models.StaffVerification(tenant_id=tenant.id, jid=",".join(resolved), code=code))
        s.commit()
        sent = 0
        for jid in resolved:
            try:
                channel.send_text(
                    jid,
                    f"🔐 Votre code Wapy est : {code}\n"
                    "Saisissez-le dans votre tableau de bord pour activer les alertes.",
                )
                sent += 1
            except Exception:
                pass
        if sent == 0:
            raise HTTPException(
                status_code=400,
                detail="Impossible d'envoyer le code. Vérifiez que WhatsApp est connecté et que le numéro est correct.",
            )
        return {"status": "sent", "masked": phone.mask(resolved[0])}

    @app.post("/api/staff/verify/confirm")
    def staff_verify_confirm(body: StaffVerifyConfirmIn, tenant=Depends(owner_tenant), s=Depends(db)):
        row = s.get(models.StaffVerification, tenant.id)
        if not row or not row.code:
            raise HTTPException(status_code=400, detail="Aucun code en attente. Renvoyez un code.")
        if datetime.utcnow() - row.created_at > OTP_TTL:
            raise HTTPException(status_code=400, detail="Code expiré. Renvoyez un code.")
        if body.code.strip() != row.code:
            raise HTTPException(status_code=400, detail="Code incorrect.")
        tenant.staff_numbers = row.jid  # numéro vérifié = seul destinataire des alertes
        s.delete(row)
        s.commit()
        return {"status": "verified", "staff_numbers": tenant.staff_numbers}

    # --- Personnel à exclure (numéros/@lid du staff : jamais traités comme clients) ---
    def _inbound_set(tenant) -> list[str]:
        return [x.strip() for x in (tenant.staff_inbound_ids or "").split(",") if x.strip()]

    @app.post("/api/staff/exclude")
    def staff_exclude(body: StaffExcludeIn, tenant=Depends(owner_tenant), s=Depends(db)):
        ids = _inbound_set(tenant)
        if body.chat_id and body.chat_id not in ids:
            ids.append(body.chat_id)
        tenant.staff_inbound_ids = ",".join(ids)
        # Un membre du personnel ne doit pas rester "escaladé" comme un client.
        DbStore(s, tenant.id).clear_escalated(body.chat_id)
        s.commit()
        return {"status": "excluded", "staff_inbound_ids": tenant.staff_inbound_ids}

    @app.post("/api/staff/exclude/remove")
    def staff_unexclude(body: StaffExcludeIn, tenant=Depends(owner_tenant), s=Depends(db)):
        ids = [x for x in _inbound_set(tenant) if x != body.chat_id]
        tenant.staff_inbound_ids = ",".join(ids)
        s.commit()
        return {"status": "removed", "staff_inbound_ids": tenant.staff_inbound_ids}

    # --- Suggestions IA (l'assistant apprend des conversations, tu valides) ---
    @app.post("/api/ai/learn")
    def ai_learn_run(tenant=Depends(owner_tenant), s=Depends(db)):
        if "suggestions" not in _entitlements(tenant, s)["features"]:
            raise HTTPException(status_code=403, detail="Suggestions IA non incluses dans votre abonnement")
        # Rassemble les dernières conversations (clients uniquement).
        rows = (
            s.query(models.Conversation)
            .filter_by(tenant_id=tenant.id)
            .order_by(models.Conversation.id.desc())
            .limit(400)
            .all()
        )
        convos: dict = {}
        for r in reversed(rows):
            convos.setdefault(r.chat_id, []).append({"role": r.role, "content": r.content})
        conversations = [{"chat_id": k, "messages": v} for k, v in convos.items()]
        fiche = config_repo.build_fiche_text(s, tenant.id)

        learn = ai_learn
        if learn is None:
            import anthropic
            from saas.ai_learn import analyze

            learn = lambda t, fiche_text, convs: analyze(  # noqa: E731
                anthropic.Anthropic(), costs.modele_tache("learn", t.wapy_model), fiche_text, convs
            )
        suggestions = learn(tenant, fiche, conversations)

        existing = {
            (x.kind, x.title)
            for x in s.query(models.Suggestion)
            .filter_by(tenant_id=tenant.id, status="pending")
            .all()
        }
        added = 0
        for sug in suggestions:
            key = (sug.get("kind"), sug.get("title"))
            if key in existing:
                continue
            s.add(models.Suggestion(
                tenant_id=tenant.id,
                kind=sug.get("kind"),
                title=sug.get("title", ""),
                payload=sug.get("payload", {}),
            ))
            existing.add(key)
            added += 1
        s.commit()
        return {"added": added}

    @app.get("/api/suggestions")
    def list_suggestions(tenant=Depends(current_tenant), s=Depends(db)):
        rows = (
            s.query(models.Suggestion)
            .filter_by(tenant_id=tenant.id, status="pending")
            .order_by(models.Suggestion.id.desc())
            .all()
        )
        return {"suggestions": [
            {"id": r.id, "kind": r.kind, "title": r.title, "payload": r.payload}
            for r in rows
        ]}

    @app.post("/api/suggestions/{sid}/accept")
    def accept_suggestion(sid: int, tenant=Depends(owner_tenant), s=Depends(db)):
        row = s.get(models.Suggestion, sid)
        if not row or row.tenant_id != tenant.id:
            raise HTTPException(status_code=404, detail="Suggestion introuvable")
        config_repo.apply_suggestion(s, tenant.id, row.kind, row.payload)
        row.status = "accepted"
        s.commit()
        return {"status": "accepted"}

    @app.post("/api/suggestions/{sid}/reject")
    def reject_suggestion(sid: int, tenant=Depends(owner_tenant), s=Depends(db)):
        row = s.get(models.Suggestion, sid)
        if not row or row.tenant_id != tenant.id:
            raise HTTPException(status_code=404, detail="Suggestion introuvable")
        row.status = "rejected"
        s.commit()
        return {"status": "rejected"}

    # --- Modèle Excel ---
    @app.get("/api/template.xlsx")
    def template():
        buf = io.BytesIO()
        build_workbook().save(buf)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=wapy-fiche-modele.xlsx"},
        )

    @app.post("/api/upload")
    async def upload_image(file: UploadFile = File(...), tenant=Depends(owner_tenant)):
        ct = (file.content_type or "").lower()
        if not ct.startswith("image/"):
            raise HTTPException(status_code=400, detail="Seules les images sont acceptées")
        ext = os.path.splitext(file.filename or "")[1].lower() or ".jpg"
        if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
            ext = ".jpg"
        name = f"{tenant.id}_{uuid.uuid4().hex}{ext}"
        data = await file.read()
        with open(os.path.join(MEDIA_DIR, name), "wb") as f:
            f.write(data)
        return {"url": f"/media/{name}"}

    # --- Base de connaissances : documents (PDF/texte) que le bot exploite ---
    def _extract_text(filename: str, data: bytes) -> str:
        if (filename or "").lower().endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(data))
            return "\n".join((p.extract_text() or "") for p in reader.pages)
        return data.decode("utf-8", errors="ignore")

    @app.get("/api/knowledge")
    def list_knowledge(tenant=Depends(current_tenant), s=Depends(db)):
        docs = config_repo.get_config(s, tenant.id).get("documents", [])
        return {"documents": [{"name": d.get("name", ""), "chars": len((d.get("text") or ""))} for d in docs]}

    @app.post("/api/knowledge")
    async def add_knowledge(file: UploadFile = File(...), tenant=Depends(owner_tenant), s=Depends(db)):
        ent = _entitlements(tenant, s)
        if "knowledge" not in ent["features"]:
            raise HTTPException(status_code=403, detail="Base de connaissances non incluse dans votre abonnement")
        lim = ent["limits"].get("documents", 0)
        if lim and len(config_repo.get_config(s, tenant.id).get("documents", [])) >= lim:
            raise HTTPException(status_code=403, detail=f"Limite de {lim} documents atteinte (votre abonnement)")
        data = await file.read()
        try:
            text = _extract_text(file.filename or "", data).strip()
        except Exception:
            raise HTTPException(status_code=400, detail="Document illisible (PDF ou texte attendu)")
        if not text:
            raise HTTPException(status_code=400, detail="Aucun texte extrait du document")
        cfg = config_repo.get_config(s, tenant.id)
        docs = cfg.get("documents", [])
        docs.append({"name": file.filename or "Document", "text": text})
        cfg["documents"] = docs
        config_repo.save_config(s, tenant.id, cfg)
        return {"status": "added", "name": file.filename, "chars": len(text)}

    @app.delete("/api/knowledge/{index}")
    def remove_knowledge(index: int, tenant=Depends(owner_tenant), s=Depends(db)):
        cfg = config_repo.get_config(s, tenant.id)
        docs = cfg.get("documents", [])
        if 0 <= index < len(docs):
            docs.pop(index)
            cfg["documents"] = docs
            config_repo.save_config(s, tenant.id, cfg)
        return {"status": "removed"}

    @app.post("/api/import")
    async def import_xlsx(file: UploadFile = File(...), tenant=Depends(owner_tenant), s=Depends(db)):
        data = await file.read()
        try:
            parsed = parse_workbook(data)
        except Exception:
            raise HTTPException(status_code=400, detail="fichier Excel illisible")
        merged = {**config_repo.get_config(s, tenant.id), **parsed}
        config_repo.save_config(s, tenant.id, merged)
        return {"status": "imported", "config": merged}

    # --- Conversations & handoff web ---
    @app.get("/api/conversations")
    def list_conversations(tenant=Depends(current_tenant), s=Depends(db)):
        rows = (
            s.query(models.Conversation)
            .filter_by(tenant_id=tenant.id)
            .order_by(models.Conversation.id.desc())
            .limit(1000)
            .all()
        )
        states = {st.chat_id: st for st in s.query(models.ConvState).filter_by(tenant_id=tenant.id).all()}
        names = {c.chat_id: c.name for c in s.query(models.Contact).filter_by(tenant_id=tenant.id).all()}
        staff_ids = set(_inbound_set(tenant))
        seen: dict = {}
        for r in rows:
            if r.chat_id not in seen:
                st = states.get(r.chat_id)
                seen[r.chat_id] = {
                    "chat_id": r.chat_id,
                    "name": names.get(r.chat_id, ""),
                    "last": (r.content or "")[:140],
                    "escalated": bool(st and st.escalated),
                    "staff": r.chat_id in staff_ids,
                }
        return {"conversations": list(seen.values())}

    @app.get("/api/conversations/{chat_id}")
    def conversation_thread(chat_id: str, tenant=Depends(current_tenant), s=Depends(db)):
        rows = (
            s.query(models.Conversation)
            .filter_by(tenant_id=tenant.id, chat_id=chat_id)
            .order_by(models.Conversation.id.asc())
            .all()
        )
        st = s.query(models.ConvState).filter_by(tenant_id=tenant.id, chat_id=chat_id).first()
        contact = (
            s.query(models.Contact)
            .filter_by(tenant_id=tenant.id, chat_id=chat_id)
            .first()
        )
        return {
            "chat_id": chat_id,
            "name": contact.name if contact else "",
            "escalated": bool(st and st.escalated),
            "staff": chat_id in set(_inbound_set(tenant)),
            "messages": [
                {"role": r.role, "content": r.content,
                 "at": r.created_at.isoformat() if r.created_at else ""}
                for r in rows
            ],
        }

    @app.post("/api/handoff/reply")
    def handoff_reply(body: ReplyIn, tenant=Depends(current_tenant), s=Depends(db)):
        channel = (channel_factory or wam.channel_for)(tenant)
        channel.send_text(body.chat_id, body.text)
        DbStore(s, tenant.id).append(body.chat_id, "assistant", body.text)
        usage.bump(s, tenant.id, out_delta=1)
        return {"status": "sent"}

    @app.post("/api/handoff/close")
    def handoff_close(body: CloseIn, tenant=Depends(current_tenant), s=Depends(db)):
        st = DbStore(s, tenant.id)
        st.resolve_handoffs_for_client(body.chat_id)
        st.clear_escalated(body.chat_id)
        return {"status": "closed"}

    @app.get("/api/usage")
    def get_usage(tenant=Depends(current_tenant), s=Depends(db)):
        return {**usage.totals(s, tenant.id), "cout_ia": costs.detail_du_mois(s, tenant.id)}

    # --- Abonnement de l'établissement à Wapy (facturation opérateur via lomi, GeniusPay en secours) ---
    def _entitlements(tenant, s):
        from saas import billing
        return billing.tenant_entitlements(s.get(models.Subscription, tenant.id))

    @app.get("/api/billing")
    def get_billing(tenant=Depends(current_tenant), s=Depends(db)):
        from saas import billing
        sub = s.get(models.Subscription, tenant.id)
        ent = billing.tenant_entitlements(sub)
        return {
            "plan": (sub.plan if sub else "") or "",
            "addons": (sub.addons if sub else []) or [],
            "status": sub.status if sub else "trial",
            "current_period_end": sub.current_period_end.isoformat() if sub and sub.current_period_end else "",
            "enabled": billing.billing_enabled_pour(tenant.id),
            "features": sorted(ent["features"]),
            "limits": ent["limits"],
            "catalogue": billing.catalogue(),
        }

    @app.get("/api/billing/historique")
    def billing_historique(tenant=Depends(current_tenant), s=Depends(db)):
        from saas import facturation
        return {"paiements": facturation.historique(s, tenant.id)}

    @app.get("/api/billing/facture/{payment_id}")
    def billing_facture(payment_id: int, tenant=Depends(current_tenant), s=Depends(db)):
        from saas import facturation
        f = facturation.facture(s, tenant, payment_id)
        if f is None:
            raise HTTPException(status_code=404, detail="Facture introuvable")
        return f

    @app.post("/api/billing/subscribe")
    def billing_subscribe(body: SubscribeIn, tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing, geniuspay
        if not billing.billing_enabled_pour(tenant.id):
            raise HTTPException(status_code=400, detail="Paiement non configuré par l'opérateur")
        if body.plan not in billing.PLANS:
            raise HTTPException(status_code=400, detail="Plan inconnu")
        addons = [a for a in (body.addons or []) if a in billing.ADDONS]
        amount = billing.price_for(body.plan, addons)  # prix calculé côté serveur (jamais le client)
        label = billing.PLANS[body.plan]["label"]
        if billing.provider_pour(tenant.id) == "lomi":
            return _demarrer_lomi(tenant, s, "subscription", body.plan, addons, amount,
                                  f"Abonnement Wapy {label}")
        try:
            res = geniuspay.create_payment(
                billing.operator_cfg(), amount, f"Abonnement Wapy {label}",
                {}, {"tenant_id": tenant.id, "plan": body.plan, "addons": addons, "kind": "subscription"},
                success_url=f"{PUBLIC_URL}/dashboard?paid=1", error_url=f"{PUBLIC_URL}/dashboard",
            )
        except Exception:
            raise HTTPException(status_code=502, detail="Impossible de créer le paiement (GeniusPay)")
        s.add(models.Payment(
            tenant_id=tenant.id, reference=res.get("reference", ""), amount=amount,
            status="pending", description=f"Abonnement {label}", checkout_url=res.get("url", ""),
        ))
        s.commit()
        return {"checkout_url": res.get("url", ""), "amount": amount}

    def _demarrer_lomi(tenant, s, kind, plan, addons, amount, titre):
        """Paiement lomi : ligne `Payment` validée avant l'appel (saas/paiement.py).

        `amount` vient toujours de la grille, calculé par la route appelante."""
        from saas import lomi, paiement
        try:
            return paiement.demarrer(s, tenant, kind, plan, addons, amount, titre, public_url=PUBLIC_URL)
        except lomi.LomiError:
            raise HTTPException(status_code=502, detail="Impossible de créer le paiement")

    def _start_payment(tenant, s, amount, description, meta):
        from saas import billing, geniuspay
        if not billing.billing_enabled_pour(tenant.id):
            raise HTTPException(status_code=400, detail="Paiement non configuré par l'opérateur")
        if billing.provider_pour(tenant.id) == "lomi":
            addons = [meta["addon"]] if meta.get("addon") else []
            return _demarrer_lomi(tenant, s, meta["kind"], meta.get("plan", ""), addons, amount, description)
        try:
            res = geniuspay.create_payment(
                billing.operator_cfg(), amount, description, {},
                {**meta, "tenant_id": tenant.id},
                success_url=f"{PUBLIC_URL}/dashboard?paid=1", error_url=f"{PUBLIC_URL}/dashboard",
            )
        except Exception:
            raise HTTPException(status_code=502, detail="Impossible de créer le paiement (GeniusPay)")
        s.add(models.Payment(
            tenant_id=tenant.id, reference=res.get("reference", ""), amount=amount,
            status="pending", description=description, checkout_url=res.get("url", ""),
        ))
        s.commit()
        return {"checkout_url": res.get("url", ""), "amount": amount}

    @app.post("/api/billing/upgrade")
    def billing_upgrade(body: SubscribeIn, tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing
        sub = s.get(models.Subscription, tenant.id)
        if not sub or sub.status != "active":
            raise HTTPException(status_code=400, detail="Aucun abonnement actif")
        if body.plan not in billing.PLANS:
            raise HTTPException(status_code=400, detail="Plan inconnu")
        cur = billing.PLANS.get(sub.plan, {}).get("price", 0)
        new = billing.PLANS[body.plan]["price"]
        if new <= cur:
            raise HTTPException(status_code=400, detail="Choisissez une formule supérieure")
        diff = new - cur  # on ne paie que la différence
        return _start_payment(tenant, s, diff, f"Passage à Wapy {billing.PLANS[body.plan]['label']}",
                              {"plan": body.plan, "kind": "upgrade"})

    @app.post("/api/billing/addon")
    def billing_addon(body: AddonIn, tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing
        sub = s.get(models.Subscription, tenant.id)
        if not sub or sub.status != "active":
            raise HTTPException(status_code=400, detail="Aucun abonnement actif")
        ad = billing.ADDONS.get(body.addon)
        if not ad:
            raise HTTPException(status_code=400, detail="Option inconnue")
        plan_feats = set(billing.PLANS.get(sub.plan, {}).get("features", []))
        if (ad.get("feature") and ad["feature"] in plan_feats) or body.addon in (sub.addons or []):
            raise HTTPException(status_code=400, detail="Option déjà incluse")
        # On ne paie QUE le supplément (l'abonnement du plan est déjà réglé).
        return _start_payment(tenant, s, ad["price"], f"Option Wapy : {ad['label']}",
                              {"addon": body.addon, "kind": "addon"})

    # Webhook opérateur : GeniusPay notifie le paiement d'un abonnement -> activation.
    @app.post("/webhook/geniuspay")
    async def geniuspay_webhook(request: Request, s=Depends(db)):
        from saas import billing, geniuspay, paiement
        raw = (await request.body()).decode("utf-8")
        sig = request.headers.get("X-Webhook-Signature") or request.headers.get("X-GeniusPay-Signature") or ""
        ts = request.headers.get("X-Webhook-Timestamp") or request.headers.get("X-GeniusPay-Timestamp") or ""
        # 1) Signature obligatoire
        if not geniuspay.verify_webhook(billing.operator_webhook_secret(), ts, raw, sig):
            raise HTTPException(status_code=401, detail="Invalid signature")
        # 2) Protection anti-rejeu (timestamp < 5 min)
        import time as _time
        try:
            if ts and abs(_time.time() - int(ts)) > 300:
                raise HTTPException(status_code=400, detail="Timestamp too old")
        except (ValueError, TypeError):
            pass
        import json as _json
        payload = _json.loads(raw or "{}")
        event = payload.get("event") or request.headers.get("X-Webhook-Event", "")
        data = payload.get("data") or {}
        meta = data.get("metadata") or {}
        ref = data.get("reference", "")
        pay = s.query(models.Payment).filter_by(reference=ref).first() if ref else None
        kind = meta.get("kind")
        if event == "payment.success" and kind in ("subscription", "upgrade", "addon"):
            # 3) Idempotence : ne pas rejouer un webhook déjà traité
            # (ligne déjà tranchée : completed, mais aussi anomalie / deja_inclus,
            # qu'une relivraison ne doit jamais rejuger après coup)
            if pay and pay.status in paiement.TRANCHES:
                return {"status": "already-processed"}
            tid = int(meta.get("tenant_id") or (pay.tenant_id if pay else 0) or 0)
            tenant = s.get(models.Tenant, tid) if tid else None
            if tenant:
                # L'intention GeniusPay ne vit que dans ses métadonnées : elle prime
                # sur les colonnes de la ligne. Règles d'application : saas/paiement.py.
                addons = [meta.get("addon")] if kind == "addon" else (meta.get("addons") or [])
                intent = {"kind": kind, "plan": meta.get("plan") or "", "addons": addons}
                if pay is not None:
                    # Une livraison en double qui chevauche la première attendrait le verrou de
                    # l'établissement (`appliquer`), puis rejugerait sur l'abonnement validé et
                    # écraserait son `completed` (anomalie, fausse alerte) : la ligne est donc
                    # verrouillée (FOR UPDATE, avec attente) et relue avant d'appliquer. Ordre
                    # des verrous : ligne de paiement, puis établissement, comme pour lomi.
                    from sqlalchemy import select as _select
                    pay = s.execute(
                        _select(models.Payment).where(models.Payment.id == pay.id)
                        .with_for_update().execution_options(populate_existing=True)
                    ).scalar_one_or_none()
                    if pay is None or pay.status in paiement.TRANCHES:
                        return {"status": "already-processed"}
                # Ligne jamais enregistrée : on applique quand même, sur une ligne
                # transitoire qui n'est pas ajoutée à la session (rien d'écrit en plus).
                cible = pay if pay is not None else models.Payment(
                    tenant_id=tid, provider="geniuspay", reference=ref)
                # prolonger=False : règle historique (maintenant + période), seule
                # garde contre une relivraison quand aucune ligne ne la détecte.
                paiement.appliquer(s, cible, intent=intent, prolonger=False)
                s.commit()
                paiement.envoyer_alertes(s)
        elif event in ("payment.failed", "payment.cancelled", "payment.refunded") and pay:
            pay.status = event.split(".")[1]
            s.commit()
        return {"status": "ok"}

    # Webhook opérateur lomi : signé (HMAC-SHA256 du corps brut), relu chez lomi,
    # idempotent. Traitement synchrone (lomi coupe à ~4 s) : une seule relecture,
    # à délai court ; 500 quand il faut que lomi rejoue, 200 sinon.
    _EVENEMENTS_LOMI = ("PAYMENT_SUCCEEDED", "PAYMENT_FAILED")
    _SIGNALES_LOMI = ("REFUND_", "DISPUTE_")  # signalés à l'opérateur, jamais traités
    _CORPS_MAX_LOMI = 1024 * 1024  # 1 Mio
    # Relecture qui ne permet pas de conclure : rien n'est noté, lomi rejouera
    # (et le rattrapage relira la ligne, restée `pending`).
    _ISSUES_A_REJOUER = ("verrouille", "attente", "indetermine")

    def _cle_evenement(event_id: str) -> str:
        """Clé de `webhook_events` (120 caractères au plus) : un id plus long est condensé."""
        if len(event_id) <= 120:
            return event_id
        import hashlib
        return "lomi:" + hashlib.sha256(event_id.encode()).hexdigest()

    def _e(v) -> str:
        # « absent » plutôt qu'un « ? » trompeur pour un identifiant manquant.
        return telegram._echapper((v or "absent")[:120])

    _FIN_ALERTE_LOMI = "Rien n'a été appliqué : vérifier dans le tableau de bord lomi."

    def _texte_lomi(titre: str, ids: dict, entete: str = "", fin: str = _FIN_ALERTE_LOMI) -> str:
        """Texte d'alerte : identifiants seulement (jamais de secret ni de corps), échappés."""
        return (
            f"⚠️ <b>{titre}</b>\n{entete}"
            f"Événement : {_e(ids['event'])} ({_e(ids['event_id'])})\n"
            f"Réf. : {_e(ids['ref'])} · session : {_e(ids['session_id'])} · transaction : {_e(ids['tx_id'])}\n"
            f"{fin}"
        )

    def _ids_lomi(ids: dict) -> str:
        """Identifiants d'un événement pour une alerte (jamais de secret ni de corps)."""
        return (f"Événement : {_e(ids['event'])} ({_e(ids['event_id'])})\n"
                f"Session : {_e(ids['session_id'])} · transaction : {_e(ids['tx_id'])}")

    def _alerte_lomi(titre: str, ids: dict, entete: str = "") -> None:
        """Alerte immédiate : rien n'est validé dans ces cas-là, rien à attendre."""
        from saas import paiement
        paiement.alerter(_texte_lomi(f"Paiement lomi {titre}", ids, entete=entete))

    def _cause_lomi(e: Exception) -> str:
        """Cause d'un échec de relecture pour les journaux : le message d'une LomiError
        (sans clé par construction), sinon le seul type de l'exception."""
        from saas import lomi
        return str(e) if isinstance(e, lomi.LomiError) else type(e).__name__

    def _webhook_lomi(s, raw: bytes, signature: str, horodatage: str) -> dict:
        import json as _json

        from sqlalchemy.exc import IntegrityError

        from saas import lomi, paiement
        # 1) Échec fermé : sans clé ni secret, rien n'est traité.
        secret = lomi.webhook_secret()
        if not lomi.configure() or not secret:
            # Journal borné (une fois par heure) : lomi rejoue jusqu'à correction du .env.
            paiement.journaliser_au_plus("webhook_lomi_503", 3600, logging.ERROR,
                                         "Webhook lomi refusé : facturation lomi non configurée "
                                         "(clé, secret ou mode)")
            raise HTTPException(status_code=503, detail="Paiement lomi non configuré")
        # 2) Signature du corps brut (temps constant), puis fraîcheur.
        if not lomi.verifier_signature(secret, raw, signature):
            paiement.journaliser_au_plus("webhook_lomi_signature", 60, logging.WARNING,
                                         "Webhook lomi refusé : signature invalide")
            raise HTTPException(status_code=400, detail="Invalid signature")
        # 24 h de tolérance (M1) : lomi rejoue longtemps ; l'id d'événement dédoublonne.
        if not lomi.recent(horodatage, tolerance=86400):
            logger.warning("Webhook lomi refusé : horodatage absent ou périmé")
            raise HTTPException(status_code=400, detail="Stale request")
        try:
            enveloppe = _json.loads(raw)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid JSON")
        # Type d'événement lu dans le corps signé, jamais dans l'en-tête X-Lomi-Event.
        ids = lomi.extraire_identifiants(enveloppe)
        evenement = ids["event"].strip().upper()
        signale = evenement.startswith(_SIGNALES_LOMI)
        if evenement not in _EVENEMENTS_LOMI and not signale:
            logger.info("Webhook lomi : événement %s ignoré (id %s)",
                        evenement[:60] or "?", ids["event_id"][:120] or "?")
            return {"received": True}
        # Environnement annoncé par l'enveloppe signée : journalisé s'il contredit
        # LOMI_ENV, sans réagir (c'est l'environnement de la LIGNE qui décide).
        annonce, normalise = lomi.environnement_annonce(enveloppe)
        if annonce and not normalise:
            logger.warning("Webhook lomi : lomi_environment %r inconnu (aucune réaction)", annonce)
        elif normalise and normalise != lomi.environnement():
            logger.warning("Webhook lomi : lomi_environment %r contredit LOMI_ENV=%s (aucune réaction)",
                           annonce, lomi.environnement())
        # 3) Événement déjà traité : rien à refaire.
        cle = _cle_evenement(ids["event_id"]) if ids["event_id"] else ""
        if cle and s.get(models.WebhookEvent, cle) is not None:
            return {"received": True}
        # 4) Rapprochement : notre référence, sinon la session, sinon la transaction.
        pay = None
        for colonne, valeur in ((models.Payment.wapy_ref, ids["ref"]),
                                (models.Payment.provider_session_id, ids["session_id"]),
                                (models.Payment.provider_tx_id, ids["tx_id"])):
            if valeur:
                pay = (s.query(models.Payment)
                       .filter(models.Payment.provider == "lomi", colonne == valeur).first())
                if pay is not None:
                    break
        if pay is not None and ids["ref"] and pay.wapy_ref != ids["ref"]:
            pay = None  # identifiants contradictoires : jamais de rapprochement au hasard
        # Transaction CERTAINE du corps signé (identifiant sûr, de genre transaction).
        tx_certain = ids["tx_id"] if ids["tx_certain"] and lomi.identifiant_sur(ids["tx_id"]) else ""
        lecture_tx = None  # relecture déjà faite pour retrouver la ligne : elle sert aussi à décider
        sess_lue = ""      # session lue sur cette transaction (pour l'alerte « non rapproché »)
        if pay is None and evenement == "PAYMENT_SUCCEEDED" and tx_certain and not ids["ref"]:
            # Confirmé sur le sandbox (27/10/2026) : le corps ne donne que la transaction,
            # dont la ligne ne connaît pas encore l'identifiant. La transaction relue
            # porte notre session (metadata.checkoutSessionId) : elle retrouve la ligne.
            # (Une référence présente qui ne rapproche rien contredirait toute ligne trouvée.)
            try:
                lu = lomi.lire_paiement_verifie(tx_id=tx_certain)
            except Exception as e:
                # Toute erreur (LomiError ou inattendue) : événement non enregistré, lomi
                # rejouera. Le client a peut-être payé : alerte immédiate (I1).
                logger.error("Webhook lomi : relecture de la transaction pour retrouver la ligne "
                             "impossible (%s)", _cause_lomi(e))
                paiement.signaler_transaction_non_relue(tx_certain, _ids_lomi(ids))
                raise HTTPException(status_code=500, detail="Relecture du paiement impossible")
            lu = lu if isinstance(lu, dict) else {}
            sess_lue = lu.get("session_id") if isinstance(lu.get("session_id"), str) else ""
            if sess_lue:
                pay = (s.query(models.Payment)
                       .filter(models.Payment.provider == "lomi",
                               models.Payment.provider_session_id == sess_lue).first())
                if pay is not None:
                    lecture_tx = lu
        ident = pay.id if pay is not None else None

        if signale:
            # Remboursement, litige : aucun changement d'état, l'opérateur décide.
            logger.warning("Webhook lomi : %s reçu (paiement %s)", evenement[:60], ident or "non rapproché")
            paiement.alerter_apres_commit(s, _texte_lomi(
                f"lomi : {_e(evenement)}", ids,
                entete=f"Paiement n°{ident}\n" if ident else "Paiement non rapproché\n",
                fin="À traiter à la main : aucun changement automatique."))
        elif pay is None and evenement == "PAYMENT_FAILED":
            # Échec d'une tentative qui ne rapproche aucune ligne : rien à faire, rien à
            # payer ; journal seulement (une alerte par tentative échouée n'était que du bruit).
            logger.info("Webhook lomi : PAYMENT_FAILED non rapproché (événement %s), ignoré", cle or "absent")
            return {"received": True}
        elif pay is None:
            logger.warning("Webhook lomi : %s non rapproché (événement %s)", evenement, cle or "absent")
            _alerte_lomi("non rapproché", ids,
                         entete=f"Session lue sur la transaction chez lomi : {_e(sess_lue)}\n" if sess_lue else "")
            return {"received": True}
        elif not paiement.environnement_conforme(pay):
            # Ligne ouverte dans un autre environnement lomi (ou sans environnement) :
            # rien n'est relu, appliqué ni noté ; 200 pour ne pas boucler (C1).
            logger.warning("Webhook lomi : %s pour le paiement %s d'un autre environnement, ignoré",
                           evenement, ident)
            paiement.signaler_environnement(ident, pay.environnement)
            return {"received": True}
        elif evenement == "PAYMENT_SUCCEEDED":
            if pay.status in paiement.TRANCHES:
                issue = "deja_traite"  # ligne déjà tranchée : ni relecture ni nouvelle application
                # Seule une transaction CERTAINE du corps signé, différente de celle
                # de la ligne, signale un double débit (M2).
                if ids["tx_certain"] and pay.provider_tx_id and ids["tx_id"] != pay.provider_tx_id:
                    logger.warning("Webhook lomi : paiement %s déjà traité, autre transaction signalée", ident)
                    paiement.alerter_apres_commit(s, _texte_lomi(
                        "Paiement lomi : double débit possible", ids,
                        entete=(f"Paiement n°{ident} déjà traité avec la transaction "
                                f"{_e(pay.provider_tx_id)} ; lomi en signale une autre.\n"),
                        fin="Vérifier dans le tableau de bord lomi et rembourser si besoin."))
            else:
                paiement._SUCCES_SIGNALES.add(ident)  # le rattrapage saura qu'un succès est annoncé
                # 5) Jamais de confiance à la notification : relecture chez lomi de la
                # TRANSACTION, seule preuve d'encaissement (I2). Celle du corps signé si
                # elle est certaine, sinon celle de la ligne ; à défaut la session, dont
                # la transaction est cherchée dans la liste des transactions. Ligne
                # retrouvée par la transaction : cette relecture-là sert, sans seconde lecture.
                tx = tx_certain or pay.provider_tx_id or ""
                sess = pay.provider_session_id or ids["session_id"] or ""
                if lecture_tx is not None:
                    lecture = lecture_tx
                elif not tx and not sess:
                    logger.warning("Webhook lomi : paiement %s sans identifiant lomi à relire", ident)
                    _alerte_lomi("invérifiable (aucun identifiant à relire)", ids)
                    return {"received": True}
                else:
                    try:
                        lecture = lomi.lire_paiement_verifie(session_id=sess, tx_id=tx)
                    except Exception as e:
                        # Toute erreur (LomiError ou inattendue) : événement non enregistré,
                        # lomi rejouera. Le client a peut-être payé : l'opérateur est prévenu
                        # tout de suite (I1), une fois par jour.
                        logger.error("Webhook lomi : relecture du paiement %s impossible (%s)",
                                     ident, _cause_lomi(e))
                        paiement.signaler_non_conclu(ident, "relecture chez lomi impossible", _ids_lomi(ids))
                        raise HTTPException(status_code=500, detail="Relecture du paiement impossible")
                # Écritures différées jusqu'au commit : un conflit d'unicité y est traité.
                # Transaction du corps signé : notée seulement si la relecture conforme
                # n'en donne pas, et jamais une devinée.
                with s.no_autoflush:
                    issue = paiement.traiter_lecture(s, pay, lecture, tx_signale=tx_certain)
                if issue in _ISSUES_A_REJOUER:
                    # Rien de conclu (ligne tenue ailleurs, paiement pas encore visible
                    # `completed`, relecture incomplète) : ne PAS noter l'événement. Un
                    # événement noté ici pourrait aussi faire échouer, par unicité, le
                    # commit de la livraison qui active. lomi rejouera.
                    s.rollback()
                    envoyees = paiement.envoyer_alertes(s)  # seules les alertes hors transaction subsistent
                    logger.warning("Webhook lomi : paiement %s, issue %s : à rejouer", ident, issue)
                    statut_lu = lecture.get("statut") if isinstance(lecture, dict) else None
                    if issue == "indetermine" or (issue == "attente" and statut_lu != "pending"):
                        # Succès signé non conclu (I1) : alerte immédiate, une fois par jour.
                        # Une alerte « relecture incomplète » vient de partir : elle en tient lieu.
                        if envoyees:
                            paiement.noter_non_conclu(ident)
                        else:
                            motif = ("relecture incomplète" if issue == "indetermine"
                                     else f"statut lu « {paiement._lisible(statut_lu)} »")
                            paiement.signaler_non_conclu(ident, motif, _ids_lomi(ids))
                    raise HTTPException(status_code=500, detail="Paiement non confirmé, à rejouer")
                if issue in ("failed", "expired"):
                    # Succès annoncé, échec relu : la ligne est fermée d'après la relecture.
                    logger.warning("Webhook lomi : %s annoncé, paiement %s relu %s", evenement, ident, issue)
                    paiement.alerter_apres_commit(s, (
                        "⚠️ <b>Paiement lomi : signaux contradictoires</b>\n"
                        f"lomi annonce {_e(evenement)} (événement {_e(ids['event_id'])}) mais la "
                        f"relecture du paiement n°{ident} indique « {issue} ».\n"
                        "Ligne fermée, rien n'a été appliqué : vérifier dans le tableau de bord lomi."))
            logger.info("Webhook lomi : paiement %s, issue %s", ident, issue)
        else:
            # PAYMENT_FAILED : une tentative a échoué, rien n'est écrit sur la ligne. Elle
            # reste `pending` : une nouvelle tentative peut aboutir, et le rattrapage la
            # fermera d'après une relecture.
            logger.info("Webhook lomi : échec signalé pour le paiement %s, ligne laissée en attente", ident)

        # 6) Événement noté dans la MÊME transaction que l'issue.
        if cle:
            s.add(models.WebhookEvent(id=cle, provider="lomi"))
        try:
            s.commit()
        except IntegrityError:
            s.rollback()  # vide aussi la file d'alertes de la transaction annulée
            paiement.envoyer_alertes(s)  # seules les alertes hors transaction subsistent
            if cle and s.get(models.WebhookEvent, cle) is not None:
                logger.info("Webhook lomi : événement %s traité en parallèle", cle)
                return {"received": True}
            logger.error("Webhook lomi : paiement %s non enregistré (contrainte d'unicité)", ident)
            paiement.alerter(f"⚠️ <b>Paiement lomi non enregistré</b>\nPaiement n°{ident} : "
                             "conflit d'unicité en base, vérifier à la main.")
            raise HTTPException(status_code=500, detail="Enregistrement impossible")
        # 7) Alertes seulement après le commit.
        paiement.envoyer_alertes(s)
        return {"received": True}

    @app.post("/webhook/lomi")
    async def lomi_webhook(request: Request, s=Depends(db)):
        # Taille bornée AVANT tout calcul de signature, sans tout charger en mémoire :
        # longueur annoncée, puis longueur réelle (envoi par morceaux, sans en-tête).
        annoncee = request.headers.get("content-length") or ""
        if annoncee.isascii() and annoncee.isdigit() and int(annoncee) > _CORPS_MAX_LOMI:
            raise HTTPException(status_code=413, detail="Payload too large")
        morceaux, taille = [], 0
        async for morceau in request.stream():
            taille += len(morceau)
            if taille > _CORPS_MAX_LOMI:
                raise HTTPException(status_code=413, detail="Payload too large")
            morceaux.append(morceau)
        raw = b"".join(morceaux)  # octets bruts : la signature porte sur eux
        # Relecture HTTP et base hors de la boucle d'événements.
        return await run_in_threadpool(
            _webhook_lomi, s, raw,
            request.headers.get("X-Lomi-Signature") or "",
            request.headers.get("X-Lomi-Timestamp") or "",
        )

    # --- Rendez-vous / réservations ---
    @app.get("/api/bookings")
    def list_bookings(tenant=Depends(current_tenant), s=Depends(db)):
        from saas import booking as bk
        bcfg = bk.cfg_of(config_repo.get_config(s, tenant.id))
        names = {c.chat_id: c.name for c in s.query(models.Contact).filter_by(tenant_id=tenant.id).all()}
        rows = (
            s.query(models.Booking).filter_by(tenant_id=tenant.id)
            .order_by(models.Booking.start.asc()).limit(300).all()
        )
        out = []
        for b in rows:
            local = bk.to_local(bcfg, b.start) if b.start else None
            out.append({
                "id": b.id, "service": b.service, "status": b.status,
                "customer": b.customer_name or names.get(b.chat_id, "") or (b.chat_id or "").replace("@lid", "").replace("@c.us", ""),
                "when": local.isoformat() if local else "", "duration_min": b.duration_min,
            })
        return {"bookings": out}

    @app.post("/api/bookings/{bid}/cancel")
    def cancel_booking(bid: int, tenant=Depends(owner_tenant), s=Depends(db)):
        b = s.get(models.Booking, bid)
        if not b or b.tenant_id != tenant.id:
            raise HTTPException(status_code=404, detail="Rendez-vous introuvable")
        b.status = "cancelled"
        # Miroir Google Calendar : retirer l'événement (best-effort).
        if b.gcal_event_id:
            try:
                from saas import gcal
                ga = s.get(models.GoogleAuth, tenant.id)
                if ga and ga.refresh_token and gcal.enabled():
                    gcal.delete_event(ga.refresh_token, ga.calendar_id, b.gcal_event_id)
            except Exception:
                logger.exception("Suppression événement Google Calendar échouée (RDV %s)", bid)
        s.commit()
        return {"status": "cancelled"}

    # --- Synchro Google Calendar (OAuth par établissement, option B) ---
    @app.get("/api/google/status")
    def google_status(tenant=Depends(current_tenant), s=Depends(db)):
        from saas import gcal
        ga = s.get(models.GoogleAuth, tenant.id)
        return {
            "available": gcal.enabled(),
            "connected": bool(ga and ga.refresh_token),
            "email": ga.email if ga else "",
        }

    @app.post("/api/google/connect")
    def google_connect(tenant=Depends(owner_tenant), user=Depends(current_user)):
        from saas import gcal
        if not gcal.enabled():
            raise HTTPException(status_code=503, detail="Synchro Google non configurée (opérateur)")
        state = auth.sign_state(tenant.id, user.id, "gcal")
        return {"url": gcal.auth_url(state)}

    @app.get("/api/google/callback")
    def google_callback(code: str = "", state: str = "", s=Depends(db)):
        from saas import gcal
        dest = f"{PUBLIC_URL}/dashboard?tab=config"
        try:
            data = auth.verify_state(state, "gcal")
            tokens = gcal.exchange_code(code)
            refresh = tokens.get("refresh_token", "")
            if not refresh:
                # Google n'a pas renvoyé de refresh_token (déjà consenti sans prompt).
                return RedirectResponse(f"{dest}&gcal=noconsent", status_code=302)
            access = tokens.get("access_token", "")
            # Le scope `calendar.app.created` ne donne accès qu'aux agendas que
            # l'on crée soi-même : sans cet agenda, rien à synchroniser.
            calendar_id = gcal.create_calendar(access)
            if not calendar_id:
                return RedirectResponse(f"{dest}&gcal=error", status_code=302)
            email = ""
            try:
                email = gcal.user_email(access)
            except Exception:
                pass
            ga = s.get(models.GoogleAuth, data["tid"])
            if not ga:
                ga = models.GoogleAuth(tenant_id=data["tid"])
                s.add(ga)
            ga.refresh_token = refresh
            ga.calendar_id = calendar_id
            ga.email = email
            s.commit()
            return RedirectResponse(f"{dest}&gcal=ok", status_code=302)
        except Exception:
            logger.exception("Échec du callback OAuth Google Calendar")
            return RedirectResponse(f"{dest}&gcal=error", status_code=302)

    @app.post("/api/google/disconnect")
    def google_disconnect(tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import gcal
        ga = s.get(models.GoogleAuth, tenant.id)
        if ga:
            gcal.revoke(ga.refresh_token)
            s.delete(ga)
            s.commit()
        return {"status": "disconnected"}

    # --- Widget chatbot web (à intégrer sur le site du client) ---
    def _widget_snippet(key: str) -> str:
        return f'<script src="{PUBLIC_URL}/widget.js" data-wapy="{key}" async></script>'

    @app.get("/api/widget")
    def widget_get(tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing
        wc = (config_repo.get_config(s, tenant.id).get("webchat") or {})
        return {
            "available": billing.has_feature(s.get(models.Subscription, tenant.id), "webchat"),
            "enabled": bool(wc.get("enabled")),
            "key": tenant.widget_key or "",
            "name": wc.get("name") or tenant.name,
            "welcome": wc.get("welcome") or "Bonjour 👋 Comment puis-je vous aider ?",
            "color": wc.get("color") or "#12b76a",
            "snippet": _widget_snippet(tenant.widget_key) if tenant.widget_key else "",
        }

    @app.post("/api/widget/setup")
    def widget_setup(body: dict = Body(...), tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import billing, webchat
        if not billing.has_feature(s.get(models.Subscription, tenant.id), "webchat"):
            raise HTTPException(status_code=403, detail="Le chatbot web n'est pas inclus dans votre formule")
        if not tenant.widget_key:
            tenant.widget_key = webchat.new_widget_key()
        cfg = config_repo.get_config(s, tenant.id)
        cfg["webchat"] = {
            "enabled": bool(body.get("enabled", True)),
            "name": (body.get("name") or tenant.name)[:80],
            "welcome": (body.get("welcome") or "")[:300],
            "color": (body.get("color") or "#12b76a")[:16],
        }
        config_repo.save_config(s, tenant.id, cfg)
        s.commit()
        return {"status": "saved", "key": tenant.widget_key, "snippet": _widget_snippet(tenant.widget_key)}

    def _tenant_by_widget(s, key: str):
        if not key:
            return None
        return s.query(models.Tenant).filter_by(widget_key=key).first()

    @app.get("/api/widget/config")
    def widget_public_config(k: str = "", s=Depends(db)):
        from saas import recaptcha, billing
        tenant = _tenant_by_widget(s, k)
        wc = (config_repo.get_config(s, tenant.id).get("webchat") or {}) if tenant else {}
        if not tenant or not wc.get("enabled"):
            return {"ok": False}
        # Abonnement expiré / établissement suspendu / droit retiré -> on affiche le
        # widget mais en mode "indisponible" (message propre, pas d'erreur brute).
        sub = s.get(models.Subscription, tenant.id)
        suspended = (getattr(tenant, "status", "active") or "active") != "active" or not billing.has_feature(sub, "webchat")
        return {
            "ok": True,
            "name": wc.get("name") or tenant.name,
            "welcome": wc.get("welcome") or "Bonjour 👋 Comment puis-je vous aider ?",
            "color": wc.get("color") or "#12b76a",
            "recaptcha_site_key": recaptcha.site_key(),
            "suspended": suspended,
        }

    class WidgetChatIn(BaseModel):
        k: str
        session: str
        message: str
        token: str = ""

    @app.post("/api/widget/chat")
    def widget_chat(body: WidgetChatIn, request: Request, s=Depends(db)):
        from saas import billing, webchat, recaptcha
        tenant = _tenant_by_widget(s, body.k)
        if not tenant:
            raise HTTPException(status_code=404, detail="Widget introuvable")
        wc = config_repo.get_config(s, tenant.id).get("webchat") or {}
        sub = s.get(models.Subscription, tenant.id)
        if not wc.get("enabled") or not billing.has_feature(sub, "webchat"):
            raise HTTPException(status_code=403, detail="Chatbot indisponible")
        if (getattr(tenant, "status", "active") or "active") != "active":
            raise HTTPException(status_code=403, detail="Service momentanément indisponible")
        sess_key = (body.session or "")[:80]
        if not sess_key or not _widget_rate_ok(f"{body.k}:{sess_key}"):
            raise HTTPException(status_code=429, detail="Trop de messages, patientez un instant")
        # Anti-bot reCAPTCHA v3 (invisible), si configuré côté opérateur.
        client_ip = request.client.host if request.client else ""
        if not recaptcha.verify(body.token, client_ip):
            raise HTTPException(status_code=403, detail="Vérification anti-robot échouée")

        feats = billing.tenant_entitlements(sub)["features"]
        sess = webchat.get_or_create_session(s, tenant.id, sess_key)
        br = brain
        if br is None:
            import anthropic
            from brain.brain import Brain
            br = Brain(anthropic.Anthropic(), costs.modele_effectif(s, tenant, sub))

        def notify(text, _t=tenant):
            try:
                channel = (channel_factory or wam.channel_for)(_t)
                for num in [x.strip() for x in (_t.staff_numbers or "").split(",") if x.strip()]:
                    try:
                        channel.send_text(num, text)
                    except Exception:
                        pass
            except Exception:
                logger.exception("Notification staff (widget) échouée")

        try:
            return webchat.reply(s, tenant, sess, body.message, br, notify=notify, feats=feats)
        except Exception:
            logger.exception("Erreur widget_chat tenant %s", tenant.id)
            raise HTTPException(status_code=500, detail="Erreur, réessayez")

    # --- Connecteur base de données de l'établissement ---
    @app.get("/api/connector")
    def connector_get(tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import connector, billing
        dc = s.get(models.DataConnector, tenant.id)
        return {
            "available": billing.has_feature(s.get(models.Subscription, tenant.id), "data_connector"),
            "encryption_ready": connector.encryption_ready(),
            "enabled": bool(dc and dc.enabled),
            "url": dc.url if dc else "",
            "header_name": (dc.header_name if dc else "") or "Authorization",
            "note": dc.note if dc else "",
            "token_set": bool(dc and dc.token_enc),
        }

    @app.post("/api/connector")
    def connector_save(body: dict = Body(...), tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import connector, billing
        if not billing.has_feature(s.get(models.Subscription, tenant.id), "data_connector"):
            raise HTTPException(status_code=403, detail="Le connecteur n'est pas inclus dans votre formule")
        url = (body.get("url") or "").strip()
        if url:
            ok, reason = connector.validate_url(url)
            if not ok:
                raise HTTPException(status_code=400, detail=reason)
        dc = s.get(models.DataConnector, tenant.id)
        if not dc:
            dc = models.DataConnector(tenant_id=tenant.id)
            s.add(dc)
        dc.url = url
        dc.header_name = (body.get("header_name") or "Authorization")[:120]
        dc.note = (body.get("note") or "")[:2000]
        dc.enabled = bool(body.get("enabled"))
        # Token : écrit seulement s'il est fourni (write-only, chiffré au repos).
        token = body.get("token")
        if token:
            if not connector.encryption_ready():
                raise HTTPException(status_code=503, detail="Chiffrement non configuré côté serveur")
            dc.token_enc = connector.encrypt(token)
        s.commit()
        return {"status": "saved"}

    @app.post("/api/connector/test")
    def connector_test(body: dict = Body(...), tenant=Depends(owner_tenant), s=Depends(db)):
        from saas import connector, billing
        if not billing.has_feature(s.get(models.Subscription, tenant.id), "data_connector"):
            raise HTTPException(status_code=403, detail="Le connecteur n'est pas inclus dans votre formule")
        dc = s.get(models.DataConnector, tenant.id)
        if not dc or not dc.url:
            raise HTTPException(status_code=400, detail="Configurez d'abord l'URL du connecteur")
        fn = connector.lookup_fn_for(dc)
        result = fn((body.get("query") or "test")) if fn else "(connecteur désactivé)"
        return {"result": (result or "")[:2000]}

    # --- Carnet : réservations/commandes/paiements conclus par le bot ---
    @app.get("/api/records")
    def list_records(tenant=Depends(current_tenant), s=Depends(db)):
        names = {c.chat_id: c.name for c in s.query(models.Contact).filter_by(tenant_id=tenant.id).all()}
        rows = (
            s.query(models.Record)
            .filter_by(tenant_id=tenant.id)
            .order_by(models.Record.id.desc())
            .limit(300)
            .all()
        )
        return {"records": [
            {
                "id": r.id,
                "kind": r.kind,
                "content": r.content,
                "chat_id": r.chat_id,
                "name": names.get(r.chat_id, ""),
                "created_at": r.created_at.isoformat() if r.created_at else "",
            }
            for r in rows
        ]}

    # --- WhatsApp ---
    @app.post("/api/wa/connect")
    def wa_connect(tenant=Depends(owner_tenant), user=Depends(current_user), s=Depends(db)):
        _exiger_verification(user)
        wam.start_session(tenant, WEBHOOK_URL)
        sname = wam.session_name(tenant.id)
        row = s.query(models.WaSession).filter_by(tenant_id=tenant.id).first()
        if row:
            row.session_name = sname
            row.status = "STARTING"
        else:
            s.add(models.WaSession(tenant_id=tenant.id, session_name=sname, status="STARTING"))
        s.commit()
        return {"session": sname}

    @app.get("/api/wa/qr")
    def wa_qr(tenant=Depends(current_tenant)):
        return Response(content=wam.get_qr(tenant), media_type="image/png")

    @app.post("/api/wa/pairing-code")
    def wa_pairing_code(payload: dict, tenant=Depends(owner_tenant), user=Depends(current_user)):
        """Liaison par code, sans second écran. `phone` : numéro WhatsApp avec indicatif."""
        from saas import phone as _phone
        _exiger_verification(user)
        numero = _phone.digits(str(payload.get("phone", "")))
        if not 8 <= len(numero) <= 15:
            raise HTTPException(status_code=422, detail="numero-invalide")
        if wam.get_status(tenant) != "SCAN_QR_CODE":
            raise HTTPException(status_code=409, detail="session-pas-prete")
        try:
            code = wam.demander_code_liaison(tenant, numero)
        except Exception:
            logger.exception("Code de liaison non obtenu (tenant #%s)", tenant.id)
            raise HTTPException(status_code=502, detail="code-indisponible")
        if not code:
            raise HTTPException(status_code=502, detail="code-indisponible")
        return {"code": code}

    @app.get("/api/wa/health")
    def wa_health(tenant=Depends(current_tenant), s=Depends(db)):
        from saas.health import classify
        row = s.query(models.WaSession).filter_by(tenant_id=tenant.id).first()
        status = row.status if row else "UNKNOWN"
        return {
            "status": status,
            "health": classify(status),
            "last_seen": row.last_seen.isoformat() if row and row.last_seen else "",
        }

    @app.get("/api/wa/status")
    def wa_status(tenant=Depends(current_tenant), s=Depends(db)):
        status = wam.get_status(tenant)
        row = s.query(models.WaSession).filter_by(tenant_id=tenant.id).first()
        if row:
            # Uniquement sur transition : ce point est sondé en boucle par le
            # tableau de bord, et interroger WAHA à chaque passage serait du
            # bruit inutile.
            if status == "WORKING" and row.status != "WORKING":
                try:
                    wam.definir_nom_profil(tenant)
                except Exception:
                    logger.exception("Nom WhatsApp non appliqué (tenant #%s)", tenant.id)
            row.status = status
            s.commit()
        return {"status": status}

    @app.post("/api/wa/logout")
    def wa_logout(tenant=Depends(owner_tenant), s=Depends(db)):
        wam.logout(tenant)
        row = s.query(models.WaSession).filter_by(tenant_id=tenant.id).first()
        if row:
            row.status = "STOPPED"
            row.linked_number = ""
            s.commit()
        return {"status": "logged_out"}

    # --- Pont WhatsApp pour développeurs -----------------------------------
    #
    # Service distinct de l'assistant : pas de fiche, pas de cerveau, pas
    # d'abonnement. Une application tierce connecte SON numéro et fait partir des
    # messages transactionnels. Gratuit, sur invitation, et borné.
    #
    # L'authentification passe par l'en-tête `Authorization`, jamais par l'URL :
    # une clé dans une chaîne de requête finit dans les journaux du proxy, dans
    # l'historique du navigateur et dans les référents sortants.
    # Compte développeur : jeton de session, distinct de la clé d'API. La clé sert
    # aux machines, le jeton à la console. Confondre les deux ferait circuler dans
    # un navigateur un secret conçu pour vivre sur un serveur.
    def pont_compte(authorization: str = Header(None), s=Depends(db)):
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Session expirée, reconnectez-vous.")
        compte = pont.app_pour_token(s, authorization[7:].strip())
        if not compte:
            raise HTTPException(status_code=401, detail="Session expirée, reconnectez-vous.")
        return compte

    def _etat_compte(s, compte) -> dict:
        peut, motif = pont.peut_emettre(compte)
        return {
            "nom": compte.nom,
            "email": compte.email,
            "email_verifie": auth.est_verifie(compte),
            "statut": compte.statut,
            "peut_emettre": peut,
            "blocage": motif,
            "conditions_acceptees": pont.conditions_acceptees(compte),
            "conditions_version": pont.CONDITIONS_VERSION,
            "cle_prefixe": compte.prefixe_cle or "",
            "session": compte.session_name,
            "whatsapp": wa.etat_pont(compte.session_name) if compte.session_name else "STOPPED",
        }

    @app.post("/pont/auth/inscription")
    def pont_inscription(request: Request, fond: BackgroundTasks, body: dict = Body(...), s=Depends(db)):
        _borner(request, "signup", ip=(10, UNE_HEURE))
        try:
            compte = pont.inscrire(s, body.get("nom") or "", body.get("email") or "",
                                   body.get("mot_de_passe") or "")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        _envoyer_verification("pont", compte)
        fond.add_task(telegram.inscription_pont, compte)
        return {"token": pont.token_pour(compte), "compte": _etat_compte(s, compte)}

    @app.post("/pont/auth/connexion")
    def pont_connexion(request: Request, body: dict = Body(...), s=Depends(db)):
        email = body.get("email") or ""
        _borner(request, "login", ip=(30, DIX_MIN), cle=email, par_cle=(10, DIX_MIN))
        compte = pont.authentifier(s, email, body.get("mot_de_passe") or "")
        if not compte:
            logger.warning("Connexion pont refusée pour %s", auth.masquer_email(email))
            raise HTTPException(status_code=401, detail="Identifiants invalides.")
        return {"token": pont.token_pour(compte), "compte": _etat_compte(s, compte)}

    @app.get("/pont/v1/compte")
    def pont_mon_compte(compte=Depends(pont_compte), authorization: str = Header(None), s=Depends(db)):
        out = _etat_compte(s, compte)
        if auth.a_renouveler(pont.charge_token((authorization or "")[7:].strip())):
            out["token_renouvele"] = pont.token_pour(compte)
        return out

    @app.post("/pont/v1/sessions/revoquer")
    def pont_revoquer_sessions(compte=Depends(pont_compte), s=Depends(db)):
        auth.revoquer_sessions(compte)
        s.commit()
        return {"token": pont.token_pour(compte)}

    @app.post("/pont/v1/conditions")
    def pont_accepter_conditions(fond: BackgroundTasks, compte=Depends(pont_compte), s=Depends(db)):
        deja = pont.conditions_acceptees(compte)
        pont.accepter_conditions(s, compte)
        # C'est ici que la décision devient possible : les boutons partent
        # maintenant, pas à l'inscription où valider serait refusé.
        if not deja and compte.statut == "en_attente":
            fond.add_task(telegram.pont_a_valider, compte)
        return _etat_compte(s, compte)

    @app.post("/pont/v1/cle")
    def pont_nouvelle_cle(compte=Depends(pont_compte), s=Depends(db)):
        """Émet une clé d'API. La précédente cesse immédiatement de fonctionner.

        La clé n'est montrée qu'ici et jamais relue : nous n'en gardons que
        l'empreinte. Perdue, elle se remplace ; elle ne se retrouve pas.
        """
        _exiger_verification(compte)
        if not pont.conditions_acceptees(compte):
            raise HTTPException(status_code=403, detail="conditions-non-acceptees")
        cle, prefixe, empreinte_cle = pont.generer_cle()
        compte.prefixe_cle, compte.cle_hash = prefixe, empreinte_cle
        s.commit()
        return {"cle": cle, "prefixe": prefixe,
                "avertissement": "Notez-la maintenant : elle ne sera plus jamais affichée."}

    @app.post("/pont/v1/whatsapp/connexion")
    def pont_wa_connexion(body: dict = Body(default={}), compte=Depends(pont_compte), s=Depends(db)):
        """Lie un numéro WhatsApp au pont.

        Relancer une session **détruit** la précédente : le numéro lié est
        déconnecté et doit rescanner un QR code. Tant que la session marche, on
        exige donc un « remplacer » explicite. Sans ce garde-fou, le bouton
        « Reconnecter un autre numéro » coupait le pont au premier clic, sans
        rien demander : six déconnexions subies le 14/09/2026, dont une session
        laissée en FAILED.
        """
        if not pont.conditions_acceptees(compte):
            raise HTTPException(status_code=403, detail="conditions-non-acceptees")
        if wa.etat_pont(compte.session_name) == "WORKING" and not (body or {}).get("remplacer"):
            raise HTTPException(
                status_code=409,
                detail="deja-connecte : relancer déconnecterait le numéro actuel. "
                       "Renvoyez {\"remplacer\": true} pour le remplacer volontairement.",
            )
        wa.demarrer_session_pont(compte.session_name, WEBHOOK_URL)
        return {"session": compte.session_name, "whatsapp": wa.etat_pont(compte.session_name)}

    @app.get("/pont/v1/whatsapp/qr")
    def pont_wa_qr(compte=Depends(pont_compte)):
        try:
            return Response(content=wa.qr_pont(compte.session_name), media_type="image/png")
        except Exception:
            raise HTTPException(status_code=409, detail="QR indisponible : relancez la connexion.")

    def pont_app_lecture(authorization: str = Header(None), s=Depends(db)):
        """Clé valide, sans exiger le droit d'émettre : `/statut` doit rester
        lisible même bloqué, sinon le développeur ne peut pas voir ce qui cloche."""
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Clé d'API manquante.")
        app_pont = pont.app_pour_cle(s, authorization[7:].strip())
        if not app_pont:
            raise HTTPException(status_code=401, detail="Clé d'API invalide ou compte suspendu.")
        return app_pont

    def pont_app(app_pont=Depends(pont_app_lecture)):
        # Trois verrous avant tout envoi : conditions acceptées, compte validé,
        # clé émise. Le message nomme lequel a cédé — un développeur bloqué doit
        # savoir quoi corriger, pas deviner.
        ok, motif = pont.peut_emettre(app_pont)
        if not ok:
            raise HTTPException(status_code=403, detail=motif)
        return app_pont

    # États WAHA où le numéro ne peut rien émettre. STARTING n'y est pas : une
    # session qui redémarre revient seule en quelques secondes.
    ETATS_NUMERO_DECONNECTE = ("FAILED", "STOPPED", "SCAN_QR_CODE")

    def _pont_envoyer(s, app_pont, destinataire: str, texte: str, genre: str,
                      idempotence: str) -> dict:
        """Chemin commun aux deux points d'entrée. Ne renvoie jamais le contenu."""
        if not idempotence:
            raise HTTPException(status_code=400, detail="En-tête Idempotency-Key obligatoire.")
        deja = pont.envoi_existant(s, app_pont.id, idempotence)
        if pont.rejeu_bloquant(deja):
            # Rejeu d'un envoi RÉUSSI : on ne renvoie pas un second message. C'est
            # ce qui empêche qu'un délai réseau annonce deux fois un paiement au
            # même parent. Un échec ou un refus antérieur, lui, se retente.
            return {"id": deja.id, "message_id": deja.message_id or "", "statut": deja.statut,
                    "motif": deja.motif, "remise": deja.remise or "acceptee", "rejeu": True}

        jid = phone.to_jid(destinataire)
        if not jid:
            raise HTTPException(status_code=400, detail="Numéro de destinataire invalide.")
        texte = (texte or "").strip()
        if not texte or len(texte) > pont.MAX_TEXTE:
            raise HTTPException(
                status_code=400,
                detail=f"Message vide ou trop long (maximum {pont.MAX_TEXTE} caractères).",
            )

        # Numéro non connecté (session tombée, QR à rescanner) : on le dit tout
        # de suite, sans interroger WhatsApp ni rien compter. Avant, chaque envoi
        # allait buter sur WAHA (« Session status is not as expected ») et
        # revenait en 502 : 53 fois pour un seul compte en production. Un état
        # inconnu (WAHA injoignable pour cette question) ne bloque pas.
        etat_session = wa.etat_pont(app_pont.session_name)
        if etat_session in ETATS_NUMERO_DECONNECTE:
            pont.journaliser(s, app_pont.id, idempotence, "", genre, len(texte), "refuse", "numero-deconnecte")
            raise HTTPException(status_code=503, detail="numero-deconnecte", headers={"Retry-After": "60"})

        canal = wa.channel_pont(app_pont.session_name)
        # Le numéro existe-t-il sur WhatsApp, et sous quelle forme ? WhatsApp
        # accepte un envoi vers n'importe quel identifiant et ne livre jamais
        # ceux qui ne correspondent à personne : sans cette question, un numéro
        # mal formé recevait un 200 et consommait le quota. La forme canonique
        # renvoyée sert aussi à l'empreinte, si bien que deux écritures d'un même
        # numéro (Bénin : 8 ou 10 chiffres) comptent pour un seul destinataire.
        existe, canonique = (None, "")
        if hasattr(canal, "verifier_existence"):
            existe, canonique = canal.verifier_existence(jid.split("@", 1)[0])
        if existe is False:
            pont.journaliser(s, app_pont.id, idempotence, pont.empreinte(jid), genre, len(texte),
                             "refuse", "destinataire-inexistant")
            raise HTTPException(status_code=404, detail="destinataire-inexistant")
        if canonique:
            jid = canonique

        emp = pont.empreinte(jid)
        autorise, motif, attente = pont.verifier(s, app_pont, emp, genre)
        if not autorise:
            pont.journaliser(s, app_pont.id, idempotence, emp, genre, len(texte), "refuse", motif)
            code = 403 if motif == "destinataire-desabonne" else 429
            raise HTTPException(status_code=code, detail=motif,
                                headers={"Retry-After": str(attente)} if attente else None)

        try:
            message_id = canal.send_text(jid, texte)
        except Exception as e:
            # La cause est journalisée, jamais renvoyée : elle peut contenir des
            # détails d'infrastructure. Sans cette trace, un 502 est indiagnostiquable
            # après coup — il a fallu rejouer l'appel à la main pour comprendre le
            # premier qui soit survenu en production.
            detail = getattr(getattr(e, "response", None), "text", "") or str(e)
            logger.warning("Pont %s : envoi impossible (%s) — %s",
                           app_pont.id, type(e).__name__, detail[:300])
            pont.journaliser(s, app_pont.id, idempotence, emp, genre, len(texte), "echec", "envoi-impossible")
            raise HTTPException(
                status_code=502,
                detail="Le numéro WhatsApp du compte n'a pas pu émettre. "
                       "Vérifiez qu'il est bien connecté, puis réessayez avec la même clé.",
            )

        ligne = pont.journaliser(s, app_pont.id, idempotence, emp, genre, len(texte), "envoye")
        if ligne is not None and message_id:
            ligne.message_id = str(message_id)
            ligne.remise = "acceptee"
            s.commit()
        return {"id": getattr(ligne, "id", 0), "message_id": str(message_id or ""),
                "statut": "envoye", "remise": "acceptee", "rejeu": False}

    @app.post("/pont/v1/messages")
    def pont_message(
        body: dict = Body(...),
        idempotency_key: str = Header(None, alias="Idempotency-Key"),
        app_pont=Depends(pont_app),
        s=Depends(db),
    ):
        """Envoie un message transactionnel depuis le numéro du compte.

        `consentement` est obligatoire : une référence attestant que le
        destinataire a accepté d'être contacté (identifiant d'inscription,
        numéro de dossier). Elle n'est pas vérifiable par nous, mais l'exiger
        place la responsabilité là où elle doit être, et c'est ce qui distingue
        un service transactionnel d'un relais de diffusion.
        """
        if not (body.get("consentement") or "").strip():
            raise HTTPException(status_code=400, detail="Champ « consentement » obligatoire.")
        return _pont_envoyer(s, app_pont, body.get("destinataire") or "",
                             body.get("texte") or "", "texte", (idempotency_key or "").strip())

    @app.post("/pont/v1/otp")
    def pont_otp(
        body: dict = Body(...),
        idempotency_key: str = Header(None, alias="Idempotency-Key"),
        app_pont=Depends(pont_app),
        s=Depends(db),
    ):
        """Envoie un code à usage unique.

        Le corps du message est composé ici, pas par l'appelant : un gabarit fixe
        empêche que ce point d'entrée, au plafond plus permissif que l'autre,
        serve à faire passer autre chose qu'un code.

        Le code n'est jamais journalisé, ni stocké, ni renvoyé dans la réponse.
        """
        code = (body.get("code") or "").strip()
        if not code or len(code) > 12:
            raise HTTPException(status_code=400, detail="Code manquant ou trop long.")
        service = (body.get("service") or "").strip()[:40]
        minutes = int(body.get("minutes") or 10)
        texte = (
            f"Votre code de vérification{' ' + service if service else ''} est {code}.\n"
            f"Il expire dans {minutes} minutes. Ne le communiquez à personne."
        )
        return _pont_envoyer(s, app_pont, body.get("destinataire") or "", texte, "otp",
                             (idempotency_key or "").strip())

    ETATS_CONNECTE = ("WORKING",)

    @app.get("/pont/v1/messages/{envoi_id}")
    def pont_message_etat(envoi_id: int, app_pont=Depends(pont_app_lecture), s=Depends(db)):
        """Le sort d'un message après acceptation : `remise` progresse avec les
        accusés WhatsApp (serveur, appareil, lu) ou tombe à `echec`. Aucune
        donnée de destinataire ni de contenu."""
        ligne = s.query(models.PontEnvoi).filter_by(id=envoi_id, app_id=app_pont.id).first()
        if not ligne:
            raise HTTPException(status_code=404, detail="Message introuvable.")
        return pont.etat_message(ligne)

    @app.post("/pont/v1/webhook")
    def pont_webhook_definir(body: dict = Body(...), app_pont=Depends(pont_app_lecture), s=Depends(db)):
        """Adresse HTTPS à prévenir à chaque changement d'état de remise.

        Le secret de signature est renvoyé une seule fois : vérifiez
        `X-Wapy-Signature` (HMAC-SHA256 du corps brut) avant de croire un appel.
        """
        import secrets as _secrets
        url = (body.get("url") or "").strip()
        if len(url) > 500:
            raise HTTPException(status_code=400, detail="URL trop longue (500 caractères maximum).")
        ok, raison = pont.url_webhook_valide(url)
        if not ok:
            raise HTTPException(status_code=400, detail=raison)
        secret = _secrets.token_urlsafe(32)
        app_pont.webhook_url = url
        app_pont.webhook_secret = secret
        s.commit()
        return {"url": url, "secret": secret,
                "avertissement": "Conservez ce secret : il ne sera plus affiché. Il signe chaque appel (X-Wapy-Signature)."}

    @app.delete("/pont/v1/webhook")
    def pont_webhook_retirer(app_pont=Depends(pont_app_lecture), s=Depends(db)):
        app_pont.webhook_url = None
        app_pont.webhook_secret = None
        s.commit()
        return {"status": "retire"}

    @app.get("/pont/v1/statut")
    def pont_statut(app_pont=Depends(pont_app_lecture), s=Depends(db)):
        """État du compte et consommation. Aucune donnée de destinataire."""
        from datetime import timedelta as _td

        maintenant = datetime.utcnow()
        etat_wa = wa.etat_pont(app_pont.session_name) if app_pont.session_name else "STOPPED"
        peut, motif = pont.peut_emettre(app_pont)
        return {
            "nom": app_pont.nom,
            "statut": app_pont.statut,
            "peut_emettre": peut,
            "blocage": motif,
            "conditions_acceptees": pont.conditions_acceptees(app_pont),
            "conditions_version": pont.CONDITIONS_VERSION,
            # L'état réel de la session WAHA, pas l'existence d'un nom de
            # session (toujours vrai depuis l'inscription).
            "whatsapp": etat_wa,
            "numero_connecte": etat_wa in ETATS_CONNECTE,
            "webhook": {"url": app_pont.webhook_url or ""},
            "limites": {
                "intervalle_min_s": app_pont.intervalle_min_s,
                "envois_par_heure": app_pont.envois_par_heure,
                "envois_par_jour": app_pont.envois_par_jour,
                "otp_par_heure_et_destinataire": pont.OTP_PAR_HEURE,
                "taille_max_message": pont.MAX_TEXTE,
            },
            "consommation": {
                "derniere_heure": pont._compter(s, app_pont.id, maintenant - _td(hours=1)),
                "dernier_jour": pont._compter(s, app_pont.id, maintenant - _td(days=1)),
            },
        }

    # --- Webhook WAHA (routé par session -> tenant) ---
    @app.post("/webhook")
    async def webhook(request: Request, fond: BackgroundTasks, s=Depends(db)):
        # WAHA seul, sur le réseau interne (`http://api:8000/webhook`). Tout ce
        # qui traverse le reverse-proxy porte `X-Forwarded-For` : refusé avant de
        # lire quoi que ce soit. Sans cette barrière, n'importe qui forgeait un
        # « STOP » pour une session `pont{id}` (noms prévisibles) et désabonnait
        # un numéro arbitraire, ou faisait tourner le modèle d'un établissement.
        # Caddy ne publie plus cette route ; ceci tient même s'il la republiait.
        if request.headers.get("x-forwarded-for"):
            logger.warning("Webhook WAHA refusé : appel venu du proxy (%s)", debit.ip_client(request))
            raise HTTPException(status_code=403, detail="Réservé au service WhatsApp interne.")
        payload = await request.json()

        # Session d'un compte de pont : le cerveau n'est JAMAIS appelé. On
        # n'écoute qu'une chose, la demande d'arrêt — obligation WhatsApp, et
        # meilleure défense en cas de plainte. Tout le reste est ignoré, sans
        # stockage : le pont ne lit pas les conversations de ses développeurs.
        sname = payload.get("session", "")
        app_pont = s.query(models.PontApp).filter_by(session_name=sname).first() if sname else None
        if app_pont is not None:
            if payload.get("event") == "message.ack":
                charge = payload.get("payload") or {}
                mid = charge.get("id")
                if isinstance(mid, dict):
                    mid = mid.get("_serialized") or mid.get("id")
                ligne = pont.appliquer_ack(s, app_pont.id, str(mid or ""), pont.remise_depuis_ack(charge))
                if ligne is not None and app_pont.webhook_url:
                    fond.add_task(pont.notifier_remise, app_pont, ligne)
                return {"status": "pont-ack"}
            try:
                msg = wa.channel_pont(sname).parse_incoming(payload)
            except Exception:
                msg = None
            from safety.guards import detect_optout

            if msg and not msg.from_me and detect_optout(msg.text or ""):
                pont.bloquer(s, app_pont.id, msg.chat_id)
                return {"status": "pont-desabonne"}
            return {"status": "pont-ignore"}

        tenant = wam.tenant_for_session(s, payload.get("session", ""))
        if tenant is None:
            return {"status": "unknown-session"}
        # Supervision : WAHA pousse les changements d'état de session.
        if payload.get("event") == "session.status":
            new = (payload.get("payload") or {}).get("status") or ""
            row = s.query(models.WaSession).filter_by(tenant_id=tenant.id).first()
            if row and new:
                from saas import health as _health
                if _health.est_incident(row.status, new):
                    s.add(models.SessionIncident(tenant_id=tenant.id, status=new, note=f"{row.status} -> {new}"))
                row.status = new
                if new == "WORKING":
                    row.last_seen = datetime.utcnow()
                    # Sans ceci, le destinataire qui n'a pas enregistré le
                    # numéro voit le nom du téléphone qui a scanné le QR code,
                    # pas celui de l'établissement.
                    try:
                        wam.definir_nom_profil(tenant)
                    except Exception:
                        logger.exception("Nom WhatsApp non appliqué (tenant #%s)", tenant.id)
                s.commit()
            return {"status": "session-status"}
        if (getattr(tenant, "status", "active") or "active") != "active":
            return {"status": "suspended"}
        channel = (channel_factory or wam.channel_for)(tenant)
        br = brain
        vision_fn = vision_analyze
        transcribe_fn = transcribe
        if br is None:
            import anthropic
            from brain.brain import Brain

            client = anthropic.Anthropic()
            br = Brain(client, costs.modele_effectif(s, tenant, s.get(models.Subscription, tenant.id)))
            if vision_fn is None:
                from saas.vision import analyze_image

                _mv = costs.modele_tache("vision", tenant.wapy_model)

                def vision_fn(image_bytes, media_type, _c=client, _m=_mv, _tid=tenant.id):
                    return analyze_image(
                        _c, _m, image_bytes, media_type,
                        on_conso=lambda c: costs.enregistrer(s, _tid, "vision", _m, c),
                    )
            if transcribe_fn is None:
                from saas.transcribe import transcribe_audio
                transcribe_fn = transcribe_audio
        # process_incoming est BLOQUANT (appel LLM synchrone). On l'exécute dans un
        # thread pour NE PAS figer la boucle asyncio : les messages de plusieurs
        # conversations/établissements sont alors traités en parallèle (chaque requête
        # a sa propre session DB -> aucune donnée partagée, aucun mélange de réponses).
        async def _traiter(textes=None):
            # Un seul cycle pour tout le lot : le cerveau voit la demande complète
            # au lieu de répondre à chaque fragment séparément.
            charge = fusionner(payload, textes)
            res = await run_in_threadpool(
                process_incoming, s, channel, br, tenant, charge,
                vision_analyze=vision_fn, transcribe=transcribe_fn,
            )
            # Rien n'a été envoyé au client : on retire l'indicateur « écrit… »,
            # sinon il resterait affiché jusqu'à son expiration côté WhatsApp.
            if apercu is not None and (res or {}).get("status") in _STATUTS_MUETS:
                await run_in_threadpool(_sans_erreur, channel.stop_typing, apercu.chat_id)
            return res

        apercu = channel.parse_incoming(payload)
        # On ne regroupe que du texte simple. Un média porte une URL dans SA charge
        # utile (fusionner les corps la perdrait), et une réponse citée désigne une
        # cible précise du relais staff : ces deux cas passent immédiatement.
        regroupable = (
            apercu is not None
            and not apercu.from_me
            and not apercu.is_group
            and not apercu.media_url
            and not apercu.media_type
            and not apercu.quoted_id
            and bool((apercu.text or "").strip())
        )
        if not regroupable:
            return await _traiter()

        def _ecrire():
            # Appel HTTP vers WAHA : hors boucle asyncio, et sans l'attendre —
            # l'indicateur est un confort, pas une étape du traitement.
            asyncio.create_task(
                run_in_threadpool(_sans_erreur, channel.start_typing, apercu.chat_id))

        return await regroupeur.soumettre(
            (tenant.id, apercu.chat_id), apercu.text, _traiter, avant_attente=_ecrire,
        )

    return app


app = create_app(init=True)
