"""Pont : destinataires inexistants, état réel du numéro, suivi de remise, webhook.

Réclamation d'un développeur (14/09/2026) : un numéro sans compte WhatsApp
recevait un 200, consommait le quota et n'était jamais livré ; `numero_connecte`
disait vrai avant tout appairage ; aucun moyen de connaître le sort d'un
message après acceptation.
"""
import hashlib
import hmac
import json
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import models, pont, wa
from saas.app import create_app
from saas.db import Base, make_engine


def _factory():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


class _Canal:
    """Faux WAHA : sait quels numéros existent et sous quelle forme canonique."""

    envoyes: list = []
    # numéro saisi (chiffres) -> chatId canonique ; absent = pas de compte WhatsApp
    existants: dict = {"22997101385": "22997101385@c.us", "2290197101385": "22997101385@c.us"}
    panne_verification = False

    def __init__(self, *a, **k):
        pass

    def verifier_existence(self, phone: str):
        if _Canal.panne_verification:
            return None, ""
        canon = _Canal.existants.get(phone)
        return (canon is not None), (canon or "")

    def send_text(self, chat_id, texte):
        _Canal.envoyes.append((chat_id, texte))
        return f"mid-{len(_Canal.envoyes)}"

    def parse_incoming(self, payload):
        from channel.base import IncomingMessage
        p = payload["payload"]
        return IncomingMessage(p["from"], p.get("body", ""), False, False, p.get("id", ""))


def _client(sf, monkeypatch, etat="WORKING"):
    _Canal.envoyes = []
    _Canal.panne_verification = False
    assert hasattr(wa, "channel_pont")
    monkeypatch.setattr(wa, "channel_pont", lambda sname: _Canal())
    monkeypatch.setattr(wa, "etat_pont", lambda sname: etat)
    monkeypatch.setattr(wa, "aligner_webhooks_pont", lambda *a, **k: "deja-a-jour")
    # Résolution DNS simulée : « monapp.bj » est public, « interne » ne l'est pas.
    monkeypatch.setattr(pont, "_adresses", lambda hote: ["10.0.0.5"] if hote == "interne" else ["93.184.216.34"])  # 203.0.113.x est réservé (TEST-NET), non « global »
    return TestClient(create_app(session_factory=sf))


def _app_pret(s):
    cle, prefixe, empreinte_cle = pont.generer_cle()
    a = models.PontApp(
        nom="App", email="dev@app.bj", password_hash="x", statut="actif", session_name="pont1",
        conditions_le=datetime.utcnow(), conditions_version=pont.CONDITIONS_VERSION,
        email_verifie_le=datetime.utcnow(), prefixe_cle=prefixe, cle_hash=empreinte_cle,
        intervalle_min_s=0, envois_par_heure=60, envois_par_jour=500,
    )
    s.add(a)
    s.commit()
    return a, cle


def _entetes(cle, idem="i1"):
    return {"Authorization": f"Bearer {cle}", "Idempotency-Key": idem}


def _corps(dest, texte="Paiement reçu : 50 000 FCFA."):
    return {"destinataire": dest, "texte": texte, "consentement": "insc-2026-114"}


# --- 1. Destinataire inexistant ----------------------------------------------

def test_numero_sans_compte_whatsapp_refuse_sans_consommer(monkeypatch):
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())

    r = c.post("/pont/v1/messages", json=_corps("+22990000009"), headers=_entetes(cle))
    assert r.status_code == 404 and r.json()["detail"] == "destinataire-inexistant"
    assert _Canal.envoyes == []
    assert c.get("/pont/v1/statut", headers=_entetes(cle)).json()["consommation"]["dernier_jour"] == 0


def test_les_deux_formes_d_un_numero_menent_au_meme_destinataire(monkeypatch):
    """Bénin : +2290197101385 (10 chiffres) et +22997101385 (8 chiffres) sont la
    même personne. L'envoi part vers le chatId canonique, et le plafond OTP par
    destinataire compte les deux formes ensemble."""
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())

    a = c.post("/pont/v1/otp", json={"destinataire": "+2290197101385", "code": "111111"}, headers=_entetes(cle, "o1"))
    b = c.post("/pont/v1/otp", json={"destinataire": "+22997101385", "code": "222222"}, headers=_entetes(cle, "o2"))
    assert a.status_code == 200 and b.status_code == 200
    assert [d for d, _ in _Canal.envoyes] == ["22997101385@c.us", "22997101385@c.us"]
    troisieme = c.post("/pont/v1/otp", json={"destinataire": "+2290197101385", "code": "333333"}, headers=_entetes(cle, "o3"))
    assert troisieme.status_code == 429 and troisieme.json()["detail"] == "plafond-otp-destinataire"


def test_verification_en_panne_n_empeche_pas_l_envoi(monkeypatch):
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())
    _Canal.panne_verification = True
    r = c.post("/pont/v1/messages", json=_corps("+22997101385"), headers=_entetes(cle))
    assert r.status_code == 200 and len(_Canal.envoyes) == 1


