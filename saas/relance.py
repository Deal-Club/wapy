"""Relance des comptes qui n'arrivent pas au bout de la configuration.

Un compte peut s'arrêter à quatre endroits : l'adresse jamais confirmée, la
fiche jamais remplie, WhatsApp jamais connecté, ou une session qui a fonctionné
puis est tombée sans que personne le sache. À chacun correspond un e-mail, une
seule fois, qui ramène à l'étape exacte. Un compte qui a avancé n'est plus
relancé : l'étape se recalcule à chaque passage d'après l'état réel.

Les comptes de l'équipe (RELANCE_EXCLUS, ADMIN_EMAILS) ne reçoivent rien.
Les étapes d'accueil ne visent que les comptes créés depuis RELANCE_DEPUIS :
les inscrits plus anciens sont contactés à la main, pas par une rafale
automatique le jour du déploiement.
"""
import logging
import os
from datetime import datetime, timedelta
from html import escape

from saas import auth, config_repo, models, notify
from saas.health import DOWN_STATES, SCAN_STATES

logger = logging.getLogger("wapy.relance")

# Heures d'envoi (UTC) : on ne réveille personne la nuit.
HEURE_DEBUT, HEURE_FIN = 7, 20
# Un même compte ne reçoit pas deux relances à moins de ce délai.
ESPACEMENT = timedelta(hours=20)
MAX_PAR_CYCLE = 10

DELAI_VERIFICATION = timedelta(hours=1)
DELAI_FICHE = timedelta(hours=3)
DELAI_WHATSAPP = timedelta(hours=24)
DELAI_AIDE = timedelta(hours=72)

# Session tombée : un rappel au plus tous les 7 jours, trois fois au plus, et
# seulement si elle a fonctionné récemment (sinon le compte est abandonné).
DELAI_SESSION = timedelta(hours=2)
REPRISE_SESSION = timedelta(days=7)
MAX_SESSION = 3
FRAICHEUR_SESSION = timedelta(days=30)

CHAMPS_FICHE = ("description", "infos", "tables", "faq", "documents")


def _liste(var: str) -> set[str]:
    return {x.strip().lower() for x in os.environ.get(var, "").split(",") if x.strip()}


def exclus() -> set[str]:
    return _liste("RELANCE_EXCLUS") | _liste("ADMIN_EMAILS")


def depuis() -> datetime:
    brut = os.environ.get("RELANCE_DEPUIS", "2026-10-23")
    try:
        return datetime.fromisoformat(brut)
    except ValueError:
        return datetime(2026, 10, 23)


def actif() -> bool:
    return os.environ.get("RELANCE_ACTIVE", "1") != "0" and notify.email_enabled()


def fiche_remplie(s, tenant_id: int) -> bool:
    cfg = config_repo.get_config(s, tenant_id)
    return any(cfg.get(c) for c in CHAMPS_FICHE)


def etape(s, user, now: datetime) -> str | None:
    """L'étape de relance due pour ce compte, ou None. Ne regarde pas ce qui a
    déjà été envoyé : c'est `cycle` qui filtre."""
    age = now - (user.created_at or now)
    wa = s.query(models.WaSession).filter_by(tenant_id=user.tenant_id).first()
    a_fonctionne = bool(wa and wa.last_seen)

    if wa and a_fonctionne and wa.status in (DOWN_STATES | SCAN_STATES):
        if now - wa.last_seen >= DELAI_SESSION and now - wa.last_seen <= FRAICHEUR_SESSION:
            return "session"
        return None
    if wa and wa.status == "WORKING":
        return None

    if user.created_at is None or user.created_at < depuis():
        return None
    if not auth.est_verifie(user):
        return "verification" if age >= DELAI_VERIFICATION else None
    if not fiche_remplie(s, user.tenant_id):
        return "fiche" if age >= DELAI_FICHE else None
    if age >= DELAI_AIDE:
        return "aide"
    if age >= DELAI_WHATSAPP:
        return "whatsapp"
    return None


def _lien_aide() -> tuple[str, str]:
    """Le lien de contact de l'équipe : WhatsApp si un numéro est publié, sinon e-mail."""
    num = "".join(c for c in os.environ.get("SUPPORT_WHATSAPP", "") if c.isdigit())
    if num:
        return "Écrire à l'équipe sur WhatsApp", f"https://wa.me/{num}"
    return "Écrire à l'équipe", "mailto:contact@wapy.pro"


