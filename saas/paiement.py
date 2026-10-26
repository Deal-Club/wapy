"""Logique de paiement des abonnements, indépendante du fournisseur.

- demarrer : enregistre la ligne `Payment` AVANT d'appeler lomi, puis y range la
  session de paiement. Une seule tentative (la création n'est pas idempotente).
- traiter_lecture : décide d'après une relecture faite chez lomi, jamais sur la
  seule foi d'une notification. Idempotente ; ligne verrouillée sur PostgreSQL.
- appliquer : applique l'intention (abonnement, montée en gamme, option) à
  l'abonnement et à l'établissement, selon la table des cas obsolètes de la spec.
- alerter : prévient l'opérateur sur Telegram, sans jamais lever.

`appliquer` et `traiter_lecture` ne valident (commit) rien : l'appelant le fait,
pour que l'activation et l'enregistrement de l'événement de webhook tombent dans
la même transaction de base.
"""
import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from saas import billing, lomi, models, telegram

logger = logging.getLogger("wapy.saas")

# Issues définitives : une ligne qui les porte n'est plus jamais rejugée.
TRANCHES = ("completed", "anomalie", "deja_inclus")


def alerter(texte: str) -> None:
    """Message à l'opérateur. Ne lève jamais ; un échec est journalisé."""
    try:
        if telegram.envoyer(texte):
            return
        logger.warning("Alerte facturation non transmise (Telegram indisponible) : %s", texte)
    except Exception as e:
        logger.error("Alerte facturation non transmise (erreur %s) : %s", type(e).__name__, texte)


def _signaler(s, payment, kind: str, issue: str, raison: str) -> None:
    tenant = s.get(models.Tenant, payment.tenant_id)
    nom = telegram._echapper(tenant.name) if tenant else f"établissement n°{payment.tenant_id}"
    ref = payment.wapy_ref or payment.reference or "?"
    alerter(
        f"⚠️ <b>Paiement à vérifier : {issue}</b>\n"
        f"{nom}\n"
        f"Type : {telegram._echapper(kind or '?')} · Montant : {payment.amount} XOF\n"
        f"Réf. : {telegram._echapper(ref)}\n"
        f"{raison}"
    )


def _refuser(s, payment, kind: str, issue: str, raison: str) -> str:
    """Rien n'est appliqué : la ligne prend l'issue, l'opérateur est prévenu."""
    payment.status = issue
    logger.warning("Paiement %s (%s) : %s, %s", payment.id, kind or "?", issue, raison)
    _signaler(s, payment, kind, issue,
              f"{raison}. Rien n'a été appliqué : rembourser ou créditer à la main.")
    return issue


def _texte(v) -> str:
    return v if isinstance(v, str) else ""


def _prix_plan(plan) -> int:
    return billing.PLANS.get(plan, {}).get("price", 0) if isinstance(plan, str) else 0


def appliquer(s, payment, now: "datetime | None" = None, intent: "dict | None" = None) -> str:
    """Applique l'intention du paiement. Issue : completed | anomalie | deja_inclus.

    `intent` ({kind, plan, addons}) prime sur les colonnes de la ligne : le webhook
    GeniusPay n'a l'intention que dans les métadonnées du fournisseur.
    Ne valide rien (pas de commit).
    """
    now = now or datetime.utcnow()
    src = intent if intent is not None else {
        "kind": payment.kind, "plan": payment.plan, "addons": payment.addons}
    kind = _texte(src.get("kind"))
    plan = _texte(src.get("plan"))
    brutes = src.get("addons")
    addons = [a for a in (brutes if isinstance(brutes, list) else [])
              if isinstance(a, str) and a in billing.ADDONS]

    tenant = s.get(models.Tenant, payment.tenant_id)
    sub = s.get(models.Subscription, payment.tenant_id)
    if tenant is None:
        return _refuser(s, payment, kind, "anomalie", "établissement introuvable")

    if kind == "subscription":
        # Toujours cohérent : on active, ou on prolonge un abonnement encore en cours.
        if plan not in billing.PLANS:
            return _refuser(s, payment, kind, "anomalie", f"plan inconnu ({telegram._echapper(plan)})")
        if sub is None:
            sub = models.Subscription(tenant_id=tenant.id)
            s.add(sub)
        depart = now
        if sub.status == "active" and sub.current_period_end and sub.current_period_end > now:
            depart = sub.current_period_end
        sub.plan, sub.addons, sub.status = plan, addons, "active"
        sub.current_period_end = depart + timedelta(days=billing.PERIOD_DAYS)
        tenant.plan, tenant.status = plan, "active"
    elif kind == "upgrade":
        # Passage au plan supérieur : période et options conservées.
        if plan not in billing.PLANS:
            return _refuser(s, payment, kind, "anomalie", f"plan inconnu ({telegram._echapper(plan)})")
        if sub is None or sub.status != "active":
            return _refuser(s, payment, kind, "anomalie", "aucun abonnement actif")
        if _prix_plan(plan) <= _prix_plan(sub.plan):
            return _refuser(s, payment, kind, "anomalie",
                            f"plan actuel ({telegram._echapper(sub.plan or '?')}) déjà égal ou supérieur")
        sub.plan = plan
        tenant.plan = plan
    elif kind == "addon":
        # Ajout d'une option : débloquée immédiatement, même période.
        if len(addons) != 1:
            return _refuser(s, payment, kind, "anomalie", "option inconnue")
        if sub is None or sub.status != "active":
            return _refuser(s, payment, kind, "anomalie", "aucun abonnement actif")
        cle = addons[0]
        fonction = billing.ADDONS[cle].get("feature")
        if cle in (sub.addons or []) or (fonction and fonction in billing.PLANS.get(sub.plan, {}).get("features", [])):
            return _refuser(s, payment, kind, "deja_inclus", f"option {cle} déjà incluse")
        sub.addons = list(sub.addons or []) + [cle]  # nouvelle liste : la colonne JSON voit le changement
    else:
        return _refuser(s, payment, kind, "anomalie", "type de paiement inconnu")

    # Le modèle du cerveau suit les droits (plan + options, dont « modele_avance »).
    tenant.wapy_model = billing.entitlements_for(sub.plan, sub.addons or [])["model"] or tenant.wapy_model
    payment.status = "completed"
    logger.info("Paiement %s (%s) appliqué : tenant %s, plan %s", payment.id, kind, tenant.id, sub.plan)
    return "completed"


