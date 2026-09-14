"""Suppression définitive d'un établissement ou d'un compte de pont (admin).

Rien n'est marqué « supprimé » : les lignes partent. C'est fait pour ôter des
comptes de test et des inscriptions mortes, pas pour désactiver un client
(pour cela, le statut `suspended` / `suspendu` existe déjà).

Les tables sont parcourues d'après le schéma, pas d'après une liste écrite à
la main : toute table qui porte une colonne `tenant_id` (ou `app_id` pour le
pont) est vidée pour ce compte. Une table ajoutée demain est couverte sans
qu'on y pense. Les tables rattachées indirectement (messages du widget, par
la session) sont les seules nommées ici.
"""
import logging

from sqlalchemy import delete, select

from saas import models
from saas.db import Base

logger = logging.getLogger("wapy.saas")


class Refus(ValueError):
    """Suppression refusée pour une raison de fond (pas un problème technique)."""


def _tables_avec(colonne: str):
    """Tables du schéma portant la colonne, enfants d'abord (ordre inverse des FK)."""
    return [t for t in reversed(Base.metadata.sorted_tables) if colonne in t.c]


def supprimer_tenant(session, tenant_id: int, est_admin) -> dict:
    """Efface l'établissement et tout ce qui s'y rattache. Renvoie le décompte.

    `est_admin(email)` : refuse si un utilisateur de l'établissement est
    administrateur de la plateforme. On ne se supprime pas soi-même par un
    clic, et on ne supprime pas un collègue par erreur.
    """
    tenant = session.get(models.Tenant, tenant_id)
    if not tenant:
        raise Refus("Établissement introuvable.")
    for u in session.query(models.User).filter_by(tenant_id=tenant_id):
        if est_admin(u.email):
            raise Refus("Cet établissement porte un compte administrateur : suppression refusée.")

    compte = {}
    # Messages du widget : rattachés à la session, pas au tenant.
    sessions_widget = select(models.WebChatSession.id).where(models.WebChatSession.tenant_id == tenant_id)
    r = session.execute(delete(models.WebChatMessage).where(models.WebChatMessage.session_id.in_(sessions_widget)))
    compte["webchat_messages"] = r.rowcount
    for table in _tables_avec("tenant_id"):
        r = session.execute(delete(table).where(table.c.tenant_id == tenant_id))
        if r.rowcount:
            compte[table.name] = r.rowcount
    session.delete(tenant)
    session.commit()
    logger.warning("Établissement supprimé par un administrateur : #%s « %s » (%s)", tenant_id, tenant.name, compte)
    return compte


def supprimer_pont(session, app_id: int) -> dict:
    app = session.get(models.PontApp, app_id)
    if not app:
        raise Refus("Compte de pont introuvable.")
    compte = {}
    for table in _tables_avec("app_id"):
        r = session.execute(delete(table).where(table.c.app_id == app_id))
        if r.rowcount:
            compte[table.name] = r.rowcount
    session.delete(app)
    session.commit()
    logger.warning("Compte de pont supprimé par un administrateur : #%s « %s » (%s)", app_id, app.nom, compte)
    return compte