def rediger(kind: str, user, tenant, public: str) -> tuple[str, str, str, list[str], str, str]:
    """(objet, titre, intro, lignes HTML, libellé du bouton, url) pour une étape."""
    nom = escape(tenant.name or "votre établissement")
    ok_label, ok_url = "Reprendre ma configuration", f"{public}/dashboard"
    aide_label, aide_url = _lien_aide()
    reponse = "Vous pouvez aussi répondre directement à cet e-mail : une personne vous lira."

    if kind == "verification":
        token = auth.sign_verification("etablissement", user.id, user.email)
        return (
            "Wapy : confirmez votre adresse pour démarrer",
            "Une dernière étape avant de commencer",
            f"Votre compte pour « {nom} » est créé, mais l'adresse n'est pas encore confirmée.",
            ["Sans cette confirmation, vous ne pouvez pas connecter votre numéro WhatsApp.",
             "Cliquez ci-dessous : c'est l'affaire de dix secondes. Le lien est valable trois jours.",
             reponse],
            "Confirmer mon adresse", f"{public}/auth/verifier?token={token}",
        )
    if kind == "fiche":
        return (
            "Wapy : votre assistant attend les infos de votre activité",
            "Dites à l'assistant ce qu'il doit répondre",
            f"Le compte de « {nom} » est prêt, mais la fiche de votre activité est vide.",
            ["Quelques lignes suffisent : horaires, prix, adresse, ce que vous vendez. "
             "C'est ce que l'assistant répondra à vos clients.",
             "Trois minutes, et vous pouvez le tester tout de suite.", reponse],
            ok_label, ok_url,
        )
    if kind == "whatsapp":
        return (
            "Wapy : connectez WhatsApp en deux minutes",
            "Il ne reste qu'à connecter votre WhatsApp",
            f"La fiche de « {nom} » est remplie. Il manque une seule chose : le lien avec votre numéro.",
            ["Dans le tableau de bord, scannez le QR code avec votre téléphone, comme pour WhatsApp Web.",
             "Si l'écran du QR code ne s'affiche pas ou si le scan échoue, dites-le-nous : "
             "nous le faisons avec vous.", reponse],
            ok_label, ok_url,
        )
    if kind == "aide":
        return (
            "Wapy : on peut le configurer avec vous",
            "Une difficulté pour configurer votre compte ?",
            f"Vous avez ouvert un compte pour « {nom} » il y a quelques jours, sans aller jusqu'à l'assistant actif.",
            ["Ça arrive souvent : la connexion de WhatsApp ou la fiche peuvent sembler techniques.",
             "Notre équipe est disponible pour vous aider, par message ou par appel de quinze minutes. "
             "Dites-nous simplement ce qui vous bloque.", reponse],
            aide_label, aide_url,
        )
    if kind == "rouvert":
        verifie = auth.est_verifie(user)
        lien = (ok_label, ok_url) if verifie else (
            "Confirmer mon adresse",
            f"{public}/auth/verifier?token={auth.sign_verification('etablissement', user.id, user.email)}",
        )
        return (
            "Wapy : votre essai est rouvert pour 30 jours",
            "Votre assistant est de nouveau actif, 30 jours offerts",
            f"Vous aviez ouvert un compte pour « {nom} », et l'essai s'est arrêté avant que vous ayez pu "
            "voir l'assistant travailler. Nous l'avons rouvert, gratuitement et sans carte bancaire.",
            ["Si la configuration ou la connexion de WhatsApp vous a bloqué, c'était à nous de vous aider : "
             "notre équipe peut tout faire avec vous, par message ou par appel de quinze minutes.",
             reponse],
            *lien,
        )
    # session
    return (
        "Wapy : votre WhatsApp est déconnecté",
        "Votre assistant ne répond plus à vos clients",
        f"La connexion WhatsApp de « {nom} » s'est interrompue.",
        ["Tant qu'elle n'est pas rétablie, les messages de vos clients restent sans réponse automatique.",
         "Ouvrez le tableau de bord et scannez de nouveau le QR code : une minute suffit.",
         "Si la déconnexion revient, écrivez-nous : nous chercherons la cause avec vous."],
        "Reconnecter mon WhatsApp", ok_url,
    )


def _texte(titre, intro, lignes, label, url) -> str:
    corps = "\n".join(lignes)
    return f"{titre}\n\n{intro}\n\n{corps}\n\n{label} : {url}\n\nL'équipe Wapy"


def _deja(s, user_id: int, kind: str) -> list:
    return s.query(models.Relance).filter_by(user_id=user_id, kind=kind).order_by(models.Relance.id).all()


def a_envoyer(s, user, kind: str, now: datetime) -> bool:
    deja = _deja(s, user.id, kind)
    if kind != "session":
        return not deja
    if len(deja) >= MAX_SESSION:
        return False
    return not deja or now - deja[-1].created_at >= REPRISE_SESSION


