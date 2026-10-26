"""WAHA multi-sessions : une session WhatsApp par tenant.

`session_name(tenant) = "t{id}"`. Le webhook résout le tenant depuis la session.
Les appels réseau (start/qr/status) sont utilisés par l'onboarding (P2).
"""
import os

import requests

from channel.waha import WahaProvider
from saas import models

WAHA_BASE_URL = os.environ.get("WAHA_BASE_URL", "http://localhost:3000")
WAHA_API_KEY = os.environ.get("WHATSAPP_API_KEY", "").strip()


def session_name(tenant_id: int) -> str:
    return f"t{tenant_id}"


def channel_for(tenant) -> WahaProvider:
    return WahaProvider(WAHA_BASE_URL, session_name(tenant.id), WAHA_API_KEY)


# --- Pont développeurs : instance WAHA distincte ----------------------------
#
# Séparée de celle des assistants, et pas seulement par principe. Un développeur
# qui pousse du volume ne doit pas pouvoir dégrader le bot d'un client qui paie,
# et un incident sur l'une des deux instances ne doit pas toucher l'autre.
# En développement, faute des deux variables, tout retombe sur l'instance unique.
WAHA_PONT_BASE_URL = os.environ.get("WAHA_PONT_BASE_URL", "").strip() or WAHA_BASE_URL
WAHA_PONT_API_KEY = os.environ.get("WHATSAPP_PONT_API_KEY", "").strip() or WAHA_API_KEY


def channel_pont(sname: str) -> WahaProvider:
    """Canal d'une session de pont. Ne suit pas la convention `t{id}` des tenants."""
    return WahaProvider(WAHA_PONT_BASE_URL, sname, WAHA_PONT_API_KEY)


def pont_isole() -> bool:
    """Vrai si le pont tourne bien sur son instance dédiée (contrôle d'exploitation)."""
    return WAHA_PONT_BASE_URL != WAHA_BASE_URL


def _entetes_pont() -> dict:
    return {"X-Api-Key": WAHA_PONT_API_KEY} if WAHA_PONT_API_KEY else {}


def demarrer_session_pont(sname: str, webhook_url: str) -> None:
    """Démarre une session sur l'instance du pont, à zéro.

    Pas de store NOWEB ici, contrairement aux assistants : le pont n'a pas à
    résoudre les @lid puisqu'il ne reconnaît personne et ne répond à personne.
    Moins d'état conservé, moins de mémoire, moins de données au repos.
    """
    try:
        requests.delete(f"{WAHA_PONT_BASE_URL}/api/sessions/{sname}",
                        headers=_entetes_pont(), timeout=15)
    except Exception:
        pass
    requests.post(
        f"{WAHA_PONT_BASE_URL}/api/sessions",
        json={
            "name": sname,
            "start": True,
            "config": {
                "webhooks": [{"url": webhook_url, "events": EVENEMENTS_PONT}],
                "client": {"deviceName": "Wapy Pont", "browserName": "Wapy"},
            },
        },
        headers=_entetes_pont(),
        timeout=30,
    )


# `message.ack` : accusés de remise (serveur, appareil, lu). Sans eux, un envoi
# accepté par WhatsApp reste « accepté » à jamais, livré ou non.
EVENEMENTS_PONT = ["message", "session.status", "message.ack"]


def config_session_pont(sname: str) -> dict | None:
    """Configuration actuelle d'une session de pont, ou None si introuvable."""
    try:
        r = requests.get(f"{WAHA_PONT_BASE_URL}/api/sessions/{sname}",
                         headers=_entetes_pont(), timeout=15)
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("config") or {}
    except Exception:
        return None


def _put_config_pont(sname: str, webhook_url: str) -> bool:
    try:
        r = requests.put(
            f"{WAHA_PONT_BASE_URL}/api/sessions/{sname}",
            json={"config": {
                "webhooks": [{"url": webhook_url, "events": EVENEMENTS_PONT}],
                "client": {"deviceName": "Wapy Pont", "browserName": "Wapy"},
            }},
            headers=_entetes_pont(), timeout=30,
        )
        return r.status_code < 300
    except Exception:
        return False