def _postgresql(s) -> bool:
    return s.get_bind().dialect.name == "postgresql"


def _verrouiller(s, payment):
    """Relit la ligne sous verrou (PostgreSQL, FOR UPDATE SKIP LOCKED).

    None si un autre traitement la tient déjà. `populate_existing` remplace la
    copie en mémoire par l'état en base : le statut est relu APRÈS le verrou.
    Ailleurs (SQLite en test), pas de verrou : l'unicité en base garantit le reste.
    """
    if not _postgresql(s):
        return payment
    return s.execute(
        select(models.Payment).where(models.Payment.id == payment.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def traiter_lecture(s, payment, lecture: dict, now: "datetime | None" = None) -> str:
    """Décide d'après une relecture chez lomi (`lomi.lire_paiement`). Ne valide rien.

    Issue : deja_traite | verrouille | attente | failed | expired | refunded |
    anomalie | completed | deja_inclus. Échec fermé : seule une lecture
    `completed` dont montant, devise et référence correspondent à la ligne active.
    """
    if payment.status in TRANCHES:
        return "deja_traite"
    ident = payment.id
    payment = _verrouiller(s, payment)
    if payment is None:
        logger.info("Paiement %s en cours de traitement ailleurs : ignoré pour ce passage", ident)
        return "verrouille"
    if payment.status in TRANCHES:  # relu sous verrou : un traitement concurrent a pu conclure
        return "deja_traite"

    lecture = lecture if isinstance(lecture, dict) else {}
    statut = lecture.get("statut")
    if statut in ("failed", "expired"):
        payment.status = statut
        return statut
    if statut == "refunded":
        payment.status = "refunded"
        _signaler(s, payment, payment.kind, "remboursé", "lomi indique un remboursement.")
        return "refunded"
    if statut != "completed":
        if statut != "pending":
            logger.warning("Paiement %s : statut lomi %r, aucune activation", payment.id, statut)
        return "attente"

    montant = lecture.get("montant")
    ecarts = []
    if lecture.get("devise") != "XOF":
        ecarts.append(f"devise lue {telegram._echapper(_texte(lecture.get('devise')) or '?')}")
    if type(montant) is not int or (payment.amount or 0) <= 0 or montant != payment.amount:
        ecarts.append(f"montant lu {telegram._echapper(str(montant))} au lieu de {payment.amount}")
    if not payment.wapy_ref or lecture.get("ref") != payment.wapy_ref:
        ecarts.append("référence différente")
    if ecarts:
        return _refuser(s, payment, payment.kind, "anomalie",
                        "Paiement lu chez lomi non conforme : " + ", ".join(ecarts))

    payment.provider_tx_id = _texte(lecture.get("tx_id")) or payment.provider_tx_id
    return appliquer(s, payment, now)


def demarrer(s, tenant, kind: str, plan: str, addons: list, amount: int, titre: str,
             public_url: str) -> dict:
    """Ouvre un paiement lomi. `amount` est calculé côté serveur par l'appelant.

    La ligne est validée AVANT l'appel : un webhook ou le rattrapage la retrouvent
    même si la réponse de lomi se perd. Échec du client : ligne `failed`, LomiError.
    """
    ref = uuid.uuid4().hex
    p = models.Payment(
        tenant_id=tenant.id, provider="lomi", kind=kind, plan=plan or "",
        addons=list(addons or []), amount=amount, currency="XOF", status="pending",
        description=titre, wapy_ref=ref,
    )
    s.add(p)
    s.commit()
    try:
        res = lomi.create_checkout(amount, titre, ref,
                                   success_url=f"{public_url}/dashboard?paid=1",
                                   cancel_url=f"{public_url}/dashboard")
    except Exception as e:
        p.status = "failed"
        s.commit()
        if isinstance(e, lomi.LomiError):
            logger.error("Paiement lomi %s : création refusée (%s)", p.id, e)
            raise
        logger.error("Paiement lomi %s : erreur inattendue du client (%s)", p.id, type(e).__name__)
        raise lomi.LomiError("création du paiement impossible") from None
    p.provider_session_id = res["session_id"]
    p.checkout_url = res["url"]
    s.commit()
    return {"checkout_url": res["url"], "amount": amount}
