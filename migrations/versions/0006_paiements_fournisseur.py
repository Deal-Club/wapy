"""Paiements : fournisseur, intention d'achat et événements de webhook.

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-26

Prépare la facturation lomi. : chaque paiement porte son fournisseur (les
existants sont GeniusPay), l'intention (type, plan, add-ons), notre référence
et les identifiants du fournisseur, uniques mais nullables. `webhook_events`
mémorise les événements déjà traités pour que le rejeu soit inoffensif.
Chaque ajout vérifie d'abord l'existant : valable sur une base neuve comme
sur la production créée par l'ancien `create_all`.
"""
import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

_UNIQUES = ("wapy_ref", "provider_tx_id", "provider_session_id")


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = insp.get_table_names()
    if "payments" in tables:
        colonnes = {c["name"] for c in insp.get_columns("payments")}
        ajouts = [
            sa.Column("provider", sa.String(20), nullable=False, server_default="geniuspay"),
            sa.Column("kind", sa.String(20), nullable=True, server_default=""),
            sa.Column("plan", sa.String(40), nullable=True, server_default=""),
            sa.Column("addons", sa.JSON, nullable=True),
            sa.Column("wapy_ref", sa.String(120), nullable=True),
            sa.Column("provider_tx_id", sa.String(120), nullable=True),
            sa.Column("provider_session_id", sa.String(120), nullable=True),
            sa.Column("updated_at", sa.DateTime, nullable=True),
        ]
        for col in ajouts:
            if col.name not in colonnes:
                op.add_column("payments", col)
        op.execute(sa.text("UPDATE payments SET provider = 'geniuspay' WHERE provider IS NULL OR provider = ''"))
        op.execute(sa.text("UPDATE payments SET updated_at = created_at WHERE updated_at IS NULL"))
        insp = sa.inspect(op.get_bind())
        uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("payments")}
        uniques |= {tuple(i["column_names"]) for i in insp.get_indexes("payments") if i.get("unique")}
        for nom in _UNIQUES:
            if (nom,) not in uniques:
                op.create_index(f"ux_payments_{nom}", "payments", [nom], unique=True)
    if "webhook_events" not in tables:
        op.create_table(
            "webhook_events",
            sa.Column("id", sa.String(120), primary_key=True),
            sa.Column("provider", sa.String(20)),
            sa.Column("created_at", sa.DateTime),
        )


def downgrade() -> None:
    op.drop_table("webhook_events")
    insp = sa.inspect(op.get_bind())
    for i in insp.get_indexes("payments"):
        if i["name"].startswith("ux_payments_"):
            op.drop_index(i["name"], table_name="payments")
    with op.batch_alter_table("payments") as b:
        for col in ("provider", "kind", "plan", "addons", "wapy_ref", "provider_tx_id", "provider_session_id", "updated_at"):
            b.drop_column(col)
