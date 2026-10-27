"""Supervision des sessions WhatsApp (par tenant).

Un poller interroge WAHA périodiquement, met à jour le statut de chaque session,
et journalise un incident quand une session passe d'un état sain (WORKING) à un
état dégradé (déconnexion, QR réapparu, échec/ban). Le propriétaire voit une
bannière sur son dashboard ; l'admin voit l'historique.
"""
import asyncio
import os
import time
import logging
from datetime import datetime, timedelta

from sqlalchemy import func

from saas import models

logger = logging.getLogger("wapy.health")

WORKING = "WORKING"
# États qui exigent une action du propriétaire (reconnexion / re-scan).
DOWN_STATES = {"FAILED", "STOPPED"}
SCAN_STATES = {"SCAN_QR_CODE", "STARTING", "UNPAIRED"}


# Reconnexion automatique de WAHA : la connexion à WhatsApp tombe quelques
# fois par jour (« Connection Terminated ») et revient seule en quelques
# secondes, en passant par STARTING. Ce n'est pas une panne. Les compter comme
# incidents avait produit 383 lignes en cinq semaines pour deux sessions qui
# fonctionnaient, et affiché des établissements « à surveiller » à tort.
ETATS_TRANSITOIRES = {"STARTING"}


def est_incident(ancien: str, nouveau: str) -> bool:
    """Une session saine qui passe dans un état qui demande une action."""
    return ancien == WORKING and nouveau != WORKING and nouveau not in ETATS_TRANSITOIRES


def classify(status: str) -> str:
    if status == WORKING:
        return "ok"
    if status in DOWN_STATES:
        return "down"
    if status in SCAN_STATES:
        return "scan"
    return "unknown"


def check_once(session_factory, wa_module) -> int:
    """Un cycle de supervision. Renvoie le nombre d'incidents journalisés."""
    try:
        statuses = {s.get("name"): s.get("status", "UNKNOWN") for s in wa_module.list_sessions()}
    except Exception as e:
        logger.error("Supervision : impossible de lister les sessions WAHA : %s", e)
        return 0

    incidents = 0
    s = session_factory()
    try:
        for row in s.query(models.WaSession).all():
            new = statuses.get(row.session_name)
            if new is None:
                continue
            old = row.status
            # Transition d'un état sain vers un état dégradé -> incident.
            if est_incident(old, new):
                s.add(models.SessionIncident(
                    tenant_id=row.tenant_id, status=new, note=f"{old} -> {new}"
                ))
                incidents += 1
                logger.warning("Session %s dégradée : %s -> %s", row.session_name, old, new)
            row.status = new
            if new == WORKING:
                row.last_seen = datetime.utcnow()
        s.commit()
    finally:
        s.close()
    return incidents


def _send_resub_reminder(s, wa_module, tenant):
    """Relance de réabonnement : WhatsApp au responsable + e-mail au propriétaire."""
    import os
    from saas import models, notify, phone

    public = os.environ.get("PUBLIC_URL", "")
    wa_msg = (
        "⏰ Votre accès Wapy est suspendu (période terminée).\n"
        f"Réabonnez-vous pour réactiver votre assistant : {public}/dashboard"
    )
    try:
        channel = wa_module.channel_for(tenant)
        for n in [x.strip() for x in (tenant.staff_numbers or "").split(",") if x.strip()]:
            jid = phone.to_jid(n)
            if jid:
                try:
                    channel.send_text(jid, wa_msg)
                except Exception:
                    pass
    except Exception:
        pass
    owner = s.query(models.User).filter_by(tenant_id=tenant.id, role="owner").first()
    if owner:
        html = notify.render_email(
            title="Votre abonnement a expiré",
            intro=f"Bonjour, l'accès Wapy pour « {tenant.name} » est actuellement suspendu.",
            lines=[
                "Votre assistant ne répond plus à vos clients tant que l'abonnement n'est pas renouvelé.",
                "Réactivez-le en quelques secondes depuis votre tableau de bord.",
            ],
            cta_label="Réactiver mon assistant",
            cta_url=f"{public}/dashboard",
        )
        notify.send_email(
            owner.email, "Votre abonnement Wapy a expiré",
            f"Bonjour,\n\nVotre accès Wapy pour « {tenant.name} » est suspendu.\n"
            f"Réabonnez-vous ici : {public}/dashboard\n\nL'équipe Wapy.",
            html=html,
        )


