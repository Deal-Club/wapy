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
    # Deux e-mails : la vérification d'adresse à l'inscription, puis le lien.
    assert len(envoyes) == 2 and envoyes[-1][0] == "a@b.com"
    token = _lien_reset(envoyes[-1][2])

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
    token = _lien_reset(envoyes[-1][2])
    r = c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "nouveau-mdp"})
    assert r.status_code == 200 and r.json()["espace"] == "pont"
    assert c.post("/pont/auth/connexion", json={"email": "dev@b.com", "mot_de_passe": "nouveau-mdp"}).status_code == 200


def test_mot_de_passe_trop_court_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "ancien-mdp", "resto_nom": "T"})
    c.post("/auth/mot-de-passe-oublie", json={"email": "a@b.com"})
    token = _lien_reset(envoyes[-1][2])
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
    # `app.py` (racine) coupe la propagation du logger « wapy » : quand ses
    # tests ont tourné avant, rien de « wapy.saas » n'atteint plus caplog par
    # la racine. On écoute le logger lui-même.
    journal = logging.getLogger("wapy.saas")
    journal.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.WARNING, logger="wapy.saas"):
            c.post("/auth/login", json={"email": "dev@b.com", "password": "mdp-correct"})
            c.post("/auth/login", json={"email": "personne@b.com", "password": "x"})
    finally:
        journal.removeHandler(caplog.handler)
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


# --- Vérification de l'adresse ---------------------------------------------

class _FauxWa:
    """Module WAHA muet : on teste le verrou, pas la connexion WhatsApp."""

    @staticmethod
    def session_name(tid):
        return f"t{tid}"

    @staticmethod
    def start_session(tenant, webhook):
        pass

    @staticmethod
    def channel_for(tenant):
        raise AssertionError("pas de canal en test")


def _client_wa(sf):
    return TestClient(create_app(session_factory=sf, wa_module=_FauxWa), follow_redirects=False,
                      base_url="https://testserver")


def _lien_verif(texte: str) -> str:
    m = re.search(r"/auth/verifier\?token=([A-Za-z0-9._-]+)", texte)
    assert m, texte
    return m.group(1)


def test_inscription_envoie_un_lien_et_whatsapp_attend_la_verification(monkeypatch):
    sf = _factory()
    c = _client_wa(sf)
    envoyes = _boite(monkeypatch)
    r = c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "T"})
    tok = r.json()["token"]
    en_tete = {"Authorization": f"Bearer {tok}"}

    assert len(envoyes) == 1 and "verifier" in envoyes[0][2]
    assert c.get("/api/me", headers=en_tete).json()["email_verifie"] is False
    r = c.post("/api/wa/connect", headers=en_tete)
    assert r.status_code == 403 and r.json()["detail"] == "email-non-verifie"

    r = c.get(f"/auth/verifier?token={_lien_verif(envoyes[0][2])}")
    assert r.status_code == 302 and "/dashboard?verifie=1" in r.headers["location"]
    assert c.get("/api/me", headers=en_tete).json()["email_verifie"] is True
    assert c.post("/api/wa/connect", headers=en_tete).status_code == 200


def test_compte_pont_ne_genere_pas_de_cle_sans_verification(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    r = c.post("/pont/auth/inscription", json={"nom": "App", "email": "dev@b.com", "mot_de_passe": "mdp-solide"})
    en_tete = {"Authorization": f"Bearer {r.json()['token']}"}
    c.post("/pont/v1/conditions", headers=en_tete)
    assert c.get("/pont/v1/compte", headers=en_tete).json()["blocage"] == "email-non-verifie"
    r = c.post("/pont/v1/cle", headers=en_tete)
    assert r.status_code == 403 and r.json()["detail"] == "email-non-verifie"

    r = c.get(f"/auth/verifier?token={_lien_verif(envoyes[0][2])}")
    assert "/developpeurs/console?verifie=1" in r.headers["location"]
    assert c.get("/pont/v1/compte", headers=en_tete).json()["email_verifie"] is True
    assert c.post("/pont/v1/cle", headers=en_tete).status_code == 200


def test_renvoi_du_lien_de_verification(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    r = c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "T"})
    en_tete = {"Authorization": f"Bearer {r.json()['token']}"}
    assert c.post("/auth/verification/renvoyer", headers=en_tete).status_code == 200
    assert len(envoyes) == 2 and envoyes[1][0] == "a@b.com"


def test_lien_de_verification_perime_ou_forge_refuse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    s = sf()
    user, _ = auth.signup(s, "a@b.com", "mdp-solide", "T")
    vieux = auth.sign_verification("etablissement", user.id, user.email, now=1)
    r = c.get(f"/auth/verifier?token={vieux}")
    assert "verifie=erreur" in r.headers["location"]
    assert s.get(models.User, user.id).email_verifie_le is None