# --- 2. numero_connecte reflète la session ---------------------------------

def test_numero_connecte_suit_l_etat_reel_de_la_session(monkeypatch):
    sf = _factory()
    _, cle = _app_pret(sf())
    c = _client(sf, monkeypatch, etat="SCAN_QR_CODE")
    r = c.get("/pont/v1/statut", headers=_entetes(cle)).json()
    assert r["numero_connecte"] is False and r["whatsapp"] == "SCAN_QR_CODE"
    c = _client(sf, monkeypatch, etat="WORKING")
    assert c.get("/pont/v1/statut", headers=_entetes(cle)).json()["numero_connecte"] is True


# --- 3. Suivi de remise -------------------------------------------------------

def _ack(session_name, message_id, nom):
    return {"event": "message.ack", "session": session_name,
            "payload": {"id": message_id, "ack": 2, "ackName": nom, "fromMe": True}}


def test_l_etat_de_remise_se_lit_par_message(monkeypatch):
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())
    r = c.post("/pont/v1/messages", json=_corps("+22997101385"), headers=_entetes(cle))
    mid = r.json()["id"]
    assert r.json()["message_id"] == "mid-1"

    etat = c.get(f"/pont/v1/messages/{mid}", headers=_entetes(cle)).json()
    assert etat["statut"] == "envoye" and etat["remise"] == "acceptee"

    assert c.post("/webhook", json=_ack("pont1", "mid-1", "SERVER")).json()["status"] == "pont-ack"
    assert c.get(f"/pont/v1/messages/{mid}", headers=_entetes(cle)).json()["remise"] == "serveur"
    c.post("/webhook", json=_ack("pont1", "mid-1", "READ"))
    etat = c.get(f"/pont/v1/messages/{mid}", headers=_entetes(cle)).json()
    assert etat["remise"] == "lu" and etat["remise_le"]
    # Un accusé plus faible arrivé en retard ne fait pas reculer l'état.
    c.post("/webhook", json=_ack("pont1", "mid-1", "DEVICE"))
    assert c.get(f"/pont/v1/messages/{mid}", headers=_entetes(cle)).json()["remise"] == "lu"


def test_un_message_d_un_autre_compte_est_introuvable(monkeypatch):
    sf = _factory()
    c = _client(sf, monkeypatch)
    s = sf()
    _, cle = _app_pret(s)
    autre = models.PontApp(nom="Autre", email="x@y.z", password_hash="x", session_name="pont9", statut="actif")
    s.add(autre)
    s.commit()
    ligne = pont.journaliser(s, autre.id, "k", "emp", "texte", 5, "envoye")
    assert c.get(f"/pont/v1/messages/{ligne.id}", headers=_entetes(cle)).status_code == 404


def test_webhook_du_developpeur_recoit_les_remises_signees(monkeypatch):
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())
    recus = []
    monkeypatch.setattr(pont, "_poster_webhook", lambda url, corps, signature: recus.append((url, corps, signature)) or True)

    r = c.post("/pont/v1/webhook", json={"url": "https://monapp.bj/wapy"}, headers=_entetes(cle))
    assert r.status_code == 200
    secret = r.json()["secret"]
    assert secret and r.json()["url"] == "https://monapp.bj/wapy"
    # Le secret n'est montré qu'une fois.
    assert "secret" not in c.get("/pont/v1/statut", headers=_entetes(cle)).json().get("webhook", {})

    mid = c.post("/pont/v1/messages", json=_corps("+22997101385"), headers=_entetes(cle)).json()["id"]
    c.post("/webhook", json=_ack("pont1", "mid-1", "READ"))
    assert len(recus) == 1
    url, corps, signature = recus[0]
    assert url == "https://monapp.bj/wapy"
    charge = json.loads(corps)
    assert charge["evenement"] == "remise" and charge["id"] == mid and charge["remise"] == "lu"
    attendu = "sha256=" + hmac.new(secret.encode(), corps.encode(), hashlib.sha256).hexdigest()
    assert signature == attendu

    assert c.delete("/pont/v1/webhook", headers=_entetes(cle)).status_code == 200
    c.post("/webhook", json=_ack("pont1", "mid-1", "PLAYED"))
    assert len(recus) == 1


def test_webhook_refuse_une_url_non_https_ou_privee(monkeypatch):
    """Sans ce refus, une URL vers 10.x ou 127.0.0.1 ferait de l'API un relais
    vers WAHA ou la base (SSRF)."""
    sf = _factory()
    c = _client(sf, monkeypatch)
    _, cle = _app_pret(sf())
    for url in ("http://monapp.bj/wapy", "https://interne/hook", "https://127.0.0.1/hook",
                "https://10.0.0.1/hook", "https://user:mdp@monapp.bj/x"):
        assert c.post("/pont/v1/webhook", json={"url": url}, headers=_entetes(cle)).status_code == 400, url