def enforce_subscriptions(session_factory, wa_module) -> int:
    """Expire les essais/abonnements arrivés à terme : coupe le bot + relance (une fois)."""
    from saas import models

    now = datetime.utcnow()
    expired = 0
    s = session_factory()
    try:
        subs = (
            s.query(models.Subscription)
            .filter(models.Subscription.status.in_(["trial", "active"]))
            .all()
        )
        for sub in subs:
            if sub.current_period_end and sub.current_period_end < now:
                tenant = s.get(models.Tenant, sub.tenant_id)
                sub.status = "expired"
                if tenant:
                    tenant.status = "suspended"
                s.commit()
                expired += 1
                logger.warning("Abonnement expiré : tenant %s -> suspendu", sub.tenant_id)
                if tenant:
                    _send_resub_reminder(s, wa_module, tenant)
    finally:
        s.close()
    return expired


def send_booking_reminders(session_factory, wa_module) -> int:
    """Rappels WhatsApp aux clients : ~24 h avant (J-1) et ~1-2 h avant (H-2)."""
    from saas import models, booking, config_repo

    now = datetime.utcnow()
    sent = 0
    s = session_factory()
    try:
        def due(field, lo, hi):
            return (
                s.query(models.Booking)
                .filter(models.Booking.status == "booked", field == False,  # noqa: E712
                        models.Booking.start >= now + timedelta(hours=lo),
                        models.Booking.start <= now + timedelta(hours=hi))
                .all()
            )
        rounds = [(models.Booking.reminded_j1, 23, 24, "j1", "demain"),
                  (models.Booking.reminded_h2, 1, 2, "h2", "dans moins de 2 h")]
        for field, lo, hi, flag, when in rounds:
            for b in due(field, lo, hi):
                tenant = s.get(models.Tenant, b.tenant_id)
                if not tenant:
                    continue
                bcfg = booking.cfg_of(config_repo.get_config(s, b.tenant_id))
                local = booking.to_local(bcfg, b.start)
                msg = f"🗓️ Petit rappel : votre {b.service or 'rendez-vous'} c'est {when} ({booking.human(local)}). À très vite !"
                try:
                    wa_module.channel_for(tenant).send_text(b.chat_id, msg)
                    sent += 1
                except Exception:
                    pass
                setattr(b, "reminded_j1" if flag == "j1" else "reminded_h2", True)
                s.commit()
    finally:
        s.close()
    return sent


# --- Entretien : les tables qui ne font que grossir ---------------------------
#
# Sans purge, `session_incidents` gagnait quelques centaines de lignes par
# mois (une session qui flotte entre WORKING et STARTING en produit une à
# chaque bascule), le journal du pont n'était jamais purgé malgré sa rétention
# déclarée, et la table d'idempotence des messages n'avait aucune borne.

RETENTION_INCIDENTS_JOURS = 30
# Idempotence des messages entrants : les rejeux de webhook arrivent dans la
# minute, pas dans le mois. On garde les derniers, par identifiant croissant.
MESSAGES_TRAITES_MAX = 20_000
ENTRETIEN_TOUTES_LES = 3600.0

_dernier_entretien = 0.0


def entretien(session_factory) -> dict:
    """Purge ce qui a dépassé sa rétention. Renvoie le décompte par table."""
    from saas import pont

    bilan = {}
    s = session_factory()
    try:
        limite = datetime.utcnow() - timedelta(days=RETENTION_INCIDENTS_JOURS)
        bilan["session_incidents"] = (
            s.query(models.SessionIncident)
            .filter(models.SessionIncident.created_at < limite)
            .delete(synchronize_session=False)
        )
        s.commit()
        bilan["pont_envois"] = pont.purger(s)
        plafond = s.query(func.max(models.ProcessedMessage.id)).scalar() or 0
        bilan["processed_messages"] = (
            s.query(models.ProcessedMessage)
            .filter(models.ProcessedMessage.id <= plafond - MESSAGES_TRAITES_MAX)
            .delete(synchronize_session=False)
        )
        s.commit()
    finally:
        s.close()
    if any(bilan.values()):
        logger.info("Entretien de la base : %s", bilan)
    return bilan


def entretien_si_du(session_factory, maintenant=time.monotonic):
    """Lance l'entretien au plus une fois par heure. None si ce n'était pas l'heure."""
    global _dernier_entretien
    t = maintenant()
    if t - _dernier_entretien < ENTRETIEN_TOUTES_LES:
        return None
    _dernier_entretien = t
    return entretien(session_factory)