def test_google_reprend_un_compte_non_verifie_et_coupe_l_ancien_mot_de_passe(monkeypatch):
    """Quelqu'un inscrit l'adresse d'un tiers avec son propre mot de passe. Le
    tiers arrive ensuite par Google, qui atteste l'adresse : le compte est à
    lui, l'ancien mot de passe et les anciennes sessions ne valent plus rien."""
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    _google(monkeypatch, email="victime@b.com")
    r = c.post("/auth/signup", json={"email": "victime@b.com", "password": "mdp-du-squatteur", "resto_nom": "T"})
    jeton_squatteur = r.json()["token"]

    r = c.get("/auth/google?espace=etablissement")
    r = c.get(f"/auth/google/callback?code=abc&state={_state_depuis(r.headers['location'])}")
    assert "/connexion-google#" in r.headers["location"]

    assert c.post("/auth/login", json={"email": "victime@b.com", "password": "mdp-du-squatteur"}).status_code == 401
    assert c.get("/api/me", headers={"Authorization": f"Bearer {jeton_squatteur}"}).status_code == 401
    assert sf().query(models.User).filter_by(email="victime@b.com").one().email_verifie_le is not None


# --- Sessions : révocation et renouvellement ---------------------------------

def test_deconnexion_de_partout(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "T"})
    t1 = c.post("/auth/login", json={"email": "a@b.com", "password": "mdp-solide"}).json()["token"]
    t2 = c.post("/auth/login", json={"email": "a@b.com", "password": "mdp-solide"}).json()["token"]
    r = c.post("/api/sessions/revoquer", headers={"Authorization": f"Bearer {t1}"})
    assert r.status_code == 200
    t3 = r.json()["token"]
    assert c.get("/api/me", headers={"Authorization": f"Bearer {t2}"}).status_code == 401
    assert c.get("/api/me", headers={"Authorization": f"Bearer {t3}"}).status_code == 200


def test_reinitialisation_deconnecte_les_autres_sessions(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "ancien-mdp", "resto_nom": "T"})
    ancien = c.post("/auth/login", json={"email": "a@b.com", "password": "ancien-mdp"}).json()["token"]
    c.post("/auth/mot-de-passe-oublie", json={"email": "a@b.com"})
    token = _lien_reset(envoyes[-1][2])
    nouveau = c.post("/auth/reinitialiser", json={"token": token, "mot_de_passe": "nouveau-mdp"}).json()["token"]
    assert c.get("/api/me", headers={"Authorization": f"Bearer {ancien}"}).status_code == 401
    assert c.get("/api/me", headers={"Authorization": f"Bearer {nouveau}"}).status_code == 200


def test_changement_de_mot_de_passe_rend_un_jeton_neuf(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    ancien = c.post("/auth/signup", json={"email": "a@b.com", "password": "ancien-mdp", "resto_nom": "T"}).json()["token"]
    r = c.post("/api/change-password", json={"new_password": "nouveau-mdp"}, headers={"Authorization": f"Bearer {ancien}"})
    assert r.status_code == 200 and "token" in r.json()
    assert c.get("/api/me", headers={"Authorization": f"Bearer {ancien}"}).status_code == 401
    assert c.get("/api/me", headers={"Authorization": f"Bearer {r.json()['token']}"}).status_code == 200


def test_un_jeton_vieux_d_un_jour_est_renouvele_par_me(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    s = sf()
    user, tenant = auth.signup(s, "a@b.com", "mdp-solide", "T")
    import time
    recent = auth.create_token(user.id, tenant.id)
    vieux = auth.create_token(user.id, tenant.id, now=int(time.time()) - 2 * 24 * 3600)
    assert "token_renouvele" not in c.get("/api/me", headers={"Authorization": f"Bearer {recent}"}).json()
    neuf = c.get("/api/me", headers={"Authorization": f"Bearer {vieux}"}).json()["token_renouvele"]
    assert auth.decode_token(neuf)["uid"] == user.id


# --- Limitation de débit ---------------------------------------------------

def test_trop_d_essais_de_connexion_sur_une_adresse_repond_429(monkeypatch):
    sf = _factory()
    c = _client(sf)
    _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "T"})
    codes = [c.post("/auth/login", json={"email": "a@b.com", "password": "faux"}).status_code for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[10] == 429
    # Le bon mot de passe ne passe plus non plus tant que la fenêtre court :
    # c'est le prix d'une borne qui protège aussi le compte visé.
    r = c.post("/auth/login", json={"email": "a@b.com", "password": "mdp-solide"})
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_demandes_de_reinitialisation_bornees_par_adresse(monkeypatch):
    sf = _factory()
    c = _client(sf)
    envoyes = _boite(monkeypatch)
    c.post("/auth/signup", json={"email": "a@b.com", "password": "mdp-solide", "resto_nom": "T"})
    codes = [c.post("/auth/mot-de-passe-oublie", json={"email": "a@b.com"}).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert len(envoyes) == 1 + 3  # inscription + trois demandes
