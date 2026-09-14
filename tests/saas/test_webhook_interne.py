"""`/webhook` n'accepte que WAHA, sur le réseau interne.

Relevé le 14/09/2026 : la route répondait depuis Internet, sans authentification,
et les noms de session sont prévisibles (`t{id}`, `pont{id}`). N'importe qui
pouvait forger un « STOP » et désabonner un numéro arbitraire chez un
développeur, ou faire tourner le modèle d'un établissement à ses frais.

WAHA appelle `http://api:8000/webhook` directement ; tout ce qui passe par le
reverse-proxy porte `X-Forwarded-For`. C'est la seconde barrière : la première
est Caddy, qui ne publie plus cette route.
"""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import models, pont, wa
from saas.app import create_app
from saas.db import Base, make_engine


def _sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


class _Canal:
    def __init__(self, *a, **k):
        pass

    def parse_incoming(self, payload):
        from channel.base import IncomingMessage
        p = payload["payload"]
        return IncomingMessage(p["from"], p.get("body", ""), False, False, p.get("id", ""))


def _stop(sname):
    return {"session": sname, "event": "message",
            "payload": {"from": "22990000001@c.us", "body": "STOP", "id": "m1"}}


def _prep(monkeypatch):
    sf = _sf()
    s = sf()
    a = models.PontApp(nom="App", email="d@a.bj", password_hash="x", statut="actif",
                       session_name="pont1", email_verifie_le=datetime.utcnow())
    s.add(a)
    s.commit()
    monkeypatch.setattr(wa, "channel_pont", lambda sname: _Canal())
    monkeypatch.setattr(wa, "aligner_webhooks_pont", lambda *a, **k: "deja-a-jour")
    return sf, a.id, TestClient(create_app(session_factory=sf))


def test_un_appel_venu_du_proxy_est_refuse_sans_effet(monkeypatch):
    sf, app_id, c = _prep(monkeypatch)
    r = c.post("/webhook", json=_stop("pont1"), headers={"X-Forwarded-For": "203.0.113.7"})
    assert r.status_code == 403
    assert sf().query(models.PontBloque).filter_by(app_id=app_id).count() == 0


def test_waha_en_interne_est_accepte(monkeypatch):
    sf, app_id, c = _prep(monkeypatch)
    r = c.post("/webhook", json=_stop("pont1"))
    assert r.status_code == 200 and r.json()["status"] == "pont-desabonne"
    assert sf().query(models.PontBloque).filter_by(app_id=app_id).count() == 1


def test_caddy_ne_publie_plus_la_route_nue():
    """La route nue ne doit plus figurer dans ce que Caddy envoie à l'API ;
    `/webhook/*` (GeniusPay, signé) reste publié."""
    import pathlib
    import re

    caddy = (pathlib.Path(__file__).resolve().parents[2] / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    ligne = next(l for l in caddy.splitlines() if l.strip().startswith("@backend path"))
    chemins = ligne.split()[2:]
    assert "/webhook" not in chemins
    assert "/webhook/*" in chemins
    assert re.search(r"/pont/\*", ligne)
