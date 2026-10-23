"""Relances : chaque compte reçoit l'e-mail de l'étape où il s'est arrêté, une fois."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from saas import auth, config_repo, models, relance
from saas.db import Base, make_engine

MIDI = datetime(2026, 11, 3, 12, 0)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("SMTP_FROM", "contact@wapy.pro")
    monkeypatch.setenv("RELANCE_DEPUIS", "2026-10-01")
    monkeypatch.setenv("RELANCE_EXCLUS", "")
    monkeypatch.setenv("ADMIN_EMAILS", "")
    monkeypatch.delenv("RELANCE_ACTIVE", raising=False)


@pytest.fixture
def sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


class Boite:
    def __init__(self):
        self.envoyes = []

    def __call__(self, to, subject, text, html=None):
        self.envoyes.append((to, subject, text))
        return True


def _compte(sf, email="a@b.com", age=timedelta(days=2), verifie=True, fiche=False):
    s = sf()
    user, tenant = auth.signup(s, email, "x", "Chez Test")
    user.created_at = MIDI - age
    user.email_verifie_le = MIDI - age if verifie else None
    if fiche:
        config_repo.save_config(s, tenant.id, {"description": "Coiffeur"})
    s.commit()
    uid, tid = user.id, tenant.id
    s.close()
    return uid, tid


def _session_wa(sf, tid, status, last_seen):
    s = sf()
    s.add(models.WaSession(tenant_id=tid, session_name=f"t{tid}", status=status, last_seen=last_seen))
    s.commit()
    s.close()


def test_adresse_non_confirmee_recoit_le_lien(sf):
    _compte(sf, age=timedelta(hours=2), verifie=False)
    boite = Boite()
    assert relance.cycle(sf, MIDI, boite) == 1
    assert "confirmez votre adresse" in boite.envoyes[0][1]
    assert "/auth/verifier?token=" in boite.envoyes[0][2]


def test_fiche_vide_puis_whatsapp_puis_aide_dans_l_ordre(sf):
    uid, tid = _compte(sf, age=timedelta(hours=4))
    boite = Boite()
    relance.cycle(sf, MIDI, boite)
    assert "infos de votre activité" in boite.envoyes[-1][1]

    s = sf()
    config_repo.save_config(s, tid, {"description": "Coiffeur"})
    s.commit()
    s.close()
    relance.cycle(sf, MIDI + timedelta(days=1), boite)
    assert "WhatsApp" in boite.envoyes[-1][1] and len(boite.envoyes) == 2

    relance.cycle(sf, MIDI + timedelta(days=4), boite)
    assert "configurer avec vous" in boite.envoyes[-1][1] and len(boite.envoyes) == 3


def test_une_etape_n_est_jamais_envoyee_deux_fois(sf):
    _compte(sf, age=timedelta(hours=4))
    boite = Boite()
    relance.cycle(sf, MIDI, boite)
    relance.cycle(sf, MIDI + timedelta(hours=1), boite)
    relance.cycle(sf, MIDI + timedelta(hours=21), boite)
    assert len(boite.envoyes) == 1


def test_un_compte_qui_fonctionne_n_est_pas_relance(sf):
    _, tid = _compte(sf, fiche=True)
    _session_wa(sf, tid, "WORKING", MIDI)
    assert relance.cycle(sf, MIDI, Boite()) == 0


def test_session_tombee_previent_puis_attend_une_semaine(sf):
    _, tid = _compte(sf, fiche=True)
    _session_wa(sf, tid, "FAILED", MIDI - timedelta(hours=5))
    boite = Boite()
    relance.cycle(sf, MIDI, boite)
    assert "déconnecté" in boite.envoyes[0][1]
    relance.cycle(sf, MIDI + timedelta(days=3), boite)
    assert len(boite.envoyes) == 1
    relance.cycle(sf, MIDI + timedelta(days=8), boite)
    assert len(boite.envoyes) == 2


def test_session_abandonnee_depuis_longtemps_n_est_pas_relancee(sf):
    _, tid = _compte(sf, fiche=True)
    _session_wa(sf, tid, "STOPPED", MIDI - timedelta(days=60))
    assert relance.cycle(sf, MIDI, Boite()) == 0


def test_comptes_de_l_equipe_exclus(sf, monkeypatch):
    _compte(sf, email="equipe@wapy.pro", age=timedelta(hours=4))
    monkeypatch.setenv("RELANCE_EXCLUS", "Equipe@wapy.pro")
    assert relance.cycle(sf, MIDI, Boite()) == 0


def test_anciens_comptes_ignores_pour_l_accueil(sf, monkeypatch):
    monkeypatch.setenv("RELANCE_DEPUIS", "2026-11-01")
    _compte(sf, age=timedelta(days=30))
    assert relance.cycle(sf, MIDI, Boite()) == 0


def test_pas_d_envoi_la_nuit(sf):
    _compte(sf, age=timedelta(hours=4))
    assert relance.cycle(sf, MIDI.replace(hour=3), Boite()) == 0


def test_echec_d_envoi_ne_marque_pas_l_etape(sf):
    _compte(sf, age=timedelta(hours=4))
    assert relance.cycle(sf, MIDI, lambda *a, **k: False) == 0
    boite = Boite()
    assert relance.cycle(sf, MIDI, boite) == 1


def test_sans_smtp_rien_ne_part(sf, monkeypatch):
    monkeypatch.delenv("SMTP_HOST")
    _compte(sf, age=timedelta(hours=4))
    assert relance.cycle(sf, MIDI, Boite()) == 0


def _abonnement(sf, tid, statut, fin):
    s = sf()
    s.add(models.Subscription(tenant_id=tid, plan="", addons=[], status=statut, current_period_end=fin))
    t = s.get(models.Tenant, tid)
    if statut == "expired":
        t.status = "suspended"
    s.commit()
    s.close()


def test_essai_en_cours_est_aligne_sur_la_duree_annoncee_sans_etre_raccourci(sf):
    uid, tid = _compte(sf, age=timedelta(days=3))
    s = sf()
    s.get(models.Tenant, tid).created_at = MIDI - timedelta(days=3)
    s.commit(); s.close()
    _abonnement(sf, tid, "trial", MIDI + timedelta(days=4))
    assert relance.etendre_essais(sf, 30, MIDI) == [tid]
    s = sf()
    fin = s.query(models.Subscription).filter_by(tenant_id=tid).one().current_period_end
    s.close()
    assert fin == MIDI - timedelta(days=3) + timedelta(days=30)
    assert relance.etendre_essais(sf, 7, MIDI) == []  # jamais raccourci


def test_essai_expire_est_rouvert_une_fois_et_le_compte_prevenu(sf):
    uid, tid = _compte(sf, age=timedelta(days=20))
    _abonnement(sf, tid, "expired", MIDI - timedelta(days=5))
    boite = Boite()
    assert relance.rouvrir_essais(sf, [uid], 30, MIDI, boite) == [uid]
    assert "rouvert" in boite.envoyes[0][1]
    s = sf()
    sub = s.query(models.Subscription).filter_by(tenant_id=tid).one()
    assert sub.status == "trial" and sub.current_period_end == MIDI + timedelta(days=30)
    assert s.get(models.Tenant, tid).status == "active"
    s.close()
    assert relance.rouvrir_essais(sf, [uid], 30, MIDI, boite) == []


def test_reouverture_ignore_un_compte_qui_paie(sf):
    uid, tid = _compte(sf)
    _abonnement(sf, tid, "active", MIDI + timedelta(days=10))
    assert relance.rouvrir_essais(sf, [uid], 30, MIDI, Boite()) == []
