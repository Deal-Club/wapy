"""Entretien de la base : purge des tables qui ne font que grossir, et
pagination de la liste d'incidents de l'administration."""
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import auth, health, models, pont
from saas.app import create_app
from saas.db import Base, make_engine


def _sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


def _incident(s, tenant_id, il_y_a_jours: int):
    s.add(models.SessionIncident(tenant_id=tenant_id, status="FAILED", note="x",
                                 created_at=datetime.utcnow() - timedelta(days=il_y_a_jours)))


def test_entretien_purge_les_incidents_anciens_et_garde_les_recents():
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    _incident(s, t.id, 45)
    _incident(s, t.id, 31)
    _incident(s, t.id, 29)
    _incident(s, t.id, 0)
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["session_incidents"] == 2
    restants = sf().query(models.SessionIncident).count()
    assert restants == 2


def test_entretien_purge_le_journal_du_pont_et_borne_les_messages_traites():
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    pont.journaliser(s, app.id, "vieux", "emp", "otp", 10, "envoye", "")
    s.query(models.PontEnvoi).update({"created_at": datetime.utcnow() - timedelta(days=pont.RETENTION_JOURS + 1)})
    pont.journaliser(s, app.id, "recent", "emp2", "otp", 10, "envoye", "")
    for i in range(health.MESSAGES_TRAITES_MAX + 50):
        s.add(models.ProcessedMessage(tenant_id=t.id, msg_id=f"m{i}"))
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["pont_envois"] == 1
    assert sf().query(models.PontEnvoi).count() == 1
    assert bilan["processed_messages"] == 50
    assert sf().query(models.ProcessedMessage).count() == health.MESSAGES_TRAITES_MAX


def test_entretien_ne_tourne_qu_une_fois_par_heure():
    sf = _sf()
    horloge = {"t": 1_000_000.0}
    assert health.entretien_si_du(sf, maintenant=lambda: horloge["t"]) is not None
    assert health.entretien_si_du(sf, maintenant=lambda: horloge["t"] + 60) is None
    horloge["t"] += 3601
    assert health.entretien_si_du(sf, maintenant=lambda: horloge["t"]) is not None


def test_incidents_admin_pagines(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "admin@wapy.io")
    sf = _sf()
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    admin, t = auth.signup(s, "admin@wapy.io", "x", "Wapy")
    for i in range(45):
        s.add(models.SessionIncident(tenant_id=t.id, status="FAILED", note=f"n{i}"))
    s.commit()
    en_tete = {"Authorization": f"Bearer {auth.token_pour(admin)}"}

    r = c.get("/api/admin/incidents?page=1&par_page=20", headers=en_tete).json()
    assert r["total"] == 45 and r["page"] == 1 and r["pages"] == 3 and len(r["incidents"]) == 20
    assert r["incidents"][0]["note"] == "n44"  # le plus récent d'abord

    r3 = c.get("/api/admin/incidents?page=3&par_page=20", headers=en_tete).json()
    assert len(r3["incidents"]) == 5 and r3["incidents"][-1]["note"] == "n0"

    # Hors bornes : on retombe sur la dernière page, jamais sur une erreur.
    assert c.get("/api/admin/incidents?page=99&par_page=20", headers=en_tete).json()["page"] == 3
    assert c.get("/api/admin/incidents?par_page=5000", headers=en_tete).json()["par_page"] == 100


# --- Rétention des conversations ----------------------------------------------
#
# `entretien` purgeait les incidents, le journal du pont et l'idempotence des
# messages, mais JAMAIS les conversations : la table qui grossit le plus vite, et
# la seule qui contienne ce que les clients ont écrit. Une durée de conservation
# annoncée sur /confidentialite sans purge derrière n'est pas une durée.


def _message(s, tenant_id, il_y_a_jours: int, contenu="bonjour", role="user"):
    s.add(models.Conversation(
        tenant_id=tenant_id, chat_id="221770000000@c.us", role=role, content=contenu,
        created_at=datetime.utcnow() - timedelta(days=il_y_a_jours),
    ))


def _webchat(s, tenant_id, il_y_a_jours: int):
    quand = datetime.utcnow() - timedelta(days=il_y_a_jours)
    sess = models.WebChatSession(tenant_id=tenant_id, session_key=f"k{il_y_a_jours}",
                                 created_at=quand, last_at=quand)
    s.add(sess)
    s.flush()
    s.add(models.WebChatMessage(session_id=sess.id, role="user", content="salut",
                                created_at=quand))
    return sess


