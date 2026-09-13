"""Authentification : hash mot de passe (bcrypt), JWT, signup/login."""
import os
import re
import time
from datetime import datetime

import bcrypt
import jwt

from saas import models

# Valeur qui servait autrefois de repli. Elle est dans l'historique Git, donc
# publique : elle est refusée explicitement, sans quoi un déploiement qui la
# reprendrait n'aurait aucune sécurité tout en semblant configuré.
_ANCIEN_REPLI = "dev-secret-change-me"


def _lire_jwt_secret() -> str:
    """Secret de signature des jetons. Absent ou trivial : on refuse de démarrer.

    Un repli permissif signait les jetons d'authentification avec une chaîne
    présente dans le dépôt : quiconque lisait le code pouvait forger un jeton
    d'administrateur. Une API qui refuse de démarrer est un incident visible en
    trente secondes ; une API qui démarre avec un secret connu ne se voit pas.
    """
    secret = os.environ.get("JWT_SECRET", "").strip()
    if not secret or secret == _ANCIEN_REPLI:
        raise RuntimeError(
            "JWT_SECRET manquant ou trivial. Renseigne-le dans l'environnement "
            "avec 32 caractères aléatoires ou plus (les jetons d'authentification "
            "sont signés avec) : python -c \"import secrets;print(secrets.token_urlsafe(32))\""
        )
    return secret


JWT_SECRET = _lire_jwt_secret()
JWT_ALGO = "HS256"
# Trente jours. À sept jours, l'administrateur retrouvait chaque semaine un
# tableau de bord figé sur « Chargement… » : le jeton avait expiré et rien ne le
# disait. L'expiration est désormais traitée côté web (retour à la connexion),
# mais un délai plus long évite de l'imposer sans raison.
TOKEN_TTL = 60 * 60 * 24 * 30


class SignupError(Exception):
    pass


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode(), hashed.encode())
    except Exception:
        return False


# Un jeton plus vieux que cela est remplacé par `/api/me` : qui revient chaque
# jour n'est jamais déconnecté, qui s'absente un mois doit se reconnecter.
RENOUVELLEMENT_APRES = 60 * 60 * 24


def create_token(user_id: int, tenant_id: int, now: int | None = None, sv: int = 1) -> str:
    """`sv` : version de session du compte. Un jeton dont la version n'est
    plus celle du compte est refusé (déconnexion de partout, réinitialisation)."""
    now = now or int(time.time())
    payload = {"uid": user_id, "tid": tenant_id, "sv": sv, "iat": now, "exp": now + TOKEN_TTL}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def token_pour(user, now: int | None = None) -> str:
    return create_token(user.id, user.tenant_id, now=now, sv=user.session_version or 1)


def session_valide(claims: dict, compte) -> bool:
    """Les jetons émis avant la colonne `session_version` n'ont pas de `sv` :
    ils valent 1, la version de départ. Personne n'est déconnecté par le déploiement."""
    return int(claims.get("sv", 1)) == int(compte.session_version or 1)


def a_renouveler(claims: dict, now: int | None = None) -> bool:
    now = now or int(time.time())
    return now - int(claims.get("iat", now)) > RENOUVELLEMENT_APRES


def revoquer_sessions(compte) -> None:
    """Invalide tous les jetons du compte. Le prochain jeton émis porte la nouvelle version."""
    compte.session_version = int(compte.session_version or 1) + 1


def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])


STATE_TTL = 600  # 10 min : durée d'un aller-retour OAuth


def sign_state(tenant_id: int, user_id: int, purpose: str, now: int | None = None,
               nonce: str = "") -> str:
    """Jeton court signé transporté dans un flux OAuth (paramètre `state`).

    `nonce` : valeur aléatoire également posée dans un cookie du navigateur qui
    lance le flux. Au retour, les deux doivent coïncider : sans cela, un tiers
    pourrait faire ouvrir à quelqu'un d'autre le retour de SON propre flux, et
    lui faire porter sa session (login CSRF).
    """
    now = now or int(time.time())
    payload = {"tid": tenant_id, "uid": user_id, "purpose": purpose,
               "iat": now, "exp": now + STATE_TTL}
    if nonce:
        payload["nonce"] = nonce
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def verify_state(token: str, purpose: str) -> dict:
    """Valide un `state` OAuth (signature, expiration, finalité). Lève en cas d'échec."""
    d = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    if d.get("purpose") != purpose:
        raise ValueError("state: finalité invalide")
    return d


# --- Réinitialisation du mot de passe ---------------------------------------
#
# Le lien envoyé par e-mail porte un jeton signé, court, lié à l'empreinte du
# hash courant : dès que le mot de passe change, l'empreinte change et le lien
# ne vaut plus rien. Usage unique sans table ni colonne supplémentaire.

RESET_TTL = 3600  # 1 h : le temps de lire l'e-mail, pas plus

ESPACES = ("etablissement", "pont")


