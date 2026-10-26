"""Migrations Alembic : partir d'une base vide comme d'une base créée par
l'ancien `create_all`, sans les colonnes ajoutées depuis."""
import sqlalchemy as sa

from saas import db


def _url(tmp_path, nom="wapy.db") -> str:
    return "sqlite:///" + str(tmp_path / nom).replace("\\", "/")


def _colonnes(url, table) -> set[str]:
    eng = sa.create_engine(url)
    try:
        return {c["name"] for c in sa.inspect(eng).get_columns(table)}
    finally:
        eng.dispose()


def test_base_vide_arrive_au_schema_courant(tmp_path):
    url = _url(tmp_path)
    db.migrer(url)
    eng = sa.create_engine(url)
    tables = set(sa.inspect(eng).get_table_names())
    eng.dispose()
    assert {"tenants", "users", "pont_apps", "alembic_version"} <= tables
    assert {"email_verifie_le", "session_version"} <= _colonnes(url, "users")
    assert {"email_verifie_le", "session_version"} <= _colonnes(url, "pont_apps")


def test_base_ancienne_recoit_les_colonnes_et_les_comptes_sont_tenus_verifies(tmp_path):
    """La production : tables d'avant Alembic, pas de `alembic_version`."""
    url = _url(tmp_path)
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE tenants (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, slug VARCHAR(255))"))
        c.execute(sa.text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, email VARCHAR(255) NOT NULL, "
            "password_hash VARCHAR(255) NOT NULL, role VARCHAR(50), must_change_password BOOLEAN, created_at DATETIME)"
        ))
        c.execute(sa.text(
            "CREATE TABLE pont_apps (id INTEGER PRIMARY KEY, nom VARCHAR(120) NOT NULL, email VARCHAR(255) NOT NULL, "
            "password_hash VARCHAR(255) NOT NULL, statut VARCHAR(20), session_name VARCHAR(80))"
        ))
        c.execute(sa.text("INSERT INTO tenants (id, name, slug) VALUES (1, 'T', 't')"))
        c.execute(sa.text("INSERT INTO users (id, tenant_id, email, password_hash, role) VALUES (1, 1, 'a@b.com', 'h', 'owner')"))
        c.execute(sa.text("INSERT INTO pont_apps (id, nom, email, password_hash, statut, session_name) VALUES (1, 'A', 'd@b.com', 'h', 'actif', 'pont1')"))
    eng.dispose()

    db.migrer(url)

    assert {"email_verifie_le", "session_version"} <= _colonnes(url, "users")
    eng = sa.create_engine(url)
    with eng.connect() as c:
        u = c.execute(sa.text("SELECT email_verifie_le, session_version FROM users WHERE id = 1")).one()
        p = c.execute(sa.text("SELECT email_verifie_le, session_version FROM pont_apps WHERE id = 1")).one()
        version = c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
    eng.dispose()
    assert u[0] is not None and u[1] == 1
    assert p[0] is not None and p[1] == 1
    # La tête change à chaque révision : on vérifie qu'elle est atteinte, pas son numéro.
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    tete = ScriptDirectory.from_config(Config(str(__import__("pathlib").Path(db.RACINE) / "alembic.ini"))).get_current_head()
    assert version == tete


def test_migrer_deux_fois_est_sans_effet(tmp_path):
    url = _url(tmp_path)
    db.migrer(url)
    db.migrer(url)
    assert {"email_verifie_le", "session_version"} <= _colonnes(url, "users")


def test_base_ancienne_recoit_les_colonnes_de_paiement(tmp_path):
    url = _url(tmp_path)
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE tenants (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, slug VARCHAR(255))"))
        c.execute(sa.text(
            "CREATE TABLE payments (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, chat_id VARCHAR(120), "
            "reference VARCHAR(120), amount INTEGER, currency VARCHAR(10), status VARCHAR(30), "
            "description TEXT, checkout_url TEXT, created_at DATETIME)"
        ))
        c.execute(sa.text("INSERT INTO tenants (id, name, slug) VALUES (1, 'T', 't')"))
        c.execute(sa.text("INSERT INTO payments (id, tenant_id, reference, amount, status) VALUES (1, 1, 'r1', 5000, 'completed')"))
        c.execute(sa.text("INSERT INTO payments (id, tenant_id, reference, amount, status) VALUES (2, 1, 'r2', 5000, 'pending')"))
    eng.dispose()

    db.migrer(url)

    assert {"provider", "wapy_ref", "provider_tx_id", "provider_session_id", "kind", "plan", "addons", "updated_at"} <= _colonnes(url, "payments")
    assert "webhook_events" in sa.inspect(sa.create_engine(url)).get_table_names()
    eng = sa.create_engine(url)
    with eng.begin() as c:
        assert {r[0] for r in c.execute(sa.text("SELECT provider FROM payments"))} == {"geniuspay"}
        # NULL multiples autorisés, doublon refusé
        c.execute(sa.text("INSERT INTO payments (id, tenant_id, wapy_ref, provider) VALUES (3, 1, 'a', 'lomi')"))
    import pytest
    with pytest.raises(sa.exc.IntegrityError):
        with eng.begin() as c:
            c.execute(sa.text("INSERT INTO payments (id, tenant_id, wapy_ref, provider) VALUES (4, 1, 'a', 'lomi')"))
    eng.dispose()


def test_environnement_de_paiement_base_neuve_et_ancienne(tmp_path):
    """0007 : la colonne existe déjà sur une base neuve (create_all de 0001), elle est
    ajoutée sur l'ancienne, nulle pour les lignes existantes ; deux passages sans effet."""
    neuve = _url(tmp_path, "neuve.db")
    db.migrer(neuve)
    db.migrer(neuve)
    assert "environnement" in _colonnes(neuve, "payments")

    url = _url(tmp_path)
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE tenants (id INTEGER PRIMARY KEY, name VARCHAR(255) NOT NULL, slug VARCHAR(255))"))
        c.execute(sa.text(
            "CREATE TABLE payments (id INTEGER PRIMARY KEY, tenant_id INTEGER NOT NULL, chat_id VARCHAR(120), "
            "reference VARCHAR(120), amount INTEGER, currency VARCHAR(10), status VARCHAR(30), "
            "description TEXT, checkout_url TEXT, created_at DATETIME)"
        ))
        c.execute(sa.text("INSERT INTO tenants (id, name, slug) VALUES (1, 'T', 't')"))
        c.execute(sa.text("INSERT INTO payments (id, tenant_id, reference, amount, status) VALUES (1, 1, 'r1', 5000, 'pending')"))
    eng.dispose()
    db.migrer(url)
    db.migrer(url)
    assert "environnement" in _colonnes(url, "payments")
    eng = sa.create_engine(url)
    with eng.connect() as c:
        assert c.execute(sa.text("SELECT environnement FROM payments WHERE id = 1")).scalar() is None
        assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0007"
    eng.dispose()
