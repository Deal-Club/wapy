"""Historique des paiements et factures de l'abonnement Wapy (lecture seule, sauf numérotation)."""
import logging
import os
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from saas import billing, models

logger = logging.getLogger("wapy.facturation")

# Statut interne -> (clé, libellé client). Les lignes techniques (anomalie, deja_inclus)
# ne sont pas des échecs du client : « en vérification » / « inclus ».
_STATUTS = {
    "completed": ("paye", "Payé"),
    "pending": ("attente", "En attente de confirmation"),
    "failed": ("echec", "Échoué"),
    "cancelled": ("echec", "Annulé"),
    "expired": ("echec", "Expiré"),
    "refunded": ("rembourse", "Remboursé"),
    "anomalie": ("verification", "En vérification"),
    "deja_inclus": ("verification", "En vérification"),
}


def statut_client(status: str) -> dict:
    cle, libelle = _STATUTS.get(status or "", ("verification", "En vérification"))
    return {"cle": cle, "libelle": libelle}


def numeroter(s) -> None:
    """Attribue un numéro « F-AAAA-NNNNNN » aux paiements conclus qui n'en ont pas.

    Dans l'ordre des identifiants, donc sans trou ni inversion ; la contrainte
    d'unicité arbitre deux appels simultanés (le perdant annule et relit).
    """
    a_numeroter = s.execute(
        select(models.Payment).where(models.Payment.status == "completed",
                                     models.Payment.facture_numero.is_(None))
        .order_by(models.Payment.id)).scalars().all()
    if not a_numeroter:
        return
    dernier = s.execute(select(func.max(models.Payment.facture_numero))).scalar() or ""
    n = int(dernier.rsplit("-", 1)[1]) if dernier else 0
    for p in a_numeroter:
        n += 1
        d = p.created_at or datetime.utcnow()
        p.facture_numero = f"F-{d.year}-{n:06d}"
    try:
        s.commit()
    except IntegrityError:
        s.rollback()
        logger.info("Numérotation des factures : concurrence, relue au prochain appel")


def _lignes(p) -> dict:
    prix = int(p.amount or 0)
    paye = int(p.montant_paye) if p.montant_paye else prix
    return {"prix": prix, "frais": max(paye - prix, 0), "total": max(paye, prix)}


def historique(s, tenant_id: int) -> list:
    numeroter(s)
    rows = s.execute(
        select(models.Payment).where(models.Payment.tenant_id == tenant_id)
        .order_by(models.Payment.created_at.desc(), models.Payment.id.desc())).scalars().all()
    out = []
    for p in rows:
        m = _lignes(p)
        out.append({
            "id": p.id,
            "date": p.created_at.isoformat() if p.created_at else "",
            "description": p.description or "Abonnement Wapy",
            "devise": p.currency or "XOF",
            **m,
            "statut": statut_client(p.status),
            "facture": p.facture_numero or "",
        })
    return out


def vendeur() -> dict:
    """Identité de l'émetteur, à renseigner en production (variables INVOICE_*)."""
    return {
        "nom": os.getenv("INVOICE_SELLER_NAME", "Wapy"),
        "adresse": os.getenv("INVOICE_SELLER_ADDRESS", ""),
        "identifiant": os.getenv("INVOICE_SELLER_TAXID", ""),
        "email": os.getenv("INVOICE_SELLER_EMAIL", "contact@wapy.pro"),
        "mention": os.getenv("INVOICE_MENTION", ""),
    }


def facture(s, tenant, payment_id: int):
    """Données de facture d'un paiement conclu du tenant, sinon None."""
    numeroter(s)
    p = s.get(models.Payment, payment_id)
    if not p or p.tenant_id != tenant.id or p.status != "completed" or not p.facture_numero:
        return None
    m = _lignes(p)
    lignes = [{"libelle": p.description or "Abonnement Wapy", "montant": m["prix"]}]
    if m["frais"]:
        lignes.append({"libelle": "Frais de paiement (Mobile Money / carte)", "montant": m["frais"]})
    return {
        "numero": p.facture_numero,
        "date": p.created_at.isoformat() if p.created_at else "",
        "devise": p.currency or "XOF",
        "client": {"nom": tenant.name},
        "vendeur": vendeur(),
        "lignes": lignes,
        "total": m["total"],
        "reference": p.wapy_ref or p.reference or "",
        "plan": billing.PLANS.get(p.plan or "", {}).get("label", ""),
    }