# --- Sessions de pont -----------------------------------------------------------
#
# Un compte de pont actif dont le numéro tombe ne peut plus rien émettre, et
# rien ne le disait : ni à l'opérateur, ni au développeur, qui ne découvrait la
# panne qu'aux 502 de ses envois.

ETATS_PONT_EN_PANNE = {"FAILED", "STOPPED", "SCAN_QR_CODE"}


def _prevenir_developpeur(app, etat: str) -> None:
    from saas import notify

    lignes = [
        f"Le numéro WhatsApp relié à « {app.nom} » ne répond plus (état : {etat}).",
        "Tant qu'il n'est pas reconnecté, vos envois reçoivent une réponse 503 numero-deconnecte et rien n'est compté.",
        "Ouvrez la console développeurs, puis reconnectez le numéro en scannant le QR code.",
    ]
    url = f"{os.environ.get('PUBLIC_URL', 'https://wapy.pro').rstrip('/')}/developpeurs/console"
    notify.send_email(
        app.email,
        "Wapy — votre numéro WhatsApp (pont) est déconnecté",
        "\n".join(lignes) + f"\n\n{url}\n",
        notify.render_email("Votre numéro est déconnecté", "Le pont ne peut plus émettre.", lignes,
                            "Ouvrir la console", url),
    )


def superviser_ponts(session_factory, wa_module) -> int:
    """Compare l'état de chaque session de pont au précédent. Renvoie le
    nombre de pannes signalées.

    - Compte actif qui passe en panne (ou déjà en panne au premier passage) :
      Telegram à l'opérateur, e-mail au développeur. Une fois, pas à chaque tour.
    - Retour à WORKING après une panne : Telegram à l'opérateur.
    - État inconnu (WAHA injoignable) ou STARTING : on ne conclut rien.
    """
    from saas import telegram

    signalees = 0
    s = session_factory()
    try:
        for a in s.query(models.PontApp).filter(models.PontApp.session_name != "").all():
            etat = wa_module.etat_pont(a.session_name)
            if etat in ("UNKNOWN", "", "STARTING", None):
                continue
            avant = a.wa_etat
            if etat == avant:
                continue
            a.wa_etat = etat
            s.commit()
            if a.statut != "actif":
                continue
            if etat in ETATS_PONT_EN_PANNE and avant not in ETATS_PONT_EN_PANNE:
                signalees += 1
                logger.warning("Pont %s « %s » : numéro en panne (%s -> %s)", a.session_name, a.nom, avant, etat)
                telegram.envoyer(
                    f"📵 <b>Pont : numéro déconnecté</b>\n{a.nom} ({a.email})\n"
                    f"Session {a.session_name} : {avant or 'inconnu'} → {etat}\n"
                    "Ses envois répondent 503 jusqu'à reconnexion. Le développeur est prévenu par e-mail."
                )
                try:
                    _prevenir_developpeur(a, etat)
                except Exception:
                    logger.exception("Pont %s : e-mail de panne non envoyé", a.session_name)
            elif etat == WORKING and avant in ETATS_PONT_EN_PANNE:
                telegram.envoyer(f"✅ <b>Pont rétabli</b>\n{a.nom} : session {a.session_name} de nouveau WORKING.")
    finally:
        s.close()
    return signalees


async def run_health_loop(session_factory, wa_module, interval: int = 120):
    """Boucle de supervision + facturation + rappels RDV (au démarrage de l'API)."""
    logger.info("Supervision + facturation + rappels démarrés (toutes les %ss).", interval)
    while True:
        try:
            await asyncio.to_thread(check_once, session_factory, wa_module)
            # Paiements lomi restés en attente (webhook perdu), AVANT l'expiration des
            # abonnements : un renouvellement payé ne suspend pas le client. Son propre
            # try : une erreur ne saute ni l'expiration, ni les rappels, ni les relances.
            try:
                from saas import paiement
                await asyncio.to_thread(paiement.rattraper, session_factory)
            except Exception as e:
                logger.error("Rattrapage lomi en erreur (%s)", type(e).__name__)
            await asyncio.to_thread(enforce_subscriptions, session_factory, wa_module)
            await asyncio.to_thread(send_booking_reminders, session_factory, wa_module)
            await asyncio.to_thread(entretien_si_du, session_factory)
            from saas import relance
            await asyncio.to_thread(relance.cycle, session_factory)
            if hasattr(wa_module, "etat_pont"):
                await asyncio.to_thread(superviser_ponts, session_factory, wa_module)
        except Exception as e:
            logger.error("Boucle santé/facturation en erreur : %s", e)
        await asyncio.sleep(interval)
