"""Telegram : prévenir l'opérateur des inscriptions, valider un pont depuis le téléphone."""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import models, pont, telegram
from saas.app import create_app
from saas.db import Base, make_engine


def _sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


def _telegram(monkeypatch):
    """Bot configuré, appels capturés au lieu de partir sur Internet."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "s3cret")
    appels = []
    monkeypatch.setattr(telegram, "_post", lambda methode, **charge: appels.append((methode, charge)) or {"ok": True})
    return appels


def _callback(pid: int, action: str, chat="4242") -> dict:
    return {"callback_query": {"id": "cb1", "data": f"pont:{action}:{pid}",
                               "message": {"message_id": 7, "chat": {"id": int(chat)}, "text": "…"}}}


def test_inscriptions_previennent_l_operateur(monkeypatch):
    appels = _telegram(monkeypatch)
    c = TestClient(create_app(session_factory=_sf()))
    c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "Chez Test"})
    c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "mdp-solide"})
    envois = [ch for m, ch in appels if m == "sendMessage"]
    assert len(envois) == 2
    assert "Chez Test" in envois[0]["text"] and "reply_markup" not in envois[0]
    assert "App" in envois[1]["text"] and "reply_markup" not in envois[1]


def test_les_boutons_arrivent_quand_les_conditions_sont_acceptees(monkeypatch):
    appels = _telegram(monkeypatch)
    c = TestClient(create_app(session_factory=_sf()))
    r = c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "mdp-solide"})
    c.post("/pont/v1/conditions", headers={"Authorization": f"Bearer {r.json()['token']}"})
    dernier = [ch for m, ch in appels if m == "sendMessage"][-1]
    boutons = dernier["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in boutons] == ["pont:valider:1", "pont:suspendre:1"]


def test_valider_depuis_telegram(monkeypatch):
    appels = _telegram(monkeypatch)
    sf = _sf()
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    pont.accepter_conditions(s, app)
    pid = app.id

    r = c.post("/telegram/webhook", json=_callback(pid, "valider"),
               headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
    assert r.status_code == 200
    s.expire_all()
    assert s.get(models.PontApp, pid).statut == "actif"
    methodes = [m for m, _ in appels]
    assert "answerCallbackQuery" in methodes and "editMessageText" in methodes
    assert "Validé" in [ch for m, ch in appels if m == "editMessageText"][0]["text"]

    r = c.post("/telegram/webhook", json=_callback(pid, "suspendre"),
               headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
    s.expire_all()
    assert s.get(models.PontApp, pid).statut == "suspendu"


def test_valider_sans_conditions_est_refuse_poliment(monkeypatch):
    appels = _telegram(monkeypatch)
    sf = _sf()
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    c.post("/telegram/webhook", json=_callback(app.id, "valider"),
           headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
    s.expire_all()
    assert s.get(models.PontApp, app.id).statut == "en_attente"
    reponse = [ch for m, ch in appels if m == "answerCallbackQuery"][0]["text"]
    assert "conditions" in reponse


def test_webhook_refuse_sans_secret_ou_depuis_un_autre_chat(monkeypatch):
    _telegram(monkeypatch)
    sf = _sf()
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    app = pont.inscrire(s, "App", "dev@b.com", "mdp-solide")
    pont.accepter_conditions(s, app)

    assert c.post("/telegram/webhook", json=_callback(app.id, "valider")).status_code == 403
    assert c.post("/telegram/webhook", json=_callback(app.id, "valider"),
                  headers={"X-Telegram-Bot-Api-Secret-Token": "faux"}).status_code == 403
    r = c.post("/telegram/webhook", json=_callback(app.id, "valider", chat="999"),
               headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
    assert r.status_code == 403
    s.expire_all()
    assert s.get(models.PontApp, app.id).statut == "en_attente"


def test_sans_configuration_rien_ne_part_et_rien_ne_casse(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    appels = []
    monkeypatch.setattr(telegram, "_post", lambda methode, **charge: appels.append(methode) or {})
    c = TestClient(create_app(session_factory=_sf()))
    assert c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "mdp-solide"}).status_code == 200
    assert appels == []
    assert c.post("/telegram/webhook", json=_callback(1, "valider")).status_code == 403


def test_erreur_reseau_journalisee_sans_le_jeton(monkeypatch):
    """L'exception de `requests` cite l'URL, donc le jeton du bot : seul son type est journalisé."""
    import logging

    import requests

    jeton = "123:jeton_de_test"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", jeton)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "4242")

    def en_panne(url, **k):
        raise requests.ConnectionError(f"HTTPSConnectionPool: Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "post", en_panne)
    lignes = []

    class _H(logging.Handler):
        def emit(self, record):
            lignes.append(record.getMessage())

    lg = logging.getLogger("wapy.saas")
    h, niveau = _H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    try:
        assert telegram.envoyer("bonjour") is False
    finally:
        lg.removeHandler(h)
        lg.setLevel(niveau)
    assert lignes and all(jeton not in ligne and "jeton_de_test" not in ligne for ligne in lignes)
    assert any("ConnectionError" in ligne for ligne in lignes)
