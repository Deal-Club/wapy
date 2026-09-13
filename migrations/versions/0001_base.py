"""Socle : les tables telles que `create_all` les posait avant Alembic.

Revision ID: 0001
Revises:
Create Date: 2026-09-13

La production a été créée par `Base.metadata.create_all` : ses tables existent
déjà, sans ligne dans `alembic_version`. Cette révision crée donc seulement ce
qui manque (`checkfirst`), et se contente d'enregistrer l'état sur une base
déjà en place. Sur une base vide, elle crée tout d'après les modèles courants ;
les révisions suivantes vérifient l'existence de ce qu'elles ajoutent, pour
rester valables dans les deux cas.
"""
from alembic import op

from saas.db import Base
import saas.models  # noqa: F401

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(op.get_bind(), checkfirst=True)


def downgrade() -> None:
    # On ne détruit pas des données de production par une commande générique.
    pass