def test_purge_par_date_du_message(monkeypatch):
    """366 jours part, 364 jours reste. La borne est la date du message."""
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    _message(s, t.id, 366, "vieux")
    _message(s, t.id, 364, "recent")
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["conversations"] == 1
    restants = sf().query(models.Conversation).all()
    assert [m.content for m in restants] == ["recent"]


def test_purge_le_chat_du_site_et_ses_sessions_vides(monkeypatch):
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    _webchat(s, t.id, 400)
    _webchat(s, t.id, 10)
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["webchat_messages"] == 1
    assert bilan["webchat_sessions"] == 1
    assert sf().query(models.WebChatSession).count() == 1
    assert sf().query(models.WebChatMessage).count() == 1


def test_purge_les_alertes_et_les_passages_de_main_resolus(monkeypatch):
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    vieux = datetime.utcnow() - timedelta(days=400)
    s.add(models.StaffAlert(tenant_id=t.id, msg_id="m1", client_id="c1", created_at=vieux))
    s.add(models.StaffAlert(tenant_id=t.id, msg_id="m2", client_id="c1"))
    s.add(models.Handoff(tenant_id=t.id, staff_number="22177", client_id="c1",
                         resolved=True, created_at=vieux))
    # Un passage de main NON résolu, même ancien, reste : quelqu'un attend encore
    # une réponse, et le supprimer effacerait cette attente sans la traiter.
    s.add(models.Handoff(tenant_id=t.id, staff_number="22177", client_id="c2",
                         resolved=False, created_at=vieux))
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["staff_alerts"] == 1
    assert bilan["handoffs"] == 1
    assert sf().query(models.Handoff).count() == 1
    assert sf().query(models.Handoff).first().resolved is False


def test_le_refus_de_contact_survit_a_la_purge(monkeypatch):
    """`conv_state` porte les « STOP » : un client qui a demandé à ne plus être
    contacté le reste pour toujours. Purger cette ligne, c'est le re-contacter."""
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    s.add(models.ConvState(tenant_id=t.id, chat_id="221770000000@c.us", optout=True))
    _message(s, t.id, 400)
    # Les autres tables de valeur ne bougent pas non plus.
    s.add(models.Record(tenant_id=t.id, chat_id="c", kind="Commande", content="x",
                        created_at=datetime.utcnow() - timedelta(days=400)))
    s.add(models.AiCost(tenant_id=t.id, month="2025-01", task="brain", model="m",
                        cost_micro_usd=10))
    s.commit()

    health.entretien(sf)

    s2 = sf()
    etat = s2.query(models.ConvState).first()
    assert etat is not None and etat.optout is True
    assert s2.query(models.Record).count() == 1
    assert s2.query(models.AiCost).count() == 1


def test_aucun_autre_etablissement_touche(monkeypatch):
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t1 = auth.signup(s, "a@b.com", "x", "T1")
    _, t2 = auth.signup(s, "c@d.com", "x", "T2")
    _message(s, t1.id, 400, "vieux t1")
    _message(s, t2.id, 10, "recent t2")
    s.commit()

    health.entretien(sf)

    restants = sf().query(models.Conversation).all()
    assert [(m.tenant_id, m.content) for m in restants] == [(t2.id, "recent t2")]


def test_la_simulation_compte_sans_supprimer(monkeypatch):
    """Mode par défaut au premier déploiement : la suppression est définitive, on
    veut voir les chiffres avant."""
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.delenv("RETENTION_SIMULATION", raising=False)
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    _message(s, t.id, 400)
    _webchat(s, t.id, 400)
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["simulation"] is True
    assert bilan["conversations"] == 1
    assert bilan["webchat_messages"] == 1
    assert sf().query(models.Conversation).count() == 1
    assert sf().query(models.WebChatMessage).count() == 1


def test_retention_desactivee_ne_purge_rien(monkeypatch):
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "0")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    _message(s, t.id, 5000)
    s.commit()

    bilan = health.entretien(sf)

    assert "conversations" not in bilan
    assert sf().query(models.Conversation).count() == 1


def test_purge_par_petits_lots(monkeypatch):
    """Un DELETE sur un an de conversations verrouille la table le temps qu'il
    dure. On supprime par lots bornés, en validant chaque lot."""
    monkeypatch.setenv("RETENTION_CONVERSATIONS_JOURS", "365")
    monkeypatch.setenv("RETENTION_SIMULATION", "0")
    monkeypatch.setattr(health, "LOT_PURGE", 10)
    sf = _sf()
    s = sf()
    _, t = auth.signup(s, "a@b.com", "x", "T")
    for i in range(25):
        _message(s, t.id, 400, f"m{i}")
    s.commit()

    bilan = health.entretien(sf)

    assert bilan["conversations"] == 25
    assert sf().query(models.Conversation).count() == 0
