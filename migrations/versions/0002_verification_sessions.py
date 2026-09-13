"""Vérification de l'adresse e-mail et révocation des sessions.

Revision ID: 0002
Revises: 0001
Create Date: 2026-09-13

`email_verifie_le` : date à laquelle la personne a cliqué le lien reçu à
l'inscription. Les comptes antérieurs sont tenus pour vérifiés : ils ont
été ouverts avant la règle, et couper WhatsApp à un client qui paie pour
lui demander de cliquer un lien serait une régression, pas une sécurité.

`session_version` : entier porté par chaque jeton de session. L'incrémenter
invalide tous les jetons émis avant (déconnexion de partout, réinitialisation
du mot de passe, reprise d'un compte par Google).
"""
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TABLES = ("users", "pont_apps")


def _colonnes(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table in TABLES:
        existantes = _colonnes(table)
        # Une base vide vient d'être créée par 0001 d'après les modèles courants,
        # qui portent déjà ces colonnes : on n'ajoute que ce qui manque.
        if "email_verifie_le" not in existantes:
            op.add_column(table, sa.Column("email_verifie_le", sa.DateTime(), nullable=True))
            op.execute(
                sa.text(f"UPDATE {table} SET email_verifie_le = :maintenant WHERE email_verifie_le IS NULL")
                .bindparams(maintenant=datetime.utcnow())
            )
        if "session_version" not in existantes:
            op.add_column(table, sa.Column("session_version", sa.Integer(), nullable=False, server_default="1"))


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as b:
            b.drop_column("session_version")
            b.drop_column("email_verifie_le")
