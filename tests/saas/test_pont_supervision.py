"""Sessions de pont : ne pas redémarrer ce qui marche, supervision, échec rapide.

Constaté en production le 14/09/2026 : réaligner les webhooks au démarrage de
l'API faisait un PUT sur chaque session, et WAHA redémarre une session à chaque
PUT. Et une session tombée (`pont2`, FAILED) n'était signalée à personne : les
envois revenaient en 502 un par un, après un aller-retour vers WAHA.
"""
from datetime import datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import health, models, notify, pont, telegram, wa
from saas.app import create_app
from saas.db import Base, make_engine


def _sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


def _app(s, session_name="pont1", **kw):
    cle, prefixe, empreinte_cle = pont.generer_cle()
    a = models.PontApp(
        nom=kw.get("nom", "App"), email=kw.get("email", f"dev+{session_name}@app.bj"), password_hash="x",
        statut="actif", session_name=session_name,
        conditions_le=datetime.utcnow(), conditions_version=pont.CONDITIONS_VERSION,
        email_verifie_le=datetime.utcnow(), prefixe_cle=prefixe, cle_hash=empreinte_cle,
        intervalle_min_s=0, envois_par_heure=60, envois_par_jour=500,
        wa_etat=kw.get("wa_etat"),
    )
    s.add(a)
    s.commit()
    return a, cle


# --- Réalignement des webhooks : seulement si nécessaire -----------------------

def test_aligner_ne_touche_pas_une_session_deja_configuree(monkeypatch):
    appels = []
    monkeypatch.setattr(wa, "config_session_pont",
                        lambda sname: {"webhooks": [{"url": "u", "events": list(wa.EVENEMENTS_PONT)}]})
    monkeypatch.setattr(wa, "_put_config_pont", lambda sname, url: appels.append(sname) or True)
    assert wa.aligner_webhooks_pont("pont1", "u") == "deja-a-jour"
    assert appels == []


def test_aligner_reconfigure_une_session_sans_accuses(monkeypatch):
    appels = []
    monkeypatch.setattr(wa, "config_session_pont",
                        lambda sname: {"webhooks": [{"url": "u", "events": ["message", "session.status"]}]})
    monkeypatch.setattr(wa, "_put_config_pont", lambda sname, url: appels.append(sname) or True)
    assert wa.aligner_webhooks_pont("pont1", "u") == "reconfiguree"
    assert appels == ["pont1"]


def test_aligner_ignore_une_session_introuvable(monkeypatch):
    appels = []
    monkeypatch.setattr(wa, "config_session_pont", lambda sname: None)
    monkeypatch.setattr(wa, "_put_config_pont", lambda sname, url: appels.append(sname) or True)
    assert wa.aligner_webhooks_pont("pont1", "u") == "introuvable"
    assert appels == []


# --- Échec rapide quand le numéro n'est pas connecté -------------------------

class _Canal:
    envoyes: list = []

    def __init__(self, *a, **k):
        pass

    def verifier_existence(self, phone):
        raise AssertionError("WAHA ne doit pas être interrogé quand la session est tombée")

    def send_text(self, chat_id, texte):
        _Canal.envoyes.append(chat_id)
        return "mid"


def _client(sf, monkeypatch, etat):
    _Canal.envoyes = []
    monkeypatch.setattr(wa, "channel_pont", lambda sname: _Canal())
    monkeypatch.setattr(wa, "etat_pont", lambda sname: etat)
    monkeypatch.setattr(wa, "aligner_webhooks_pont", lambda *a, **k: "deja-a-jour")
    return TestClient(create_app(session_factory=sf))


def _envoyer(c, cle):
    return c.post("/pont/v1/messages",
                  json={"destinataire": "+22997101385", "texte": "Reçu.", "consentement": "x"},
                  headers={"Authorization": f"Bearer {cle}", "Idempotency-Key": "k1"})


def test_session_tombee_refuse_vite_sans_consommer(monkeypatch):
    sf = _sf()
    _, cle = _app(sf())
    c = _client(sf, monkeypatch, etat="FAILED")
    r = _envoyer(c, cle)
    assert r.status_code == 503 and r.json()["detail"] == "numero-deconnecte"
    assert r.headers.get("Retry-After")
    assert _Canal.envoyes == []
    s = sf()
    assert s.query(models.PontEnvoi).filter_by(statut="envoye").count() == 0