def aligner_webhooks_pont(sname: str, webhook_url: str) -> str:
    """Donne à une session existante les évènements de `EVENEMENTS_PONT`,
    seulement s'ils lui manquent.

    WAHA REDÉMARRE une session à chaque PUT de sa configuration. Reconfigurer
    sans regarder coupait donc chaque numéro de développeur à chaque
    déploiement (constaté le 14/09/2026 sur `pont2`). On lit d'abord, on
    n'écrit que si nécessaire : une fois par session, au plus.
    """
    config = config_session_pont(sname)
    if config is None:
        return "introuvable"
    evenements = set()
    for w in config.get("webhooks") or []:
        evenements.update(w.get("events") or [])
    if set(EVENEMENTS_PONT) <= evenements:
        return "deja-a-jour"
    return "reconfiguree" if _put_config_pont(sname, webhook_url) else "echec"


def supprimer_session_pont(sname: str) -> None:
    """Déconnecte et efface la session WhatsApp d'un compte de pont supprimé.
    Au mieux : si l'instance ne répond pas, le compte est supprimé quand même."""
    for method, path in (
        ("post", f"/api/sessions/{sname}/logout"),
        ("post", f"/api/sessions/{sname}/stop"),
        ("delete", f"/api/sessions/{sname}"),
    ):
        try:
            getattr(requests, method)(f"{WAHA_PONT_BASE_URL}{path}", headers=_entetes_pont(), timeout=15)
        except Exception:
            pass


def qr_pont(sname: str) -> bytes:
    r = requests.get(f"{WAHA_PONT_BASE_URL}/api/{sname}/auth/qr?format=image",
                     headers=_entetes_pont(), timeout=30)
    r.raise_for_status()
    return r.content


def etat_pont(sname: str) -> str:
    try:
        r = requests.get(f"{WAHA_PONT_BASE_URL}/api/sessions/{sname}",
                         headers=_entetes_pont(), timeout=15)
        if r.status_code == 404:
            return "STOPPED"
        r.raise_for_status()
        return (r.json() or {}).get("status") or "UNKNOWN"
    except Exception:
        return "UNKNOWN"


def tenant_for_session(session, sname: str):
    """Résout le tenant depuis le nom de session WAHA (table WaSession, sinon 't{id}')."""
    row = session.query(models.WaSession).filter_by(session_name=sname).first()
    if row:
        return session.get(models.Tenant, row.tenant_id)
    if sname.startswith("t") and sname[1:].isdigit():
        return session.get(models.Tenant, int(sname[1:]))
    return None


def _headers() -> dict:
    return {"X-Api-Key": WAHA_API_KEY} if WAHA_API_KEY else {}


def _delete_session(sname: str) -> None:
    for method, path in (("post", f"/api/sessions/{sname}/stop"), ("delete", f"/api/sessions/{sname}")):
        try:
            getattr(requests, method)(f"{WAHA_BASE_URL}{path}", headers=_headers(), timeout=15)
        except Exception:
            pass


def start_session(tenant, webhook_url: str) -> None:
    """Démarre une session WhatsApp propre (repart de zéro pour éviter l'état FAILED
    / le 422 'already exists', et permettre de lier un autre numéro)."""
    sname = session_name(tenant.id)
    _delete_session(sname)
    requests.post(
        f"{WAHA_BASE_URL}/api/sessions",
        json={
            "name": sname,
            "start": True,
            "config": {
                "webhooks": [{"url": webhook_url, "events": ["message", "session.status"]}],
                # Nom affiché dans « Appareils connectés » de WhatsApp (branding).
                # Supporté par WAHA >= 2025.12 ; ignoré par les versions plus anciennes.
                "client": {"deviceName": "Wapy", "browserName": "Wapy"},
                # Store NOWEB : nécessaire pour résoudre @lid -> numéro (reconnaissance
                # auto du personnel). WAHA attend `full_sync` (snake_case) selon la version ;
                # on met les deux orthographes par sécurité. Cf. resolve_lid.
                "noweb": {"store": {"enabled": True, "fullSync": True, "full_sync": True}},
            },
        },
        headers=_headers(),
        timeout=30,
    )


