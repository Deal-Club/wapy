"""Relances : journal des e-mails envoyés aux comptes qui n'avancent plus.

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-23
"""
import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "relances" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "relances",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False, index=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("created_at", sa.DateTime),
    )


def downgrade() -> None:
    op.drop_table("relances")
