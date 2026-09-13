"""Base de données de la plateforme Wapy (PostgreSQL en prod, SQLite en test)."""
import os

from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import StaticPool

DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///wapy_platform.db")

Base = declarative_base()


def make_engine(url: str | None = None):
    url = url or DATABASE_URL
    if url.startswith("sqlite"):
        connect_args = {"check_same_thread": False}
        # Base en mémoire : StaticPool pour partager la même connexion (tests).
        if url in ("sqlite://", "sqlite:///:memory:"):
            return create_engine(
                url, connect_args=connect_args, poolclass=StaticPool, future=True
            )
        return create_engine(url, connect_args=connect_args, future=True)
    return create_engine(url, pool_pre_ping=True, future=True)


engine = make_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


RACINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def migrer(url: str | None = None) -> None:
    """Amène la base au dernier schéma (`alembic upgrade head`).

    `create_all` ne modifie jamais une table existante : le premier ajout de
    colonne aurait fait tomber l'API au démarrage en production. Les révisions
    vivent dans `migrations/versions/` et savent partir d'une base créée par
    l'ancien `create_all` comme d'une base vide.
    """
    from alembic import command
    from alembic.config import Config

    cfg = Config(os.path.join(RACINE, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(RACINE, "migrations"))
    cfg.set_main_option("sqlalchemy.url", (url or DATABASE_URL).replace("%", "%%"))
    command.upgrade(cfg, "head")


def init_db(eng=None):
    """Schéma à jour au démarrage de l'API. Un moteur explicite (tests) est
    créé tel quel, sans passer par les migrations."""
    import saas.models  # noqa: F401  (enregistre les modèles sur Base)
    if eng is not None:
        Base.metadata.create_all(eng)
        return
    migrer()
