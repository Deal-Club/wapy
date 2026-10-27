"""Historique des paiements et factures."""
from datetime import datetime

import pytest
from sqlalchemy.orm import sessionmaker

from saas import auth, facturation, models
from saas.db import Base, make_engine


@pytest.fixture
def s():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)()


def _tenant(s, email):
    _, t = auth.signup(s, email, "x", "Chez " + email)
    s.commit()
    return t


def _pay(s, tenant, status="completed", amount=9900, paye=None, **kw):
    p = models.Payment(tenant_id=tenant.id, amount=amount, montant_paye=paye, status=status,
                       description="Abonnement Wapy Starter", provider="lomi",
                       created_at=kw.pop("created_at", datetime(2026, 10, 27, 9, 0)), **kw)
    s.add(p)
    s.commit()
    return p


def test_statuts_clients():
    assert facturation.statut_client("completed")["libelle"] == "Payé"
    assert facturation.statut_client("pending")["libelle"] == "En attente de confirmation"
    assert facturation.statut_client("failed")["cle"] == "echec"
    assert facturation.statut_client("refunded")["libelle"] == "Remboursé"
    assert facturation.statut_client("anomalie")["cle"] == "verification"
    assert facturation.statut_client("inconnu")["cle"] == "verification"


def test_historique_frais_et_total(s):
    t = _tenant(s, "a@b.com")
    _pay(s, t, paye=10359)
    h = facturation.historique(s, t.id)
    assert len(h) == 1
    assert (h[0]["prix"], h[0]["frais"], h[0]["total"]) == (9900, 459, 10359)


def test_sans_montant_paye_prix_seul(s):
    t = _tenant(s, "a@b.com")
    _pay(s, t, paye=None)
    h = facturation.historique(s, t.id)[0]
    assert (h["prix"], h["frais"], h["total"]) == (9900, 0, 9900)


def test_historique_isole_par_etablissement(s):
    a, b = _tenant(s, "a@b.com"), _tenant(s, "c@d.com")
    _pay(s, a)
    assert facturation.historique(s, b.id) == []


def test_numerotation_sequentielle_sans_trou_et_stable(s):
    a, b = _tenant(s, "a@b.com"), _tenant(s, "c@d.com")
    p1 = _pay(s, a)
    _pay(s, a, status="failed")
    p3 = _pay(s, b)
    facturation.historique(s, a.id)
    s.refresh(p1); s.refresh(p3)
    assert p1.facture_numero == "F-2026-000001"
    assert p3.facture_numero == "F-2026-000002"
    facturation.historique(s, a.id)
    s.refresh(p1)
    assert p1.facture_numero == "F-2026-000001"


def test_pas_de_facture_pour_paiement_non_conclu(s):
    t = _tenant(s, "a@b.com")
    p = _pay(s, t, status="pending")
    assert facturation.facture(s, t, p.id) is None
    assert facturation.historique(s, t.id)[0]["facture"] == ""


def test_facture_autre_etablissement_refusee(s):
    a, b = _tenant(s, "a@b.com"), _tenant(s, "c@d.com")
    p = _pay(s, a)
    assert facturation.facture(s, b, p.id) is None


def test_facture_detaille_les_frais(s, monkeypatch):
    monkeypatch.setenv("INVOICE_SELLER_NAME", "Wapy SARL")
    t = _tenant(s, "a@b.com")
    p = _pay(s, t, paye=10359, plan="essentiel")
    f = facturation.facture(s, t, p.id)
    assert f["numero"] == "F-2026-000001"
    assert [l["montant"] for l in f["lignes"]] == [9900, 459]
    assert f["total"] == 10359
    assert f["vendeur"]["nom"] == "Wapy SARL"
    assert f["plan"] == "Starter"
