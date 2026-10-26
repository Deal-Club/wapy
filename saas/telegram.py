"""Telegram pour l'opérateur : être prévenu des inscriptions, valider un compte
de pont depuis le téléphone.

Deux sens. Sortant : `sendMessage` avec, quand une décision est attendue, des
boutons en ligne. Entrant : Telegram appelle `POST /telegram/webhook` quand un
bouton est pressé ; l'appel porte l'en-tête secret convenu au `setWebhook`, et
seul le chat de l'opérateur (`TELEGRAM_CHAT_ID`) est écouté. Sans ces deux
verrous, n'importe qui connaissant l'URL validerait des comptes.

Silencieux si non configuré. Aucun envoi ne fait échouer une inscription.
"""
import logging
import os

import requests

logger = logging.getLogger("wapy.saas")

API = "https://api.telegram.org"


def token() -> str:
    return os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()


def chat_id() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def secret_webhook() -> str:
    return os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()


def configure() -> bool:
    return bool(token() and chat_id())


def _post(methode: str, **charge) -> dict:
    """Un appel à l'API du bot. Renvoie {} en cas d'échec, jamais d'exception."""
    try:
        r = requests.post(f"{API}/bot{token()}/{methode}", json=charge, timeout=10)
        if r.status_code != 200:
            logger.warning("Telegram %s : HTTP %s %s", methode, r.status_code, r.text[:200])
            return {}
        return r.json() or {}
    except Exception as e:
        # Le message d'une erreur `requests` cite l'URL, qui contient le jeton du bot :
        # le type seul est journalisé.
        logger.warning("Telegram %s : erreur %s", methode, type(e).__name__)
        return {}


def envoyer(texte: str, boutons: list[list[tuple[str, str]]] | None = None) -> bool:
    """Message à l'opérateur. `boutons` : lignes de (libellé, callback_data)."""
    if not configure():
        return False
    charge = {"chat_id": chat_id(), "text": texte[:4000], "parse_mode": "HTML",
              "disable_web_page_preview": True}
    if boutons:
        charge["reply_markup"] = {
            "inline_keyboard": [[{"text": t, "callback_data": d} for t, d in ligne] for ligne in boutons]
        }
    return bool(_post("sendMessage", **charge))


def _echapper(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _boutons_pont(pid: int) -> list[list[tuple[str, str]]]:
    return [[("✅ Valider", f"pont:valider:{pid}"), ("⛔ Suspendre", f"pont:suspendre:{pid}")]]


# --- Notifications sortantes --------------------------------------------------

def inscription_etablissement(user, tenant) -> bool:
    return envoyer(
        "🏪 <b>Nouvel établissement</b>\n"
        f"{_echapper(tenant.name)}\n{_echapper(user.email)}\n"
        "Essai gratuit ouvert. Rien à valider."
    )


def inscription_pont(app) -> bool:
    """À l'inscription : information seulement. La validation attend que les
    conditions soient acceptées, le bouton viendra à ce moment-là."""
    return envoyer(
        "🔌 <b>Nouveau compte développeur (pont)</b>\n"
        f"{_echapper(app.nom)}\n{_echapper(app.email)}\n"
        "Il doit encore confirmer son adresse et accepter les conditions : "
        "vous recevrez alors les boutons de validation."
    )


def pont_a_valider(app) -> bool:
    """Conditions acceptées : le compte attend votre décision."""
    return envoyer(
        "🔔 <b>Compte développeur à valider</b>\n"
        f"{_echapper(app.nom)}\n{_echapper(app.email)}\n"
        f"Statut : {app.statut} · adresse {'vérifiée' if app.email_verifie_le else 'non vérifiée'}",
        _boutons_pont(app.id),
    )


# --- Webhook entrant ---------------------------------------------------------

def installer_webhook(url: str) -> bool:
    """Déclare l'URL de retour à Telegram (au démarrage de l'API)."""
    if not configure() or not secret_webhook():
        return False
    r = _post("setWebhook", url=url, secret_token=secret_webhook(),
              allowed_updates=["callback_query"], drop_pending_updates=False)
    ok = bool(r.get("ok"))
    (logger.info if ok else logger.warning)("Telegram : webhook %s (%s)", "installé" if ok else "refusé", url)
    return ok


def requete_legitime(entete_secret: str | None, chat: str | int | None) -> bool:
    """Le secret du webhook ET le chat de l'opérateur. Les deux, toujours."""
    return bool(secret_webhook()) and entete_secret == secret_webhook() and str(chat or "") == chat_id()


def lire_action(update: dict):
    """(id_callback, action, pid, message) depuis un bouton pressé, ou None."""
    cq = (update or {}).get("callback_query") or {}
    donnees = cq.get("data") or ""
    parties = donnees.split(":")
    if len(parties) != 3 or parties[0] != "pont" or not parties[2].isdigit():
        return None
    return cq.get("id"), parties[1], int(parties[2]), cq.get("message") or {}


def repondre_callback(id_callback: str, texte: str) -> None:
    _post("answerCallbackQuery", callback_query_id=id_callback, text=texte[:200])


def conclure_message(message: dict, texte: str) -> None:
    """Remplace les boutons du message par le résultat : on ne valide pas deux fois."""
    if not message.get("message_id"):
        return
    ancien = message.get("text") or ""
    _post("editMessageText", chat_id=message.get("chat", {}).get("id"),
          message_id=message["message_id"],
          text=f"{_echapper(ancien)}\n\n{texte}"[:4000], parse_mode="HTML")
