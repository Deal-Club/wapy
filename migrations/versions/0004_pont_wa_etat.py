"""Pont : dernier état connu de la session WhatsApp.

Revision ID: 0004
Revises: 0003
Create Date: 2026-09-14

La supervision compare l'état observé au précédent pour ne prévenir qu'au
changement (WORKING -> FAILED, puis retour). Sans état mémorisé, elle
alerterait à chaque passage, ou jamais. Vide au départ : le premier passage
signale une fois un compte actif déjà en panne (cf. health.superviser_ponts).
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    colonnes = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("pont_apps")}
    if "wa_etat" not in colonnes:
        op.add_column("pont_apps", sa.Column("wa_etat", sa.String(30), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pont_apps") as b:
        b.drop_column("wa_etat")
