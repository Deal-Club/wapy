"""Accès au compte : réinitialisation du mot de passe, connexion Google, journal.

Ces trois flux sont nés d'un même constat : un développeur qui se connectait
avec des identifiants corrects sur la mauvaise page (`/login` au lieu de
`/developpeurs`) lisait « identifiants invalides » et n'avait aucun recours.
"""
import logging
import re
from urllib.parse import parse_qs, urlparse

import jwt
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import auth, google_login, models, notify, pont
from saas.app import create_app
from saas.db import Base, make_engine


def _factory():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


def _client(sf):
    # En https comme la production : le cookie du flux Google est `Secure`, il
    # ne circulerait pas sur un `http://testserver`.
    return TestClient(create_app(session_factory=sf), follow_redirects=False, base_url="https://testserver")


def _boite(monkeypatch):
    """Capture les e-mails au lieu de parler à un serveur SMTP."""
    envoyes = []
    monkeypatch.setattr(notify, "email_enabled", lambda: True)
    monkeypatch.setattr(notify, "send_email", lambda to, subject, text, html=None: envoyes.append((to, subject, text)) or True)
    return envoyes


def _lien_reset(texte: str) -> str:
    m = re.search(r"token=([A-Za-z0-9._-]+)", texte)
    assert m, texte
    return m.group(1)


# --- Mot de passe oublié ---------------------------------------------------

def test_reinitialisation_de_bout_en_bout(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "ancien-mdp", "resto_nom": "Chez Test"})

    r = c.post("/auth/mot-de-passe-oublie", json={"email": "A@b.com"})
    assert r.status_code == 200
    assert len(envoyes) == 1 and envoyes[0][0] == "a@b.com"
    token = _lien_reset(envoyes[0][2])

    r = c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "nouveau-mdp"})
    assert r.status_code == 200, r.text
    assert r.json()["espace"] == "etablissement" and "token" in r.json()

    assert c.post("/auth/login", json={"email": "a@b.com", "password": "nouveau-mdp"}).status_code == 200
    assert c.post("/auth/login", json={"email": "a@b.com", "password": "ancien-mdp"}).status_code == 401
    # Le lien ne vaut qu'une fois : rejoué, il est refusé.
    r = c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "encore-un-autre"})
    assert r.status_code == 400


def test_email_inconnu_repond_200_sans_rien_envoyer(monkeypatch):
    """Ne jamais dire si une adresse a un compte : la réponse est la même."""
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    assert c.post("/auth/mot-de-passe-oublie", json={"email": "inconnu@b.com"}).status_code == 200
    assert envoyes == []


def test_reinitialisation_compte_pont(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "ancien-mdp"})

    c.post("/auth/mot-de-passe-oublie", json={"email": "dev@b.com"})
    token = _lien_reset(envoyes[0][2])
    r = c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "nouveau-mdp"})
    assert r.status_code == 200 and r.json()["espace"] == "pont"
    assert c.post("/pont/auth/connexion", json={"email": "dev@b.com", "mot_de_passe": "nouveau-mdp"}).status_code == 200


def test_mot_de_passe_trop_court_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "ancien-mdp", "resto_nom": "T"})
    c.post("/auth/mot-de-passe-oublie", json={"email": "a@b.com"})
    token = _lien_reset(envoyes[0][2])
    assert c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "court"}).status_code == 400


def test_jeton_de_reinitialisation_expire_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    s = sf()
    user, _ = auth.signup(s, "a@b.com", "ancien-mdp", "T")
    token = auth.sign_reset("etablissement", user.id, user.password_hash, now=1)
    assert c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "nouveau-mdp"}).status_code == 400


# --- Journal des connexions refusées ---------------------------------------

def test_connexion_refusee_dit_pourquoi_dans_le_journal(caplog):
    sf = _factory()
    c = _client(sf)
    c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "mdp-correct"})
    with caplog.at_level(logging.WARNING, logger="wapy.saas"):
        c.post("/auth/login", json={"email": "dev@b.com", "password": "mdp-correct"})
        c.post("/auth/login", json={"email": "personne@b.com", "password": "x"})
    texte = caplog.text
    assert "compte développeur" in texte
    assert "inconnu" in texte
    # L'adresse est masquée : ni l'adresse complète ni le mot de passe.
    assert "dev@b.com" not in texte and "mdp-correct" not in texte


