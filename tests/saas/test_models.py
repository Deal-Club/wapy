from sqlalchemy.orm import sessionmaker

from saas.db import Base, make_engine
from saas import models


def _session():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)()


def test_create_tenant_and_user():
    s = _session()
    t = models.Tenant(name="Chez Test", slug="chez-test")
    s.add(t)
    s.flush()
    s.add(models.User(tenant_id=t.id, email="a@b.com", password_hash="x"))
    s.commit()
    got = s.query(models.User).filter_by(email="a@b.com").one()
    assert got.tenant_id == t.id
    assert got.role == "owner"


def test_tenant_scoped_config_isolation():
    s = _session()
    t1 = models.Tenant(name="T1")
    t2 = models.Tenant(name="T2")
    s.add_all([t1, t2])
    s.flush()
    s.add(models.MenuItem(tenant_id=t1.id, plat="Riz au gras", prix="2500"))
    s.add(models.MenuItem(tenant_id=t2.id, plat="Poulet", prix="3000"))
    s.commit()
    t1_items = s.query(models.MenuItem).filter_by(tenant_id=t1.id).all()
    assert len(t1_items) == 1
    assert t1_items[0].plat == "Riz au gras"


def _tenant(s):
    t = models.Tenant(name="Pay")
    s.add(t)
    s.flush()
    return t


def test_payment_porte_le_fournisseur_et_l_intention():
    s = _session()
    t = _tenant(s)
    s.add(models.Payment(
        tenant_id=t.id, provider="lomi", kind="upgrade", plan="pro",
        addons=["tiktok"], wapy_ref="w1", provider_tx_id="tx1", status="anomalie",
    ))
    s.commit()
    p = s.query(models.Payment).one()
    assert (p.provider, p.kind, p.plan, p.addons) == ("lomi", "upgrade", "pro", ["tiktok"])
    assert p.status == "anomalie"
    assert p.updated_at is not None
    s.add(models.Payment(tenant_id=t.id))
    s.commit()
    assert s.query(models.Payment).filter_by(wapy_ref=None).one().provider == "geniuspay"


def _doublon(champ):
    import pytest
    from sqlalchemy.exc import IntegrityError
    s = _session()
    t = _tenant(s)
    s.add(models.Payment(tenant_id=t.id, **{champ: "x"}))
    s.add(models.Payment(tenant_id=t.id, **{champ: "x"}))
    with pytest.raises(IntegrityError):
        s.commit()


def test_wapy_ref_est_unique():
    _doublon("wapy_ref")
    s = _session()
    t = _tenant(s)
    s.add_all([models.Payment(tenant_id=t.id), models.Payment(tenant_id=t.id)])
    s.commit()  # plusieurs NULL passent


def test_provider_tx_id_est_unique():
    _doublon("provider_tx_id")


def test_provider_session_id_est_unique_et_accepte_plusieurs_null():
    _doublon("provider_session_id")
    s = _session()
    t = _tenant(s)
    s.add_all([models.Payment(tenant_id=t.id), models.Payment(tenant_id=t.id)])
    s.commit()


def test_evenement_deja_vu_est_refuse():
    import pytest
    from sqlalchemy.exc import IntegrityError
    s = _session()
    s.add(models.WebhookEvent(id="evt1", provider="lomi"))
    s.add(models.WebhookEvent(id="evt1", provider="lomi"))
    with pytest.raises(IntegrityError):
        s.commit()