def _empreinte_hash(password_hash: str) -> str:
    import hashlib
    return hashlib.sha256((password_hash or "").encode()).hexdigest()[:16]


def sign_reset(espace: str, compte_id: int, password_hash: str, now: int | None = None) -> str:
    now = now or int(time.time())
    payload = {"purpose": "reset", "esp": espace, "cid": compte_id,
               "emp": _empreinte_hash(password_hash), "iat": now, "exp": now + RESET_TTL}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def compte_pour_reset(session, token: str):
    """Le compte visé par un lien de réinitialisation, ou None si le lien est
    invalide, expiré, déjà utilisé ou forgé. Renvoie `(espace, compte)`."""
    try:
        d = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except Exception:
        return None
    if d.get("purpose") != "reset" or d.get("esp") not in ESPACES:
        return None
    modele = models.User if d["esp"] == "etablissement" else models.PontApp
    compte = session.get(modele, d.get("cid"))
    if not compte or _empreinte_hash(compte.password_hash) != d.get("emp"):
        return None
    return d["esp"], compte


# --- Vérification de l'adresse ----------------------------------------------
#
# Un lien signé, envoyé à l'inscription, lié à l'adresse du moment : si
# l'adresse du compte changeait entre-temps, le lien ne vaudrait plus rien.

VERIF_TTL = 3 * 24 * 3600


def sign_verification(espace: str, compte_id: int, email: str, now: int | None = None) -> str:
    now = now or int(time.time())
    payload = {"purpose": "verif", "esp": espace, "cid": compte_id, "email": (email or "").lower(),
               "iat": now, "exp": now + VERIF_TTL}
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def compte_pour_verification(session, token: str):
    """`(espace, compte)` visé par un lien de vérification valide, sinon None."""
    try:
        d = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except Exception:
        return None
    if d.get("purpose") != "verif" or d.get("esp") not in ESPACES:
        return None
    modele = models.User if d["esp"] == "etablissement" else models.PontApp
    compte = session.get(modele, d.get("cid"))
    if not compte or (compte.email or "").lower() != d.get("email"):
        return None
    return d["esp"], compte


def est_verifie(compte) -> bool:
    return bool(getattr(compte, "email_verifie_le", None))


def comptes_par_email(session, email: str) -> list:
    """Tous les comptes portant cette adresse, dans les deux espaces.

    Une même adresse peut tenir un établissement et un compte de pont : les
    deux existent déjà en production. Chacun reçoit son propre lien.
    """
    email = (email or "").strip().lower()
    out = []
    user = session.query(models.User).filter_by(email=email).first()
    if user:
        out.append(("etablissement", user))
    app = session.query(models.PontApp).filter_by(email=email).first()
    if app:
        out.append(("pont", app))
    return out


def masquer_email(email: str) -> str:
    """`prenom.nom@gmail.com` devient `p***@gmail.com` : assez pour reconnaître
    une personne dans un journal, pas assez pour l'y trouver."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return "***"
    local, domaine = email.split("@", 1)
    return f"{local[:1]}***@{domaine}"


def admin_emails() -> set[str]:
    """Emails super-admin plateforme (opérateur Wapy), depuis l'env ADMIN_EMAILS."""
    return {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}


def is_admin(email: str) -> bool:
    return (email or "").strip().lower() in admin_emails()


def create_agent(session, tenant_id: int, email: str, password: str, must_change: bool = True):
    """Crée un membre d'équipe (rôle agent) rattaché à un tenant existant."""
    email = email.strip().lower()
    if session.query(models.User).filter_by(email=email).first():
        raise SignupError("email déjà utilisé")
    # Invité par le propriétaire, qui répond de l'adresse : pas de lien à
    # cliquer. Un agent ne peut de toute façon rien faire de ce que la
    # vérification protège (connecter un numéro, émettre une clé).
    user = models.User(
        tenant_id=tenant_id, email=email, password_hash=hash_password(password),
        role="agent", must_change_password=must_change,
        email_verifie_le=datetime.utcnow(),
    )
    session.add(user)
    session.commit()
    return user


def set_password(session, user, new_password: str) -> None:
    """Change le mot de passe et lève l'obligation de changement."""
    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    session.commit()


def gen_password(n: int = 10) -> str:
    """Mot de passe temporaire lisible (sans caractères ambigus)."""
    import secrets
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(n))


def _slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return s or "resto"


def signup(session, email: str, password: str, resto_nom: str):
    email = email.strip().lower()
    if session.query(models.User).filter_by(email=email).first():
        raise SignupError("email déjà utilisé")
    tenant = models.Tenant(name=resto_nom, slug=_slug(resto_nom))
    session.add(tenant)
    session.flush()
    user = models.User(
        tenant_id=tenant.id, email=email, password_hash=hash_password(password)
    )
    session.add(user)
    session.commit()
    return user, tenant


def authenticate(session, email: str, password: str):
    email = email.strip().lower()
    user = session.query(models.User).filter_by(email=email).first()
    if user and verify_password(password, user.password_hash):
        return user
    return None
