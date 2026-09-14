"""Suppression d'un établissement ou d'un compte de pont par l'administrateur."""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import auth, models, pont, suppression
from saas.app import create_app
from saas.db import Base, make_engine


def _factory():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


class _FauxWa:
    supprimes: list = []

    @staticmethod
    def session_name(tid):
        return f"t{tid}"

    @staticmethod
    def logout(tenant):
        _FauxWa.supprimes.append(f"t{tenant.id}")

    @staticmethod
    def supprimer_session_pont(sname):
        _FauxWa.supprimes.append(sname)

    @staticmethod
    def channel_for(tenant):
        raise AssertionError("pas de canal en test")


def _etablissement_garni(s, email: str, nom: str):
    """Un établissement avec des lignes dans plusieurs tables rattachées."""
    user, tenant = auth.signup(s, email, "mdp-solide", nom)
    s.add(models.Subscription(tenant_id=tenant.id, plan="pro", status="active"))
    s.add(models.RestaurantInfo(tenant_id=tenant.id, rubrique="Horaires", contenu="9h-18h"))
    s.add(models.Conversation(tenant_id=tenant.id, chat_id="c@c.us", role="user", content="salut"))
    ws = models.WebChatSession(tenant_id=tenant.id, session_key="k1")
    s.add(ws)
    s.flush()
    s.add(models.WebChatMessage(session_id=ws.id, role="user", content="bonjour"))
    s.commit()
    return tenant


def _compter(s, tenant_id: int) -> dict:
    return {
        "users": s.query(models.User).filter_by(tenant_id=tenant_id).count(),
        "subscriptions": s.query(models.Subscription).filter_by(tenant_id=tenant_id).count(),
        "restaurant_info": s.query(models.RestaurantInfo).filter_by(tenant_id=tenant_id).count(),
        "conversations": s.query(models.Conversation).filter_by(tenant_id=tenant_id).count(),
        "webchat_sessions": s.query(models.WebChatSession).filter_by(tenant_id=tenant_id).count(),
    }


def test_supprimer_un_etablissement_emporte_tout_et_epargne_les_autres():
    sf = _factory()
    s = sf()
    a = _etablissement_garni(s, "a@b.com", "A")
    b = _etablissement_garni(s, "b@b.com", "B")

    suppression.supprimer_tenant(s, a.id, est_admin=lambda e: False)

    assert s.get(models.Tenant, a.id) is None
    assert all(v == 0 for v in _compter(s, a.id).values())
    assert s.query(models.WebChatMessage).count() == 1  # celui de B
    assert s.get(models.Tenant, b.id) is not None
    assert all(v == 1 for v in _compter(s, b.id).values())


def test_refuse_l_etablissement_d_un_administrateur():
    sf = _factory()
    s = sf()
    t = _etablissement_garni(s, "admin@wapy.io", "Wapy")
    try:
        suppression.supprimer_tenant(s, t.id, est_admin=lambda e: e == "admin@wapy.io")
        assert False, "aurait dû refuser"
    except suppression.Refus:
        pass
    assert s.get(models.Tenant, t.id) is not None


def test_supprimer_un_compte_pont_et_son_journal():
    sf = _factory()
    s = sf()
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    autre = pont.inscrire(s, "Autre", "autre@b.com", "mdp-solide")
    pont.journaliser(s, app.id, "idem-1", "emp", "otp", 10, "envoye", "")
    pont.journaliser(s, autre.id, "idem-2", "emp", "otp", 10, "envoye", "")

    suppression.supprimer_pont(s, app.id)

    assert s.get(models.PontApp, app.id) is None
    assert s.query(models.PontEnvoi).filter_by(app_id=app.id).count() == 0
    assert s.query(models.PontEnvoi).filter_by(app_id=autre.id).count() == 1


def test_les_routes_admin_suppriment_et_coupent_whatsapp(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "admin@wapy.io")
    sf = _factory()
    _FauxWa.supprimes = []
    c = TestClient(create_app(session_factory=sf, wa_module=_FauxWa))
    s = sf()
    admin_t = _etablissement_garni(s, "admin@wapy.io", "Wapy")
    cible = _etablissement_garni(s, "test@b.com", "Test")
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    admin = s.query(models.User).filter_by(email="admin@wapy.io").one()
    en_tete = {"Authorization": f"Bearer {auth.token_pour(admin)}"}
    # Identifiants relevés avant : les objets de cette session ne survivent
    # pas à la suppression faite par l'API.
    cible_id, app_id, app_session, admin_t_id = cible.id, app.id, app.session_name, admin_t.id

    r = c.delete(f"/api/admin/tenants/{cible_id}", headers=en_tete)
    assert r.status_code == 200, r.text
    s.expire_all()  # la session de test garde l'objet en cache : on relit la base
    assert s.get(models.Tenant, cible_id) is None
    assert f"t{cible_id}" in _FauxWa.supprimes

    r = c.delete(f"/api/admin/pont/{app_id}", headers=en_tete)
    assert r.status_code == 200, r.text
    s.expire_all()
    assert s.get(models.PontApp, app_id) is None
    assert app_session in _FauxWa.supprimes

    # Son propre établissement : refusé, et toujours là.
    r = c.delete(f"/api/admin/tenants/{admin_t_id}", headers=en_tete)
    assert r.status_code == 400
    s.expire_all()
    assert s.get(models.Tenant, admin_t_id) is not None

    # Un propriétaire ordinaire n'a pas la route.
    proprio = s.query(models.User).filter_by(email="b@b.com").first()
    assert proprio is None
    autre = _etablissement_garni(s, "b@b.com", "B")
    u = s.query(models.User).filter_by(email="b@b.com").one()
    r = c.delete(f"/api/admin/tenants/{autre.id}", headers={"Authorization": f"Bearer {auth.token_pour(u)}"})
    assert r.status_code == 403