def cycle(session_factory, now: datetime | None = None, envoyer=None, public: str | None = None) -> int:
    """Un passage : envoie ce qui est dû. Renvoie le nombre d'e-mails envoyés."""
    if not actif():
        return 0
    now = now or datetime.utcnow()
    if not HEURE_DEBUT <= now.hour < HEURE_FIN:
        return 0
    envoyer = envoyer or notify.send_email
    public = public or os.environ.get("PUBLIC_URL", "https://wapy.pro")
    ecartes = exclus()
    envoyes = 0
    s = session_factory()
    try:
        comptes = s.query(models.User).filter(models.User.role == "owner").order_by(models.User.id).all()
        for user in comptes:
            if envoyes >= MAX_PAR_CYCLE:
                break
            if (user.email or "").lower() in ecartes:
                continue
            tenant = s.get(models.Tenant, user.tenant_id)
            if tenant is None or (tenant.status or "active") != "active":
                continue
            kind = etape(s, user, now)
            if not kind or not a_envoyer(s, user, kind, now):
                continue
            derniere = (
                s.query(models.Relance).filter_by(user_id=user.id)
                .order_by(models.Relance.id.desc()).first()
            )
            if derniere and now - derniere.created_at < ESPACEMENT:
                continue
            objet, titre, intro, lignes, label, url = rediger(kind, user, tenant, public)
            texte = f"{titre}\n\n{intro}\n\n" + "\n".join(lignes) + f"\n\n{label} : {url}\n\nL'équipe Wapy"
            html = notify.render_email(titre, intro, lignes, label, url)
            if not envoyer(user.email, objet, texte, html=html):
                continue
            s.add(models.Relance(user_id=user.id, kind=kind, created_at=now))
            s.commit()
            envoyes += 1
            logger.info("Relance %s envoyée à %s", kind, auth.masquer_email(user.email))
            _prevenir_equipe(kind, tenant, user)
    finally:
        s.close()
    return envoyes


def _prevenir_equipe(kind: str, tenant, user) -> None:
    """Un mot à l'opérateur, pour qu'il puisse enchaîner à la main."""
    try:
        from saas import telegram
        telegram.envoyer(
            f"📨 Relance « {kind} » envoyée\n{telegram._echapper(tenant.name)}\n{telegram._echapper(user.email)}"
        )
    except Exception:
        logger.exception("Telegram : relance non signalée")


# --- Essai : prolongation et réouverture (opérations ponctuelles) -------------

def etendre_essais(session_factory, jours: int, now: datetime | None = None) -> list[int]:
    """Aligne les essais en cours sur la durée annoncée : fin = inscription + `jours`,
    jamais raccourcie. Renvoie les établissements touchés."""
    now = now or datetime.utcnow()
    touches = []
    s = session_factory()
    try:
        for sub in s.query(models.Subscription).filter_by(status="trial").all():
            tenant = s.get(models.Tenant, sub.tenant_id)
            debut = tenant.created_at if tenant and tenant.created_at else now
            fin = debut + timedelta(days=jours)
            if not sub.current_period_end or sub.current_period_end < fin:
                sub.current_period_end = fin
                touches.append(sub.tenant_id)
        s.commit()
    finally:
        s.close()
    return touches


def rouvrir_essais(session_factory, user_ids: list[int], jours: int, now: datetime | None = None,
                   envoyer=None, public: str | None = None) -> list[int]:
    """Rouvre l'essai de comptes expirés pour `jours` jours à partir de maintenant et
    leur écrit une fois. Ignore un compte dont l'essai court déjà ou qui a payé."""
    from saas import billing

    now = now or datetime.utcnow()
    envoyer = envoyer or notify.send_email
    public = public or os.environ.get("PUBLIC_URL", "https://wapy.pro")
    rouverts = []
    s = session_factory()
    try:
        for uid in user_ids:
            user = s.get(models.User, uid)
            tenant = s.get(models.Tenant, user.tenant_id) if user else None
            sub = s.query(models.Subscription).filter_by(tenant_id=tenant.id).first() if tenant else None
            if not sub or sub.status != "expired" or _deja(s, uid, "rouvert"):
                continue
            objet, titre, intro, lignes, label, url = rediger("rouvert", user, tenant, public)
            texte = _texte(titre, intro, lignes, label, url)
            html = notify.render_email(titre, intro, lignes, label, url)
            if not envoyer(user.email, objet, texte, html=html):
                continue
            sub.status = "trial"
            sub.current_period_end = now + timedelta(days=jours)
            tenant.status = "active"
            tenant.wapy_model = billing.TRIAL_ENT["model"] or tenant.wapy_model
            s.add(models.Relance(user_id=uid, kind="rouvert", created_at=now))
            s.commit()
            rouverts.append(uid)
            logger.info("Essai rouvert pour le compte #%s", uid)
    finally:
        s.close()
    return rouverts