def test_etat_inconnu_ne_bloque_pas_l_envoi(monkeypatch):
    """WAHA injoignable pour la question d'état : on tente quand même, le 502
    éventuel dira la vérité. Refuser sur un doute bloquerait tout le monde."""
    sf = _sf()
    _, cle = _app(sf())
    c = _client(sf, monkeypatch, etat="UNKNOWN")
    monkeypatch.setattr(_Canal, "verifier_existence", lambda self, phone: (None, ""))
    assert _envoyer(c, cle).status_code == 200


# --- Supervision des sessions de pont ------------------------------------------

class _WaPont:
    def __init__(self, etats):
        self.etats = etats

    def etat_pont(self, sname):
        return self.etats.get(sname, "UNKNOWN")


def _captures(monkeypatch):
    tg, mails = [], []
    monkeypatch.setattr(telegram, "envoyer", lambda texte, boutons=None: tg.append(texte) or True)
    monkeypatch.setattr(notify, "send_email", lambda to, subject, text, html=None: mails.append((to, subject)) or True)
    return tg, mails


def test_une_session_qui_tombe_previent_l_operateur_et_le_developpeur(monkeypatch):
    sf = _sf()
    s = sf()
    _app(s, "pont2", nom="MouvTrack", email="mouv@track.bj", wa_etat="WORKING")
    tg, mails = _captures(monkeypatch)

    assert health.superviser_ponts(sf, _WaPont({"pont2": "FAILED"})) == 1
    assert len(tg) == 1 and "MouvTrack" in tg[0] and "FAILED" in tg[0]
    assert mails == [("mouv@track.bj", mails[0][1])] and "déconnecté" in mails[0][1]
    assert sf().query(models.PontApp).filter_by(session_name="pont2").one().wa_etat == "FAILED"

    # Toujours tombée au passage suivant : pas de nouvelle alerte.
    assert health.superviser_ponts(sf, _WaPont({"pont2": "FAILED"})) == 0
    assert len(tg) == 1 and len(mails) == 1


def test_le_retour_a_la_normale_est_signale_a_l_operateur(monkeypatch):
    sf = _sf()
    _app(sf(), "pont2", nom="MouvTrack", wa_etat="FAILED")
    tg, mails = _captures(monkeypatch)
    health.superviser_ponts(sf, _WaPont({"pont2": "WORKING"}))
    assert len(tg) == 1 and "rétabli" in tg[0]
    assert mails == []


def test_un_etat_inconnu_ne_declenche_rien(monkeypatch):
    """WAHA injoignable n'est pas une panne du développeur : pas d'alerte, et
    l'état connu n'est pas écrasé."""
    sf = _sf()
    _app(sf(), "pont2", wa_etat="WORKING")
    tg, mails = _captures(monkeypatch)
    assert health.superviser_ponts(sf, _WaPont({"pont2": "UNKNOWN"})) == 0
    assert tg == [] and mails == []
    assert sf().query(models.PontApp).filter_by(session_name="pont2").one().wa_etat == "WORKING"


def test_premiere_observation_d_une_session_tombee_d_un_compte_actif_alerte(monkeypatch):
    """Au premier passage après déploiement, l'état antérieur n'est pas connu.
    Un compte actif déjà en panne doit quand même être signalé une fois : c'est
    le cas de `pont2` le jour du déploiement."""
    sf = _sf()
    _app(sf(), "pont2", nom="MouvTrack", wa_etat=None)
    tg, _ = _captures(monkeypatch)
    assert health.superviser_ponts(sf, _WaPont({"pont2": "FAILED"})) == 1
    assert len(tg) == 1


def test_un_compte_non_valide_n_alerte_pas(monkeypatch):
    """Un compte en attente qui n'a jamais scanné son QR n'est pas une panne."""
    sf = _sf()
    s = sf()
    a, _ = _app(s, "pont4", wa_etat=None)
    a.statut = "en_attente"
    s.commit()
    tg, mails = _captures(monkeypatch)
    assert health.superviser_ponts(sf, _WaPont({"pont4": "STOPPED"})) == 0
    assert tg == [] and mails == []
