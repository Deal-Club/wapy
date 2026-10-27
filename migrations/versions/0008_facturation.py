"""Paiements : montant payé par le client et numéro de facture.

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-27

Colonnes nullables, sans défaut : une ligne existante garde NULL (prix seul,
pas de numéro tant qu'une facture n'est pas demandée). L'ajout vérifie
d'abord l'existant, comme 0006 et 0007.
"""
import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "payments" not in insp.get_table_names():
        return
    colonnes = {c["name"] for c in insp.get_columns("payments")}
    if "montant_paye" not in colonnes:
        op.add_column("payments", sa.Column("montant_paye", sa.Integer(), nullable=True))
    if "facture_numero" not in colonnes:
        with op.batch_alter_table("payments") as b:
            b.add_column(sa.Column("facture_numero", sa.String(20), nullable=True))
            b.create_unique_constraint("uq_payments_facture_numero", ["facture_numero"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "payments" not in insp.get_table_names():
        return
    colonnes = {c["name"] for c in insp.get_columns("payments")}
    with op.batch_alter_table("payments") as b:
        if "facture_numero" in colonnes:
            b.drop_column("facture_numero")
        if "montant_paye" in colonnes:
            b.drop_column("montant_paye")
