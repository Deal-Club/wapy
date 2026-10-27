"""Paiements : environnement lomi (sandbox ou live) de chaque ligne.

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-26

Une ligne lomi ouverte en sandbox ne doit jamais être conclue par la
configuration live, ni l'inverse. La colonne est nullable, sans défaut : une
ligne existante (NULL) n'est jamais conclue automatiquement. L'ajout vérifie
d'abord l'existant : valable sur une base neuve comme sur la production créée
par l'ancien `create_all`.
"""
import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "payments" not in insp.get_table_names():
        return
    colonnes = {c["name"] for c in insp.get_columns("payments")}
    if "environnement" not in colonnes:
        op.add_column("payments", sa.Column("environnement", sa.String(10), nullable=True))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "payments" not in insp.get_table_names():
        return
    if "environnement" in {c["name"] for c in insp.get_columns("payments")}:
        with op.batch_alter_table("payments") as b:
            b.drop_column("environnement")