# --- Connexion Google -----------------------------------------------------

def _google(monkeypatch, email="g@b.com", verifie=True, nom="Marie"):
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "id-test")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "secret-test")
    monkeypatch.setattr(google_login, "exchange_code", lambda code: {"access_token": "acc-" + code})
    monkeypatch.setattr(google_login, "profil", lambda acc: {"email": email, "verified_email": verifie, "name": nom})


def _state_depuis(location: str) -> str:
    return parse_qs(urlparse(location).query)["state"][0]


def test_google_cree_le_compte_puis_le_retrouve(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _google(monkeypatch)

    r = c.get("/auth/google?espace=etablissement")
    assert r.status_code == 302 and r.headers["location"].startswith("https://accounts.google.com/")
    state = _state_depuis(r.headers["location"])

    r = c.get(f"/auth/google/callback?code=abc&state={state}")
    assert r.status_code == 302
    dest = r.headers["location"]
    assert "/connexion-google#" in dest and "espace=etablissement" in dest
    token = re.search(r"token=([^&]+)", dest).group(1)
    uid = auth.decode_token(token)["uid"]

    s = sf()
    user = s.get(models.User, uid)
    assert user.email == "g@b.com" and user.role == "owner"
    assert s.get(models.Tenant, user.tenant_id).name == "Marie"
    assert s.query(models.Subscription).filter_by(tenant_id=user.tenant_id).count() == 1

    # Seconde connexion : même compte, pas de doublon.
    r = c.get("/auth/google?espace=etablissement")
    r = c.get(f"/auth/google/callback?code=def&state={_state_depuis(r.headers['location'])}")
    assert auth.decode_token(re.search(r"token=([^&]+)", r.headers["location"]).group(1))["uid"] == uid
    assert s.query(models.User).count() == 1


def test_google_ouvre_un_compte_pont(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _google(monkeypatch, email="dev@b.com", nom="Paul")
    r = c.get("/auth/google?espace=pont")
    r = c.get(f"/auth/google/callback?code=abc&state={_state_depuis(r.headers['location'])}")
    dest = r.headers["location"]
    assert "espace=pont" in dest
    token = re.search(r"token=([^&]+)", dest).group(1)
    pid = jwt.decode(token, auth.JWT_SECRET, algorithms=[auth.JWT_ALGO])["pid"]
    s = sf()
    compte = s.get(models.PontApp, pid)
    assert compte.email == "dev@b.com" and compte.statut == "en_attente"
    assert pont.app_pour_token(s, token) is compte


def test_google_email_non_verifie_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _google(monkeypatch, verifie=False)
    r = c.get("/auth/google?espace=etablissement")
    r = c.get(f"/auth/google/callback?code=abc&state={_state_depuis(r.headers['location'])}")
    assert r.status_code == 302 and "google=erreur" in r.headers["location"]
    assert sf().query(models.User).count() == 0


def test_google_retour_depuis_un_autre_navigateur_refuse(monkeypatch):
    """Login CSRF : un `state` valide mais lancé par un autre navigateur (pas
    de cookie, ou un autre) ne doit ouvrir aucune session."""
    sf = _factory()
    _google(monkeypatch)
    attaquant = _client(sf)
    r = attaquant.get("/auth/google?espace=etablissement")
    state = _state_depuis(r.headers["location"])

    victime = _client(sf)
    r = victime.get(f"/auth/google/callback?code=abc&state={state}")
    assert r.status_code == 302 and "google=erreur" in r.headers["location"]
    assert sf().query(models.User).count() == 0


def test_google_state_forge_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _google(monkeypatch)
    r = c.get("/auth/google/callback?code=abc&state=nimporte")
    assert r.status_code == 302 and "google=erreur" in r.headers["location"]


def test_google_non_configure(monkeypatch):
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
    c = _client(_factory())
    assert c.get("/auth/google").status_code == 503


# --- Durée de session -------------------------------------------------------

def test_session_dure_trente_jours():
    """Sept jours : l'administrateur retrouvait un tableau de bord vide chaque semaine."""
    assert auth.TOKEN_TTL == 30 * 24 * 3600