def get_qr(tenant) -> bytes:
    sname = session_name(tenant.id)
    r = requests.get(
        f"{WAHA_BASE_URL}/api/{sname}/auth/qr?format=image", headers=_headers(), timeout=30
    )
    r.raise_for_status()
    return r.content


def demander_code_liaison(tenant, numero: str) -> str:
    """Code à 8 caractères à saisir dans WhatsApp (« Lier avec le numéro de téléphone »).

    Pour qui n'a qu'un téléphone : le QR code demande un second écran à scanner.
    La session doit être en attente de liaison (SCAN_QR_CODE)."""
    sname = session_name(tenant.id)
    r = requests.post(
        f"{WAHA_BASE_URL}/api/{sname}/auth/request-code",
        json={"phoneNumber": numero}, headers=_headers(), timeout=40,
    )
    r.raise_for_status()
    return (r.json() or {}).get("code", "")


def list_sessions() -> list[dict]:
    """Liste toutes les sessions WAHA et leur statut (pour la supervision)."""
    r = requests.get(f"{WAHA_BASE_URL}/api/sessions", headers=_headers(), timeout=20)
    r.raise_for_status()
    data = r.json()
    return data if isinstance(data, list) else []


def get_status(tenant) -> str:
    sname = session_name(tenant.id)
    r = requests.get(
        f"{WAHA_BASE_URL}/api/sessions/{sname}", headers=_headers(), timeout=15
    )
    r.raise_for_status()
    return r.json().get("status", "UNKNOWN")


def logout(tenant) -> None:
    """Déconnecte et supprime la session WhatsApp du tenant (pour en lier une autre)."""
    sname = session_name(tenant.id)
    for method, path in (
        ("post", f"/api/sessions/{sname}/logout"),
        ("post", f"/api/sessions/{sname}/stop"),
        ("delete", f"/api/sessions/{sname}"),
    ):
        try:
            getattr(requests, method)(
                f"{WAHA_BASE_URL}{path}", headers=_headers(), timeout=15
            )
        except Exception:
            pass


# --- Nom affiché au destinataire ------------------------------------------
#
# WhatsApp n'affiche jamais le nom du tenant de lui-même. Le destinataire qui
# n'a pas enregistré le numéro voit le nom du téléphone qui a scanné le QR
# code : « Yop » au lieu de « Unico », « Fraternel » au lieu de
# « FRATERNEL PLOMBERIE BTP ». Il faut donc le pousser explicitement.
#
# Limite à connaître : ceci fixe le *pushName*, qui suffit pour les
# notifications et les groupes. Pour qu'un inconnu voie le nom en tête de
# conversation, le compte lié doit être un compte **WhatsApp Business** ; un
# compte personnel continuera d'afficher le numéro. Cf. docs/nom-affiche.md.

NOM_PROFIL_MAX = 25  # limite imposée par WhatsApp


def nom_profil(sname: str) -> str:
    """Nom actuellement affiché par le compte WhatsApp de la session."""
    r = requests.get(f"{WAHA_BASE_URL}/api/{sname}/profile",
                     headers=_headers(), timeout=15)
    r.raise_for_status()
    return ((r.json() or {}).get("name") or "").strip()


def definir_nom_profil(tenant) -> str:
    """Aligne le nom WhatsApp de la session sur celui de l'établissement.

    Renvoie un état plutôt que de lever : appelée depuis le webhook et depuis
    la page de connexion, elle ne doit jamais faire échouer l'appelant pour un
    nom d'affichage.
    """
    voulu = (getattr(tenant, "name", "") or "").strip()[:NOM_PROFIL_MAX]
    if not voulu:
        return "sans-nom"
    sname = session_name(tenant.id)
    # Comparer avant d'écrire : la transition vers WORKING se rejoue à chaque
    # reconnexion, et WhatsApp n'aime pas les écritures de profil répétées.
    try:
        if nom_profil(sname) == voulu:
            return "deja-a-jour"
    except Exception:
        pass
    try:
        r = requests.put(
            f"{WAHA_BASE_URL}/api/{sname}/profile/name",
            json={"name": voulu}, headers=_headers(), timeout=15,
        )
        return "defini" if r.ok else f"echec-{r.status_code}"
    except Exception:
        return "echec"
