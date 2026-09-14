"""Pont : suivi de remise des messages et webhook du développeur.

Revision ID: 0003
Revises: 0002
Create Date: 2026-09-14

`pont_envois.message_id` : identifiant WhatsApp du message, pour rapprocher
les accusés (`message.ack`) poussés par WAHA. `remise` : dernier état connu
(acceptee, en_attente, serveur, appareil, lu, echec). `pont_apps.webhook_url`
et `webhook_secret` : où et comment prévenir le développeur d'un changement.
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _colonnes(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    envois = _colonnes("pont_envois")
    if "message_id" not in envois:
        op.add_column("pont_envois", sa.Column("message_id", sa.String(120), nullable=True))
        op.create_index("ix_pont_envois_message_id", "pont_envois", ["message_id"])
    if "remise" not in envois:
        op.add_column("pont_envois", sa.Column("remise", sa.String(20), nullable=False, server_default="acceptee"))
    if "remise_le" not in envois:
        op.add_column("pont_envois", sa.Column("remise_le", sa.DateTime(), nullable=True))
    apps = _colonnes("pont_apps")
    if "webhook_url" not in apps:
        op.add_column("pont_apps", sa.Column("webhook_url", sa.String(500), nullable=True))
    if "webhook_secret" not in apps:
        op.add_column("pont_apps", sa.Column("webhook_secret", sa.String(128), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("pont_apps") as b:
        b.drop_column("webhook_secret")
        b.drop_column("webhook_url")
    with op.batch_alter_table("pont_envois") as b:
        b.drop_index("ix_pont_envois_message_id")
        b.drop_column("remise_le")
        b.drop_column("remise")
        b.drop_column("message_id")
