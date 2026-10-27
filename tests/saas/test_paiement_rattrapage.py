"""Rattrapage des paiements lomi en attente : le filet de sécurité d'un webhook perdu."""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import billing, health, lomi, models, paiement
from saas.app import create_app
from saas.db import Base, make_engine

WHSEC = "whsec_lomi_essai"
CLE = "lomi_sk_test_abc"
MAINTENANT = datetime(2026, 10, 26, 12, 0, 0)
PERIODE = timedelta(days=billing.PERIOD_DAYS)
VIDE = {"actives": 0, "fermes": 0, "gardes": 0, "erreurs": 0}
GARDE = "plus de 24 h"  # marqueur du texte de l'alerte « ligne gardée en attente »


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", CLE)
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", WHSEC)
    monkeypatch.setenv("LOMI_ENV", "sandbox")
    monkeypatch.delenv("LOMI_API_BASE", raising=False)
    monkeypatch.delenv("BILLING_PROVIDER", raising=False)


@pytest.fixture(autouse=True)
def sans_reseau(monkeypatch):
    def interdit(*a, **k):
        raise AssertionError("appel réseau réel interdit en test")

    monkeypatch.setattr(requests, "get", interdit)
    monkeypatch.setattr(requests, "post", interdit)


@pytest.fixture(autouse=True)
def alertes(monkeypatch):
    envoyees = []
    monkeypatch.setattr(paiement.telegram, "envoyer", lambda texte, *a, **k: envoyees.append(texte) or True)
    # Mémoires « une alerte par paiement » : vierges à chaque test (les bases de
    # test réutilisent les mêmes identifiants), l'ordre des tests ne compte pas.
    monkeypatch.setattr(paiement, "_INDETERMINES", set(), raising=False)
    for memoire in ("_GARDES_SIGNALES", "_DERNIERS_ESSAIS", "_ERREURS_CONSECUTIVES",
                    "_ERREURS_SIGNALEES", "_ERREURS_JOURNALISEES", "_AVERTIS", "_NON_CONCLUS",
                    "_CLES_ABSENTES", "_JOURNAUX_LIMITES", "_SIGNALEMENTS_LIGNE", "_SESSIONS_PAYEES_VUES",
                    "_RECAPITULATIFS", "_LIMITE_DEBIT"):
        monkeypatch.setattr(paiement, memoire, {}, raising=False)
    for memoire in ("_ENV_SIGNALES", "_SUCCES_SIGNALES"):
        monkeypatch.setattr(paiement, memoire, set(), raising=False)
    return envoyees


@pytest.fixture
def sf(tmp_path):
    # Base sur fichier : une autre session ne voit que ce qui est réellement validé.
    eng = make_engine(f"sqlite:///{(tmp_path / 'wapy.db').as_posix()}")
    Base.metadata.create_all(eng)
    yield sessionmaker(bind=eng, future=True)
    eng.dispose()


@pytest.fixture
def journal():
    """Journal de `wapy.saas`, capté sur le logger lui-même (propagation coupée par app.py)."""
    lignes = []
    fmt = logging.Formatter("%(levelname)s %(message)s")

    class _H(logging.Handler):
        def emit(self, record):
            lignes.append(fmt.format(record))

    lg = logging.getLogger("wapy.saas")
    h, niveau = _H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    yield lignes
    lg.removeHandler(h)
    lg.setLevel(niveau)


class _Lecteur:
    """Faux `lomi.lire_paiement_verifie` : rend `reponse` (dict, exception ou fonction), note les appels."""

    def __init__(self, reponse=None):
        self.appels = []
        self.reponse = reponse

    def __call__(self, session_id="", tx_id="", **_options):  # `depuis` (3e passe) : ignoré ici
        self.appels.append({"session_id": session_id, "tx_id": tx_id})
        r = self.reponse(session_id=session_id, tx_id=tx_id) if callable(self.reponse) else self.reponse
        if isinstance(r, Exception):
            raise r
        return r


# --- Données ----------------------------------------------------------------

def _etablissement(s, statut="trial", plan="", addons=None, fin=None):
    t = models.Tenant(name="Chez Awa", slug=f"chez-awa-{uuid.uuid4().hex[:6]}")
    s.add(t)
    s.flush()
    s.add(models.Subscription(tenant_id=t.id, plan=plan, addons=list(addons or []),
                              status=statut, current_period_end=fin))
    s.commit()
    return t


def _paiement(s, tenant, age=timedelta(minutes=10), maintenant=MAINTENANT, kind="subscription",
              plan="pro", addons=None, amount=None, status="pending", session_id="auto",
              tx_id=None, provider="lomi", environnement="sandbox"):
    if amount is None:
        amount = billing.price_for(plan, addons) if kind == "subscription" else 5000
    if session_id == "auto":
        session_id = f"cs_{uuid.uuid4().hex[:10]}"
    p = models.Payment(tenant_id=tenant.id, provider=provider, kind=kind, plan=plan,
                       addons=list(addons or []), amount=amount, currency="XOF", status=status,
                       wapy_ref=uuid.uuid4().hex, provider_session_id=session_id,
                       provider_tx_id=tx_id, created_at=maintenant - age, environnement=environnement)
    s.add(p)
    s.commit()
    return p


def _lecture(p, **k):
    # Transaction relue (I2) : rattachée à la ligne par sa métadonnée `wapy_ref` ;
    # elle ne porte pas de session sauf mention contraire.
    lu = {"statut": "completed", "montant": p.amount, "devise": "XOF", "ref": p.wapy_ref,
          "tx_id": "tx_1", "source": "transaction"}
    lu.update(k)
    return lu


def _en_base(sf, p):
    v = sf()
    try:
        pay = v.get(models.Payment, p.id)
        sub = v.get(models.Subscription, p.tenant_id)
        return pay.status, pay.provider_tx_id, sub.status, sub.current_period_end
    finally:
        v.close()


# --- Activation et fermeture --------------------------------------------------

def test_rattrapage_active_un_paiement_perdu(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, addons=["voice"], plan="pro")
    lire = _Lecteur(_lecture(p, tx_id="tx_9"))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1)
    # Relu par la session de la ligne (issue de NOTRE création), comme le webhook.
    assert lire.appels == [{"session_id": p.provider_session_id, "tx_id": ""}]
    assert _en_base(sf, p) == ("completed", "tx_9", "active", MAINTENANT + PERIODE)
    v = sf()
    sub = v.get(models.Subscription, t.id)
    assert (sub.plan, sub.addons) == ("pro", ["voice"])
    assert alertes == []


def test_rattrapage_relit_par_session_sinon_par_transaction(sf):
    s = sf()
    t = _etablissement(s)
    p1 = _paiement(s, t, session_id="cs_A", tx_id="tx_A", age=timedelta(minutes=30))
    p2 = _paiement(s, t, session_id=None, tx_id="tx_B", age=timedelta(minutes=20))
    lire = _Lecteur(lambda session_id, tx_id: {"statut": "pending"})
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
    # I2 : la transaction connue de la ligne est passée, la session à défaut.
    assert lire.appels == [{"session_id": "cs_A", "tx_id": "tx_A"}, {"session_id": "", "tx_id": "tx_B"}]
    assert _en_base(sf, p1)[0] == _en_base(sf, p2)[0] == "pending"


def test_rattrapage_ignore_les_paiements_recents(sf):
    s = sf()
    t = _etablissement(s)
    recent = _paiement(s, t, age=timedelta(minutes=4))
    lire = _Lecteur(_lecture(recent))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
    assert lire.appels == []
    assert _en_base(sf, recent)[0] == "pending"
    # Cinq minutes pile : la ligne est relue.
    limite = _paiement(s, t, age=timedelta(minutes=5))
    lire.reponse = _lecture(limite)
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1)
    assert [a["session_id"] for a in lire.appels] == [limite.provider_session_id]


def test_rattrapage_ignore_geniuspay_et_les_lignes_tranchees(sf):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, provider="geniuspay", age=timedelta(hours=2))
    for statut in ("completed", "failed", "expired", "refunded", "anomalie", "deja_inclus"):
        _paiement(s, t, status=statut, age=timedelta(hours=30))
    lire = _Lecteur(AssertionError("aucune relecture attendue"))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
    assert lire.appels == []
    v = sf()
    assert v.query(models.Payment).filter_by(provider="geniuspay").one().status == "pending"


@pytest.mark.parametrize("statut, alerte", [("failed", 0), ("expired", 0), ("refunded", 1)])
def test_rattrapage_ferme_un_expire(sf, alertes, statut, alerte):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lire = _Lecteur(_lecture(p, statut=statut))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[:3] == (statut, None, "trial")
    assert len(alertes) == alerte


def test_rattrapage_lecture_non_conforme_ferme_la_ligne(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=MAINTENANT + timedelta(days=9))
    anomalie = _paiement(s, t, age=timedelta(minutes=30))
    incluse = _paiement(s, t, kind="addon", plan="", addons=["voice"], age=timedelta(minutes=20))
    lire = _Lecteur(lambda session_id, tx_id: (
        _lecture(anomalie, montant=1) if session_id == anomalie.provider_session_id
        else _lecture(incluse, tx_id="tx_inc")))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, fermes=2)
    assert _en_base(sf, anomalie)[0] == "anomalie"
    assert _en_base(sf, incluse)[0] == "deja_inclus"
    assert len(alertes) == 2


@pytest.mark.parametrize("lecture_k, alerte", [
    ({"statut": "pending"}, 0), ({"statut": "held"}, 0), ({"statut": "inconnu"}, 0),
    ({"ref": ""}, 1),  # relecture incomplète : une alerte par paiement (traiter_lecture)
])
def test_rattrapage_laisse_en_attente_avant_24h(sf, alertes, lecture_k, alerte):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=23, minutes=49))
    lire = _Lecteur(_lecture(p, **lecture_k))
    for i in range(3):  # une relecture toutes les 5 minutes entre 1 h et 24 h
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=5 * i), lecteur=lire) == VIDE
        assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    assert len(lire.appels) == 3
    assert len(alertes) == alerte and not any(GARDE in a for a in alertes)


# --- Au-delà de 24 h -----------------------------------------------------------

@pytest.mark.parametrize("statut_lu, statut_final", [
    ("pending", "expired"),   # « open » et « processing » sont lus « pending » par lomi.py
    ("expired", "expired"),
    ("failed", "failed"),
])
def test_rattrapage_apres_24h_expire_la_ligne(sf, alertes, statut_lu, statut_final):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=24))
    lire = _Lecteur(_lecture(p, statut=statut_lu))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[:3] == (statut_final, None, "trial")
    assert alertes == []
    # Ligne fermée : plus jamais relue.
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
    assert len(lire.appels) == 1


def test_rattrapage_apres_24h_un_paiement_paye_est_encore_active(sf):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(days=3))
    lire = _Lecteur(_lecture(p))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:3] == ("completed", "tx_1", "active")


@pytest.mark.parametrize("lecture_k", [{"ref": ""}, {"montant": 0}, {"statut": "inconnu"}, {"statut": "held"}])
def test_rattrapage_ligne_illisible_jamais_expiree_et_alerte_une_fois_par_jour(sf, alertes, lecture_k):
    """Payé peut-être, mais illisible : la ligne n'est jamais cachée par une
    expiration. Elle reste en attente, est comptée « gardée », l'opérateur est
    prévenu au plus une fois par jour."""
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur(_lecture(p, **lecture_k))
    for minutes in (0, 60, 120, 600):  # même journée, une relecture par heure au-delà de 24 h
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes),
                                  lecteur=lire) == dict(VIDE, gardes=1)
        assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    gardees = [a for a in alertes if GARDE in a]
    assert len(gardees) == 1
    assert "Chez Awa" in gardees[0] and p.wapy_ref in gardees[0] and "None" not in gardees[0]
    # Le lendemain : une nouvelle alerte, la ligne reste gardée.
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1), lecteur=lire) == dict(VIDE, gardes=1)
    assert len([a for a in alertes if GARDE in a]) == 2
    # Relecture enfin claire : le paiement est activé.
    lire.reponse = _lecture(p)
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1, hours=1),
                              lecteur=lire) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:3] == ("completed", "tx_1", "active")


def test_rattrapage_ligne_sans_identifiant(sf):
    s = sf()
    t = _etablissement(s)
    jeune = _paiement(s, t, session_id=None, age=timedelta(hours=2))
    vieille = _paiement(s, t, session_id=None, age=timedelta(hours=24, minutes=1))
    lire = _Lecteur(AssertionError("rien à relire"))
    # Rien à relire : la jeune attend (création peut-être en cours), la vieille expire.
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, fermes=1)
    assert lire.appels == []
    assert _en_base(sf, jeune)[0] == "pending"
    assert _en_base(sf, vieille)[0] == "expired"


# --- Échec fermé, erreurs, limite ------------------------------------------------

def _non_configure(monkeypatch, reglage):
    if reglage == "cle_absente":
        monkeypatch.delenv("LOMI_SECRET_KEY")
    elif reglage == "secret_absent":
        monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")


@pytest.mark.parametrize("reglage", ["cle_absente", "secret_absent", "cle_live_en_sandbox"])
def test_rattrapage_lomi_non_configure_rend_zero_sans_appel(sf, monkeypatch, journal, alertes, reglage):
    # I3 : la base est consultée (des paiements lomi attendent-ils ?), lomi jamais.
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, provider="geniuspay")
    _paiement(s, t, status="completed")
    _non_configure(monkeypatch, reglage)
    lire = _Lecteur(AssertionError("aucune relecture attendue"))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
    assert lire.appels == [] and journal == [] and alertes == []


@pytest.mark.parametrize("reglage", ["cle_absente", "secret_absent", "cle_live_en_sandbox"])
def test_rattrapage_cles_absentes_avec_paiements_lomi_en_attente_alerte_une_fois_par_jour(
        sf, monkeypatch, journal, alertes, reglage):
    s = sf()
    t = _etablissement(s)
    for _ in range(2):
        _paiement(s, t)
    _non_configure(monkeypatch, reglage)
    lire = _Lecteur(AssertionError("aucune relecture attendue"))
    for minutes in (0, 2, 30):
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes), lecteur=lire) == VIDE
    assert lire.appels == []
    assert len(alertes) == 1 and "2 paiement(s) lomi en attente" in alertes[0]
    erreurs = [ligne for ligne in journal if ligne.startswith("ERROR") and "lomi" in ligne]
    assert len(erreurs) == 1  # au plus une fois par heure
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=61), lecteur=lire)
    assert len([ligne for ligne in journal if ligne.startswith("ERROR") and "lomi" in ligne]) == 2
    assert len(alertes) == 1
    paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1), lecteur=lire)
    assert len(alertes) == 2
    for texte in alertes + journal:
        assert CLE not in texte and WHSEC not in texte


def test_rattrapage_survit_a_une_lecture_en_erreur(sf, alertes, journal):
    s = sf()
    t = _etablissement(s)
    en_panne = _paiement(s, t, age=timedelta(minutes=50))
    plantage = _paiement(s, t, age=timedelta(minutes=40))
    non_conforme = _paiement(s, t, age=timedelta(minutes=30))
    paye = _paiement(s, t, age=timedelta(minutes=20))
    reponses = {
        en_panne.provider_session_id: lomi.LomiError("lomi a répondu HTTP 503"),
        plantage.provider_session_id: RuntimeError(f"boum {CLE}"),
        non_conforme.provider_session_id: _lecture(non_conforme, montant=1),
        paye.provider_session_id: _lecture(paye, tx_id="tx_ok"),
    }
    lire = _Lecteur(lambda session_id, tx_id: reponses[session_id])
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1, fermes=1, erreurs=2)
    assert len(lire.appels) == 4
    assert _en_base(sf, en_panne)[0] == _en_base(sf, plantage)[0] == "pending"
    assert _en_base(sf, non_conforme)[0] == "anomalie"
    assert _en_base(sf, paye)[:2] == ("completed", "tx_ok")
    assert len(alertes) == 1 and "anomalie" in alertes[0]  # l'alerte d'une ligne suivante part bien
    erreurs = [ligne for ligne in journal if ligne.startswith("ERROR")]
    assert len(erreurs) == 2 and all("Rattrapage" in ligne for ligne in erreurs)
    for ligne in journal:
        assert CLE not in ligne and WHSEC not in ligne
    # Un seul bilan INFO pour le cycle.
    assert len([ligne for ligne in journal if ligne.startswith("INFO Rattrapage")]) == 1


def test_rattrapage_sans_rien_a_faire_ne_journalise_rien(sf, journal):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(minutes=1))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur()) == VIDE
    assert journal == []


def test_rattrapage_base_indisponible_ne_leve_pas(journal):
    def usine():
        raise RuntimeError("base indisponible")

    assert paiement.rattraper(usine, now=MAINTENANT, lecteur=_Lecteur()) == dict(VIDE, erreurs=1)
    assert any(ligne.startswith("ERROR") and "Rattrapage" in ligne for ligne in journal)


def test_rattrapage_alerte_durable_envoyee_meme_si_le_commit_echoue(sf, alertes):
    s = sf()
    t = _etablissement(s)
    incomplete = _paiement(s, t, age=timedelta(minutes=30))
    non_conforme = _paiement(s, t, age=timedelta(minutes=20))

    def usine():
        session = sf()

        def commit_en_panne():
            raise RuntimeError("base indisponible")

        session.commit = commit_en_panne
        return session

    lire = _Lecteur(lambda session_id, tx_id: (
        _lecture(incomplete, ref="") if session_id == incomplete.provider_session_id
        else _lecture(non_conforme, montant=1)))
    assert paiement.rattraper(usine, now=MAINTENANT, lecteur=lire) == dict(VIDE, erreurs=2)
    # La relecture incomplète (fait observé chez lomi) est signalée malgré l'annulation ;
    # l'anomalie, jamais validée, ne l'est pas.
    assert len(alertes) == 1 and "relecture incomplète" in alertes[0]
    assert _en_base(sf, incomplete)[0] == _en_base(sf, non_conforme)[0] == "pending"


def test_rattrapage_respecte_la_limite(sf):
    s = sf()
    t = _etablissement(s)
    # Créées dans le désordre : le rattrapage prend les plus anciennes d'abord.
    lignes = [_paiement(s, t, age=timedelta(minutes=10 + i)) for i in (3, 0, 4, 1, 2)]
    lignes += [_paiement(s, t, age=timedelta(minutes=20 + i)) for i in range(20)]
    par_age = sorted(lignes, key=lambda p: p.created_at)
    lire = _Lecteur(lambda session_id, tx_id: {"statut": "pending"})
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    assert [a["session_id"] for a in lire.appels] == [p.provider_session_id for p in par_age[:20]]
    # Cycle suivant (moins d'une heure : relues à chaque cycle) : celles jamais
    # tentées passent d'abord, puis la plus anciennement tentée.
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), limite=3, lecteur=lire)
    assert [a["session_id"] for a in lire.appels] == [p.provider_session_id for p in par_age[20:23]]
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=4), limite=4, lecteur=lire)
    assert [a["session_id"] for a in lire.appels] == [
        p.provider_session_id for p in par_age[23:25] + par_age[0:2]]


def test_rattrapage_alertes_seulement_apres_commit(sf, monkeypatch):
    s = sf()
    t = _etablissement(s)
    illisible = _paiement(s, t, age=timedelta(hours=30))
    non_conforme = _paiement(s, t, age=timedelta(minutes=40))
    rembourse = _paiement(s, t, age=timedelta(minutes=30))
    lignes = (illisible, non_conforme, rembourse)
    vus = []

    def envoyer(texte, *a, **k):
        autre = sf()
        vus.append((texte, [autre.get(models.Payment, p.id).status for p in lignes]))
        autre.close()
        return True

    monkeypatch.setattr(paiement.telegram, "envoyer", envoyer)
    reponses = {
        illisible.provider_session_id: _lecture(illisible, statut="inconnu"),
        non_conforme.provider_session_id: _lecture(non_conforme, devise="EUR"),
        rembourse.provider_session_id: _lecture(rembourse, statut="refunded"),
    }
    lire = _Lecteur(lambda session_id, tx_id: reponses[session_id])
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, fermes=2, gardes=1)
    # Chaque ligne est validée, PUIS signalée, avant la suivante (la plus ancienne d'abord).
    assert [etats for _texte, etats in vus] == [
        ["pending", "pending", "pending"],
        ["pending", "anomalie", "pending"],
        ["pending", "anomalie", "refunded"],
    ]
    assert GARDE in vus[0][0] and "anomalie" in vus[1][0] and "remboursé" in vus[2][0]


# --- Idempotence : webhook et rattrapage ---------------------------------------

def _webhook(client, p, event_id="evt_1"):
    """Livraison signée de PAYMENT_SUCCEEDED pour la ligne `p`."""
    env = {"id": event_id, "event": "PAYMENT_SUCCEEDED",
           "timestamp": datetime.now(timezone.utc).isoformat(),
           "data": {"transaction_id": "tx_1", "checkout_session_id": p.provider_session_id,
                    "metadata": {"wapy_ref": p.wapy_ref}}}
    corps = json.dumps(env, separators=(",", ":")).encode()
    return client.post("/webhook/lomi", content=corps, headers={
        "Content-Type": "application/json",
        "X-Lomi-Signature": hmac.new(WHSEC.encode(), corps, hashlib.sha256).hexdigest(),
        "X-Lomi-Timestamp": datetime.now(timezone.utc).isoformat()})


def _abonne(sf):
    """Abonnement actif à échéance future : une seconde activation se verrait (+2 périodes)."""
    maintenant = datetime.utcnow()
    s = sf()
    fin = maintenant + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, maintenant=maintenant)
    s.refresh(p)
    s.expunge(p)  # copie chargée et détachée : lisible après la fermeture de `s`
    s.close()
    return maintenant, fin, p


@pytest.fixture(params=[False, True], ids=["sqlite", "chemin_postgresql"])
def chemin(request, monkeypatch):
    """Les deux chemins de `traiter_lecture` : sans verrou, et relecture sous verrou."""
    if request.param:
        monkeypatch.setattr(paiement, "_postgresql", lambda s: True)
    return request.param


def test_rattrapage_et_webhook_croises_activent_une_fois(sf, monkeypatch, chemin):
    maintenant, fin, p = _abonne(sf)
    monkeypatch.setattr(lomi, "lire_paiement_verifie", _Lecteur(_lecture(p)))
    client = TestClient(create_app(session_factory=sf))
    # Webhook traité d'abord, puis rattrapage : la ligne n'est plus en attente.
    assert _webhook(client, p).status_code == 200
    lire = _Lecteur(_lecture(p))
    assert paiement.rattraper(sf, now=maintenant, lecteur=lire) == VIDE
    assert lire.appels == []
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)


def test_webhook_pendant_la_relecture_du_rattrapage_active_une_fois(sf, monkeypatch, chemin):
    maintenant, fin, p = _abonne(sf)
    monkeypatch.setattr(lomi, "lire_paiement_verifie", _Lecteur(_lecture(p)))
    client = TestClient(create_app(session_factory=sf))
    codes = []

    def lecture_croisee(session_id, tx_id):
        codes.append(_webhook(client, p).status_code)  # le webhook arrive et active
        return _lecture(p)

    assert paiement.rattraper(sf, now=maintenant, lecteur=_Lecteur(lecture_croisee)) == VIDE
    assert codes == [200]
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)


def test_rattrapage_deux_fois_active_une_fois(sf):
    maintenant, fin, p = _abonne(sf)
    lire = _Lecteur(_lecture(p))
    assert paiement.rattraper(sf, now=maintenant, lecteur=lire) == dict(VIDE, actives=1)
    assert paiement.rattraper(sf, now=maintenant + timedelta(minutes=2), lecteur=lire) == VIDE
    assert len(lire.appels) == 1
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)


def test_deux_rattrapages_concurrents_activent_une_fois(sf, chemin):
    maintenant, fin, p = _abonne(sf)
    bilans = []

    def lecture_croisee(session_id, tx_id):
        # Un second rattrapage passe pendant la relecture du premier.
        bilans.append(paiement.rattraper(sf, now=maintenant, lecteur=_Lecteur(_lecture(p))))
        return _lecture(p)

    assert paiement.rattraper(sf, now=maintenant, lecteur=_Lecteur(lecture_croisee)) == VIDE
    assert bilans == [dict(VIDE, actives=1)]
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)


# --- Boucle de supervision -------------------------------------------------------

class _Arret(Exception):
    pass


def test_boucle_de_supervision_appelle_le_rattrapage(monkeypatch):
    from saas import relance

    appels = []

    def note(nom):
        return lambda *a, **k: appels.append((nom, a))

    monkeypatch.setattr(health, "check_once", note("check_once"))
    monkeypatch.setattr(health, "enforce_subscriptions", note("enforce_subscriptions"))
    monkeypatch.setattr(health, "send_booking_reminders", note("send_booking_reminders"))
    monkeypatch.setattr(health, "entretien_si_du", note("entretien_si_du"))
    monkeypatch.setattr(relance, "cycle", note("relance"))
    monkeypatch.setattr(paiement, "rattraper", note("rattraper"))
    vraie_pause = asyncio.sleep

    async def pause(delai, *a, **k):
        if delai == 999:
            raise _Arret()  # un seul tour de boucle
        return await vraie_pause(delai, *a, **k)

    monkeypatch.setattr(asyncio, "sleep", pause)
    usine = object()
    with pytest.raises(_Arret):
        asyncio.run(health.run_health_loop(usine, object(), interval=999))
    noms = [nom for nom, _a in appels]
    assert ("rattraper", (usine,)) in appels
    # Avant l'expiration des abonnements : un renouvellement payé dont le webhook
    # s'est perdu ne suspend pas le client.
    assert noms.index("rattraper") < noms.index("enforce_subscriptions")


# --- Rotation : pas de famine (I1) ------------------------------------------------

def _par_session(reponses, defaut=None):
    """Lecteur qui répond selon la session relue (`defaut` pour les autres)."""
    return _Lecteur(lambda session_id, tx_id: reponses.get(session_id, defaut))


def _lues(lire, lignes):
    sessions = {a["session_id"] for a in lire.appels}
    return [p for p in lignes if p.provider_session_id in sessions]


def test_un_webhook_perdu_recent_passe_malgre_les_lignes_bloquees(sf):
    s = sf()
    t = _etablissement(s)
    bloquees = [_paiement(s, t, age=timedelta(hours=30, minutes=i)) for i in range(25)]
    perdu = _paiement(s, t, age=timedelta(minutes=10))
    lire = _par_session({perdu.provider_session_id: _lecture(perdu)}, defaut={"statut": "inconnu"})
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1, gardes=19)
    assert len(lire.appels) == 20
    assert _en_base(sf, perdu)[:3] == ("completed", "tx_1", "active")
    assert len(_lues(lire, bloquees)) == 19


def test_les_lignes_bloquees_ne_sont_pas_relues_a_chaque_cycle(sf):
    s = sf()
    t = _etablissement(s)
    bloquees = [_paiement(s, t, age=timedelta(hours=30, minutes=i)) for i in range(25)]
    lire = _Lecteur({"statut": "inconnu"})
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    premieres = _lues(lire, bloquees)
    assert len(premieres) == 20  # sans ligne récente, les anciennes ont toutes les places
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire)
    assert sorted(p.id for p in _lues(lire, bloquees)) == sorted(
        p.id for p in bloquees if p not in premieres)  # les 5 jamais tentées
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=4), lecteur=lire)
    assert lire.appels == []  # au-delà de 24 h : une relecture par heure au plus
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=60), lecteur=lire)
    assert sorted(p.id for p in _lues(lire, bloquees)) == sorted(p.id for p in premieres)


def test_delai_entre_deux_relectures_selon_l_age(sf):
    s = sf()
    t = _etablissement(s)
    moins_d_une_heure = _paiement(s, t, age=timedelta(minutes=20))
    deux_heures = _paiement(s, t, age=timedelta(hours=2))
    lire = _Lecteur({"statut": "pending"})
    lus = []
    for minutes in (0, 2, 5):
        lire.appels.clear()
        paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes), lecteur=lire)
        lus.append([p.id for p in _lues(lire, [moins_d_une_heure, deux_heures])])
    assert lus == [[moins_d_une_heure.id, deux_heures.id],
                   [moins_d_une_heure.id],                    # à chaque cycle
                   [moins_d_une_heure.id, deux_heures.id]]    # toutes les 5 minutes


def test_des_places_reservees_aux_lignes_de_plus_de_24h(sf):
    s = sf()
    t = _etablissement(s)
    recentes = [_paiement(s, t, age=timedelta(minutes=10 + i)) for i in range(30)]
    anciennes = [_paiement(s, t, age=timedelta(hours=30, minutes=i)) for i in range(10)]
    lire = _Lecteur({"statut": "inconnu"})
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    assert len(lire.appels) == 20
    assert len(_lues(lire, anciennes)) == 5 and len(_lues(lire, recentes)) == 15
    # Places réservées inutilisées : rendues aux autres (test_rattrapage_respecte_la_limite,
    # 25 lignes récentes, 20 lues) ; sans ligne récente, les anciennes prennent tout
    # (test_les_lignes_bloquees_ne_sont_pas_relues_a_chaque_cycle).


def test_budget_de_temps_reporte_le_reste_au_cycle_suivant(sf, journal):
    s = sf()
    t = _etablissement(s)
    lignes = [_paiement(s, t, age=timedelta(minutes=10 + i)) for i in range(5)]
    par_age = sorted(lignes, key=lambda p: p.created_at)
    horloge = [0.0]

    def lent(session_id, tx_id):
        horloge[0] += 11  # chaque relecture coûte 11 s
        return {"statut": "pending"}

    lire = _Lecteur(lent)
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire, horloge=lambda: horloge[0])
    assert [a["session_id"] for a in lire.appels] == [p.provider_session_id for p in par_age[:3]]
    assert any(ligne.startswith("WARNING Rattrapage") and "2 paiement(s) reporté(s)" in ligne
               for ligne in journal)
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire, horloge=lambda: horloge[0])
    # Les deux reportées passent d'abord.
    assert [a["session_id"] for a in lire.appels][:2] == [p.provider_session_id for p in par_age[3:5]]


# --- Erreurs persistantes : escalade (I2) -------------------------------------------

IMPOSSIBLE = "rattrapage lomi impossible"  # marqueur de l'alerte d'erreurs persistantes


def test_erreurs_persistantes_alertent_une_fois_par_jour_quel_que_soit_l_age(sf, alertes, journal):
    s = sf()
    t = _etablissement(s)
    vieille = _paiement(s, t, age=timedelta(hours=25))
    secrete = _paiement(s, t, age=timedelta(hours=26))
    jeune = _paiement(s, t, age=timedelta(hours=2))
    lire = _par_session({secrete.provider_session_id: RuntimeError(f"boum {CLE} {WHSEC}")},
                        defaut=lomi.LomiError("lomi a répondu HTTP 404"))

    def cycle(minutes):
        return paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes), lecteur=lire)

    assert cycle(0) == dict(VIDE, erreurs=3)
    assert cycle(60) == dict(VIDE, erreurs=3)
    assert [a for a in alertes if IMPOSSIBLE in a] == []
    assert cycle(120) == dict(VIDE, erreurs=3)  # troisième erreur de suite
    impossibles = [a for a in alertes if IMPOSSIBLE in a]
    assert len(impossibles) == 3  # I1 : la jeune aussi, l'âge n'est plus exigé
    assert any(f"n°{vieille.id}" in a and "HTTP 404" in a for a in impossibles)
    assert any(f"n°{secrete.id}" in a and "RuntimeError" in a for a in impossibles)
    assert any(f"n°{jeune.id}" in a for a in impossibles)
    cycle(180)
    cycle(600)
    assert len([a for a in alertes if IMPOSSIBLE in a]) == 3  # une fois par jour
    cycle(24 * 60)  # le lendemain, de nouveau
    for p in (vieille, secrete, jeune):
        assert len([a for a in alertes if IMPOSSIBLE in a and f"n°{p.id} (" in a]) == 2
    for texte in alertes + journal:
        assert CLE not in texte and WHSEC not in texte
    # ERROR une fois par ligne et par jour, WARNING ensuite.
    pour = [ligne for ligne in journal if f"paiement {vieille.id} " in ligne and "Rattrapage" in ligne]
    assert [ligne.split()[0] for ligne in pour] == ["ERROR", "WARNING", "WARNING", "WARNING", "WARNING", "ERROR"]
    assert all(_en_base(sf, p)[0] == "pending" for p in (vieille, secrete, jeune))


def test_une_lecture_reussie_remet_le_compteur_d_erreurs_a_zero(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur(lomi.LomiError("lomi injoignable (Timeout)"))
    for heure, reponse in enumerate([lire.reponse, lire.reponse, {"statut": "inconnu"},
                                     lire.reponse, lire.reponse]):
        lire.reponse = reponse
        paiement.rattraper(sf, now=MAINTENANT + timedelta(hours=heure), lecteur=lire)
    assert [a for a in alertes if IMPOSSIBLE in a] == []  # jamais 3 erreurs de suite
    assert len(lire.appels) == 5


def test_conflit_d_unicite_alerte_immediatement_une_fois(sf, alertes, journal):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, status="completed", tx_id="tx_dup", age=timedelta(hours=3))
    conflit = _paiement(s, t, age=timedelta(minutes=30))
    suivant = _paiement(s, t, age=timedelta(minutes=20))
    lire = _par_session({conflit.provider_session_id: _lecture(conflit, tx_id="tx_dup"),
                         suivant.provider_session_id: _lecture(suivant, tx_id="tx_suivant")})
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1, erreurs=1)
    impossibles = [a for a in alertes if IMPOSSIBLE in a]
    assert len(impossibles) == 1 and f"n°{conflit.id}" in impossibles[0]
    assert "IntegrityError" in impossibles[0]
    assert _en_base(sf, conflit)[:2] == ("pending", None)  # rien d'enregistré pour la ligne en conflit
    assert _en_base(sf, suivant)[0] == "completed"  # le cycle continue
    # Même conflit au cycle suivant : pas de seconde alerte dans la journée.
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire) == dict(VIDE, erreurs=1)
    assert len([a for a in alertes if IMPOSSIBLE in a]) == 1
    for texte in alertes + journal:
        assert CLE not in texte and WHSEC not in texte


# --- Statut changé pendant la relecture (M3) -------------------------------------------

def test_statut_change_pendant_la_relecture_n_est_pas_ecrase(sf, chemin):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)

    def lecture_croisee(session_id, tx_id):
        autre = sf()
        autre.get(models.Payment, p.id).status = "refunded"  # remboursé entre-temps
        autre.commit()
        autre.close()
        return _lecture(p)

    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(lecture_croisee)) == VIDE
    assert _en_base(sf, p)[:3] == ("refunded", None, "trial")


def test_traiter_lecture_exiger_pending_relu_sous_verrou(sf, monkeypatch):
    monkeypatch.setattr(paiement, "_postgresql", lambda s: True)  # relecture sous verrou
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    assert p.status == "pending"  # copie en mémoire, bientôt périmée
    autre = sf()
    autre.get(models.Payment, p.id).status = "refunded"
    autre.commit()
    autre.close()
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT, exiger_pending=True) == "deja_traite"
    s.commit()
    assert _en_base(sf, p)[:3] == ("refunded", None, "trial")


# --- Marqueurs posés après la mise en file, alertes durables seulement (M4, M5) -----

def test_marqueur_du_jour_pose_seulement_apres_la_mise_en_file(sf, alertes, monkeypatch):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur({"statut": "inconnu"})
    vrai = paiement._signaler
    pannes = [1]

    def signaler(*a, **k):
        if pannes:
            pannes.pop()
            raise RuntimeError("base indisponible")
        return vrai(*a, **k)

    monkeypatch.setattr(paiement, "_signaler", signaler)
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, erreurs=1)
    assert [a for a in alertes if GARDE in a] == []
    # Même journée : l'alerte qui n'a pas pu partir part au cycle suivant.
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(hours=1), lecteur=lire) == dict(VIDE, gardes=1)
    assert len([a for a in alertes if GARDE in a]) == 1


def test_echec_n_envoie_que_les_alertes_durables_meme_si_le_rollback_echoue(sf, alertes):
    s = sf()
    t = _etablissement(s)
    incomplete = _paiement(s, t, age=timedelta(minutes=30))
    non_conforme = _paiement(s, t, age=timedelta(minutes=20))

    def usine():
        session = sf()

        def rollback_en_panne():
            raise RuntimeError("connexion perdue")

        def commit_en_panne():
            # La connexion tombe : le rollback échoue aussi, l'écouteur ne vide donc rien.
            session.rollback = rollback_en_panne
            raise RuntimeError("connexion perdue")

        session.commit = commit_en_panne
        return session

    lire = _par_session({incomplete.provider_session_id: _lecture(incomplete, ref=""),
                         non_conforme.provider_session_id: _lecture(non_conforme, montant=1)})
    assert paiement.rattraper(usine, now=MAINTENANT, lecteur=lire) == dict(VIDE, erreurs=2)
    assert len(alertes) == 1 and "relecture incomplète" in alertes[0]


# --- Journaux (M6, M8) --------------------------------------------------------------

@pytest.mark.parametrize("lecture_k, motif", [
    ({"statut": "held"}, "aucune activation"), ({"ref": ""}, "relecture lomi incomplète")])
def test_avertissement_d_une_ligne_gardee_une_fois_par_jour(sf, journal, lecture_k, motif):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur(_lecture(p, **lecture_k))
    for minutes in (0, 60, 120):
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes), lecteur=lire) == dict(VIDE, gardes=1)
    assert len([ligne for ligne in journal if ligne.startswith("WARNING") and motif in ligne]) == 1
    paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1), lecteur=lire)
    assert len([ligne for ligne in journal if ligne.startswith("WARNING") and motif in ligne]) == 2
    # Bilan INFO seulement quand une ligne est activée ou fermée.
    assert not any(ligne.startswith("INFO Rattrapage") for ligne in journal)


def test_ligne_expiree_a_24h_journalisee(sf, journal):
    s = sf()
    t = _etablissement(s)
    lue = _paiement(s, t, age=timedelta(hours=25))
    sans_id = _paiement(s, t, session_id=None, age=timedelta(hours=26))
    paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur({"statut": "pending"}))
    for p in (lue, sans_id):
        lignes = [ligne for ligne in journal if ligne.startswith(f"INFO Paiement {p.id} expiré")]
        assert len(lignes) == 1 and p.wapy_ref not in lignes[0]
    assert len([ligne for ligne in journal if ligne.startswith("INFO Rattrapage")]) == 1


# --- Cas limites (M9) -----------------------------------------------------------------

@pytest.mark.parametrize("age", [timedelta(minutes=10), timedelta(hours=25)])
@pytest.mark.parametrize("statut", ["completed", "pending", "inconnu"])
def test_ligne_verrouillee_ailleurs_ni_comptee_ni_changee(sf, alertes, monkeypatch, age, statut):
    monkeypatch.setattr(paiement, "_verrouiller", lambda s, payment: None)  # SKIP LOCKED : rien
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=age)
    sans_id = _paiement(s, t, session_id=None, age=age)
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(_lecture(p, statut=statut))) == VIDE
    assert _en_base(sf, p)[:3] == _en_base(sf, sans_id)[:3] == ("pending", None, "trial")
    assert alertes == []


def test_rattrapage_puis_webhook_repond_200_sans_rien_reappliquer(sf, monkeypatch):
    maintenant, fin, p = _abonne(sf)
    assert paiement.rattraper(sf, now=maintenant, lecteur=_Lecteur(_lecture(p))) == dict(VIDE, actives=1)
    lire_webhook = _Lecteur(_lecture(p))
    monkeypatch.setattr(lomi, "lire_paiement_verifie", lire_webhook)
    client = TestClient(create_app(session_factory=sf))
    r = _webhook(client, p)
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lire_webhook.appels == []  # ligne déjà tranchée : ni relecture ni application
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)
    v = sf()
    assert v.get(models.WebhookEvent, "evt_1") is not None


def test_memoires_du_rattrapage_oublient_les_lignes_fermees(sf):
    s = sf()
    t = _etablissement(s)
    fermee = _paiement(s, t)
    gardee = _paiement(s, t, age=timedelta(hours=25))
    lire = _par_session({fermee.provider_session_id: _lecture(fermee)}, defaut={"statut": "inconnu"})
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    assert set(paiement._DERNIERS_ESSAIS) == {fermee.id, gardee.id}
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire)
    # La ligne activée n'est plus candidate : ses mémoires sont oubliées, pas celles de la gardée.
    assert set(paiement._DERNIERS_ESSAIS) == {gardee.id}
    assert set(paiement._GARDES_SIGNALES) == {gardee.id}


# --- Échec après une lecture réussie, transaction hors format, fenêtre récente --------

def _usine_en_panne(sf, panne):
    """Sessions dont le commit lève OperationalError tant que `panne[0]` est vrai."""
    from sqlalchemy.exc import OperationalError

    def usine():
        session = sf()
        if panne[0]:
            def commit_en_panne():
                raise OperationalError("COMMIT", {}, Exception("base indisponible"))

            session.commit = commit_en_panne
        return session

    return usine


def test_echec_apres_une_lecture_reussie_compte_et_escalade(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur(_lecture(p))
    panne = [True]
    usine = _usine_en_panne(sf, panne)
    for heure in range(3):  # la relecture réussit, le commit échoue
        assert paiement.rattraper(usine, now=MAINTENANT + timedelta(hours=heure), lecteur=lire) == dict(VIDE, erreurs=1)
        assert paiement._ERREURS_CONSECUTIVES[p.id] == heure + 1  # jamais remis à zéro par la relecture
    impossibles = [a for a in alertes if IMPOSSIBLE in a]
    assert len(impossibles) == 1 and "OperationalError" in impossibles[0] and f"n°{p.id} (" in impossibles[0]
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    # Commit enfin réussi : activation, compteur remis à zéro, pas de nouvelle alerte.
    panne[0] = False
    assert paiement.rattraper(usine, now=MAINTENANT + timedelta(hours=3), lecteur=lire) == dict(VIDE, actives=1)
    assert p.id not in paiement._ERREURS_CONSECUTIVES
    assert len([a for a in alertes if IMPOSSIBLE in a]) == 1


def test_un_commit_reussi_remet_le_compteur_a_zero(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur({"statut": "inconnu"})  # ligne gardée : elle reste en attente
    panne = [True]
    usine = _usine_en_panne(sf, panne)
    for heure, en_panne in enumerate([True, True, False, True, True]):
        panne[0] = en_panne
        paiement.rattraper(usine, now=MAINTENANT + timedelta(hours=heure), lecteur=lire)
    assert paiement._ERREURS_CONSECUTIVES[p.id] == 2
    assert [a for a in alertes if IMPOSSIBLE in a] == []  # jamais 3 échecs de suite


@pytest.mark.parametrize("tx", ["t" * 121, "t" * 200, "tx 1", "tx_1\n", "tx/1"])
def test_transaction_relue_hors_format_jamais_enregistree(sf, journal, tx):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lire = _Lecteur(_lecture(p, tx_id=tx))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:3] == ("completed", None, "active")  # activé quand même
    avertis = [ligne for ligne in journal if ligne.startswith("WARNING") and "transaction" in ligne]
    assert len(avertis) == 1 and tx.strip() not in avertis[0]


def test_transaction_de_120_caracteres_enregistree(sf):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(_lecture(p, tx_id="t" * 120))) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:2] == ("completed", "t" * 120)


def test_fenetre_recente_ne_cache_jamais_une_ligne_toute_fraiche(sf):
    """300 lignes en attente (10 min à 20 h), toutes déjà tentées, et un webhook
    perdu tout frais (6 min) : il est relu dès le cycle suivant."""
    s = sf()
    t = _etablissement(s)
    pas = (timedelta(hours=20) - timedelta(minutes=10)) / 299
    lignes = [models.Payment(tenant_id=t.id, provider="lomi", kind="subscription", plan="pro",
                             addons=[], amount=billing.price_for("pro", []), currency="XOF",
                             status="pending", wapy_ref=uuid.uuid4().hex,
                             provider_session_id=f"cs_vieux_{i}", environnement="sandbox",
                             created_at=MAINTENANT - timedelta(minutes=10) - pas * i)
              for i in range(300)]
    s.add_all(lignes)
    s.commit()
    frais = _paiement(s, t, age=timedelta(minutes=6))
    # Régime établi : toutes les lignes ont été tentées il y a une minute.
    paiement._DERNIERS_ESSAIS.update({p.id: MAINTENANT - timedelta(minutes=1) for p in lignes})
    lire = _par_session({frais.provider_session_id: _lecture(frais)}, defaut={"statut": "pending"})
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)["actives"] == 1
    assert lire.appels[0] == {"session_id": frais.provider_session_id, "tx_id": ""}
    assert _en_base(sf, frais)[:3] == ("completed", "tx_1", "active")


@pytest.mark.parametrize("brut", [None, "completed", ["completed"], 42])
def test_relecture_qui_n_est_pas_un_dictionnaire_apres_24h_garde_la_ligne(sf, alertes, brut):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=25))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(brut)) == dict(VIDE, gardes=1)
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    assert len([a for a in alertes if GARDE in a]) == 1


# --- Environnement de la ligne (C1) -------------------------------------------------

@pytest.mark.parametrize("ligne, courant", [("sandbox", "live"), ("live", "sandbox"), (None, "sandbox")])
def test_rattrapage_ligne_d_un_autre_environnement_ignoree_et_signalee_une_fois(
        sf, alertes, monkeypatch, ligne, courant):
    if courant == "live":
        monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
        monkeypatch.setenv("LOMI_ENV", "live")
        monkeypatch.setenv("LOMI_API_BASE", "https://api.lomi.example")
    s = sf()
    t = _etablissement(s)
    autre = _paiement(s, t, environnement=ligne, age=timedelta(hours=30))
    sans_id = _paiement(s, t, environnement=ligne, session_id=None, age=timedelta(hours=30))
    bonne = _paiement(s, t, environnement=courant)
    lire = _par_session({bonne.provider_session_id: _lecture(bonne)},
                        defaut=AssertionError("ligne d'un autre environnement relue"))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, actives=1)
    assert lire.appels == [{"session_id": bonne.provider_session_id, "tx_id": ""}]
    for p in (autre, sans_id):  # ni activée, ni expirée, ni changée
        assert _en_base(sf, p)[:2] == ("pending", None)
    signalees = [a for a in alertes if "environnement" in a]
    assert len(signalees) == 1 and f"n°{autre.id}" in signalees[0] and f"n°{sans_id.id}" in signalees[0]
    # Cycles suivants : plus d'alerte pour ces lignes.
    paiement.rattraper(sf, now=MAINTENANT + timedelta(hours=2), lecteur=lire)
    assert len([a for a in alertes if "environnement" in a]) == 1
    # Le webhook partage la mémoire : pas de seconde alerte pour la même ligne.
    assert paiement.signaler_environnement(autre.id, autre.environnement) is False


# --- Relecture vérifiée (I2) ---------------------------------------------------------

def test_rattrapage_relit_par_lire_paiement_verifie(sf, monkeypatch):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, tx_id="tx_A")
    lire = _Lecteur(_lecture(p, tx_id="tx_A"))
    monkeypatch.setattr(lomi, "lire_paiement_verifie", lire)
    monkeypatch.setattr(lomi, "lire_paiement", _Lecteur(AssertionError("lire_paiement ne sert plus")))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, actives=1)
    assert lire.appels == [{"session_id": p.provider_session_id, "tx_id": "tx_A"}]


def _session_seule(statut):
    return {"statut": "inconnu", "montant": 0, "montant_brut": 0, "devise": "", "ref": "", "tx_id": "",
            "session_id": "", "statut_session": statut, "source": "session"}


@pytest.mark.parametrize("statut_session, age, tx, attendu", [
    ("expired", timedelta(hours=2, minutes=1), None, "expired"),   # session expirée, aucune transaction
    ("expired", timedelta(hours=1, minutes=59), None, "pending"),  # trop tôt
    ("expired", timedelta(hours=3), "tx_connu", "pending"),        # une transaction est connue
    ("failed", timedelta(hours=3), None, "pending"),               # la session seule ne conclut pas
    ("pending", timedelta(hours=3), None, "pending"),
])
def test_session_seule_ne_ferme_que_expiree_sans_transaction_apres_2h(sf, alertes, statut_session, age, tx, attendu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=age, tx_id=tx)
    lire = _Lecteur(_session_seule(statut_session))
    bilan = paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    assert bilan == (dict(VIDE, fermes=1) if attendu == "expired" else VIDE)
    assert _en_base(sf, p)[:3] == (attendu, None if tx is None else tx, "trial")


@pytest.mark.parametrize("statut", ["failed", "expired"])
def test_echec_lu_sur_la_transaction_ferme_la_ligne(sf, statut):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(minutes=30))
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(_lecture(p, statut=statut))) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == statut


# --- Signaux contradictoires : succès signé puis ligne fermée (I1) -----------------

@pytest.mark.parametrize("cas", ["transaction_failed", "transaction_expired", "pending_24h", "session_expiree"])
def test_ligne_fermee_apres_un_succes_signe_alerte_signaux_contradictoires(sf, alertes, cas):
    s = sf()
    t = _etablissement(s)
    age = timedelta(hours=25) if cas == "pending_24h" else timedelta(hours=3)
    p = _paiement(s, t, age=age)
    paiement._SUCCES_SIGNALES.add(p.id)
    lecture = {"transaction_failed": _lecture(p, statut="failed"),
               "transaction_expired": _lecture(p, statut="expired"),
               "pending_24h": _lecture(p, statut="pending"),
               "session_expiree": _session_seule("expired")}[cas]
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(lecture)) == dict(VIDE, fermes=1)
    contradictoires = [a for a in alertes if "signaux contradictoires" in a]
    assert len(contradictoires) == 1 and f"n°{p.id}" in contradictoires[0]
    assert "peut-être payé" in contradictoires[0]
    # Ligne fermée : plus jamais relue, plus d'alerte.
    paiement.rattraper(sf, now=MAINTENANT + timedelta(hours=2), lecteur=_Lecteur(lecture))
    assert len([a for a in alertes if "signaux contradictoires" in a]) == 1


def test_ligne_fermee_sans_succes_signe_ne_signale_rien(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=_Lecteur(_lecture(p, statut="failed"))) == dict(VIDE, fermes=1)
    assert alertes == []


# --- Verrou toujours pris, ligne toujours relue (I4) ---------------------------------

def test_rattrapage_pendant_la_relecture_du_webhook_active_une_fois_sans_postgresql(sf, monkeypatch):
    """SQLite, sans émulation PostgreSQL : le rattrapage active la ligne pendant que
    la relecture du webhook est en vol ; le webhook relit la ligne et ne réactive pas."""
    maintenant, fin, p = _abonne(sf)
    bilans = []

    def lecture_webhook(session_id="", tx_id=""):
        bilans.append(paiement.rattraper(sf, now=maintenant, lecteur=_Lecteur(_lecture(p))))
        return _lecture(p)

    monkeypatch.setattr(lomi, "lire_paiement_verifie", lecture_webhook)
    client = TestClient(create_app(session_factory=sf))
    r = _webhook(client, p)
    assert r.status_code == 200 and r.json() == {"received": True}
    assert bilans == [dict(VIDE, actives=1)]
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)  # une seule période


def test_verrouiller_relit_toujours_la_ligne(sf):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    autre = sf()
    autre.get(models.Payment, p.id).status = "completed"
    autre.commit()
    autre.close()
    assert p.status == "pending"  # copie en mémoire périmée
    assert paiement._verrouiller(s, p).status == "completed"


def test_boucle_un_rattrapage_en_erreur_ne_saute_pas_la_suite(monkeypatch):
    """M7 : le rattrapage a son propre try/except."""
    from saas import relance

    appels = []

    def note(nom):
        return lambda *a, **k: appels.append(nom)

    def en_panne(*a, **k):
        raise RuntimeError("rattrapage en panne")

    monkeypatch.setattr(health, "check_once", note("check_once"))
    monkeypatch.setattr(health, "enforce_subscriptions", note("enforce_subscriptions"))
    monkeypatch.setattr(health, "send_booking_reminders", note("send_booking_reminders"))
    monkeypatch.setattr(health, "entretien_si_du", note("entretien_si_du"))
    monkeypatch.setattr(relance, "cycle", note("relance"))
    monkeypatch.setattr(paiement, "rattraper", en_panne)
    vraie_pause = asyncio.sleep

    async def pause(delai, *a, **k):
        if delai == 999:
            raise _Arret()
        return await vraie_pause(delai, *a, **k)

    monkeypatch.setattr(asyncio, "sleep", pause)
    with pytest.raises(_Arret):
        asyncio.run(health.run_health_loop(object(), object(), interval=999))
    assert appels == ["check_once", "enforce_subscriptions", "send_booking_reminders",
                      "entretien_si_du", "relance"]


# --- Formats confirmés sur le sandbox (27/10/2026) : le paiement n°12 de bout en bout ---

import lomi_reel as reel  # noqa: E402  (module voisin, non collecté)


class _RepReelle:
    def __init__(self, d, status=200):
        self._d, self.status_code = d, status

    def json(self):
        return reel.copie(self._d)


RELECTURES = []  # relectures par identifiant servies par `_lomi_reel`


def _lomi_reel(monkeypatch, pages, session=None):
    """Faux GET avec les vraies réponses : la session (`session`, sinon la réelle), puis
    les pages de la liste (par curseur) ; note (chemin, curseur)."""
    vus = []
    RELECTURES.clear()

    def get(url, params=None, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        curseur = (params or {}).get("cursor")
        vus.append((chemin, curseur))
        if chemin == f"/checkout-sessions/{reel.SESSION_ID}":
            return _RepReelle(reel.SESSION if session is None else session)
        if chemin == "/transactions":
            return _RepReelle(pages[curseur])
        if chemin.startswith("/transactions/"):
            # 7e passe : la transaction trouvée dans la liste est relue par identifiant.
            tx_id = chemin.rsplit("/", 1)[1]
            RELECTURES.append(tx_id)
            for page in pages.values():
                for entree in page.get("data", []):
                    if entree.get("transaction_id") == tx_id:
                        return _RepReelle(entree)
        raise AssertionError(f"chemin inattendu {chemin}")

    monkeypatch.setattr(requests, "get", get)
    return vus


def test_reel_paiement_12_active_par_le_rattrapage_une_seule_fois(sf, monkeypatch, alertes):
    """Le cas réel : ligne `pending` sans transaction (webhook non rapproché), session
    `completed` sans identifiant de transaction ; la transaction est en 2e page de la liste."""
    s = sf()
    fin = MAINTENANT + timedelta(days=3)
    t = _etablissement(s, statut="active", plan="essentiel", fin=fin)
    p = _paiement(s, t, plan="essentiel", session_id=reel.SESSION_ID, age=timedelta(minutes=8))
    p.wapy_ref = reel.REF
    s.commit()
    autres = [reel.transaction(transaction_id=f"tx_autre_{i}", session=f"cs_autre_{i}") for i in range(2)]
    vus = _lomi_reel(monkeypatch, {None: reel.liste(autres, has_more=True, next_cursor="cur_2"),
                                   "cur_2": reel.liste([reel.TRANSACTION])})
    # Vrai `lomi.lire_paiement_verifie` (aucun lecteur de test).
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, actives=1)
    # 7e passe : la transaction trouvée dans la liste est relue par identifiant, qui décide.
    assert vus == [(f"/checkout-sessions/{reel.SESSION_ID}", None), ("/transactions", None),
                   ("/transactions", "cur_2"), (f"/transactions/{reel.TX_ID}", None)]
    assert _en_base(sf, p) == ("completed", reel.TX_ID, "active", fin + PERIODE)
    assert alertes == []
    # Cycles suivants : la ligne n'est plus relue, rien n'est réappliqué.
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=3)) == VIDE
    assert len(vus) == 4
    assert _en_base(sf, p) == ("completed", reel.TX_ID, "active", fin + PERIODE)
    # Le webhook rejoué ensuite (transaction seule) : ligne déjà tranchée, 200, rien de plus.
    vus_webhook = []

    def get_tx(url, **kw):
        vus_webhook.append(url[len(lomi.SANDBOX_BASE):])
        return _RepReelle(reel.TRANSACTION)

    monkeypatch.setattr(requests, "get", get_tx)
    client = TestClient(create_app(session_factory=sf))
    env = {"id": "evt_reel", "event": "PAYMENT_SUCCEEDED", "timestamp": datetime.now(timezone.utc).isoformat(),
           "lomi_environment": "production", "data": reel.copie(reel.TRANSACTION)}
    corps = json.dumps(env, separators=(",", ":")).encode()
    r = client.post("/webhook/lomi", content=corps, headers={
        "Content-Type": "application/json",
        "X-Lomi-Signature": hmac.new(WHSEC.encode(), corps, hashlib.sha256).hexdigest(),
        "X-Lomi-Timestamp": datetime.now(timezone.utc).isoformat()})
    assert r.status_code == 200 and r.json() == {"received": True}
    assert _en_base(sf, p) == ("completed", reel.TX_ID, "active", fin + PERIODE)
    assert alertes == []  # même transaction : pas de « double débit »


@pytest.mark.parametrize("cas", ["aucune", "deux_completed"])
def test_reel_rattrapage_sans_transaction_sure_n_active_jamais(sf, monkeypatch, alertes, cas):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, plan="essentiel", session_id=reel.SESSION_ID, age=timedelta(hours=25))
    p.wapy_ref = reel.REF
    s.commit()
    txs = {"aucune": [], "deux_completed": [reel.TRANSACTION, reel.transaction(transaction_id="tx_double")]}[cas]
    _lomi_reel(monkeypatch, {None: reel.liste(txs)})
    # Session `completed` : jamais une preuve ; plus de 24 h : la ligne est gardée, jamais expirée.
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, gardes=1)
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    assert any(GARDE in a for a in alertes)
    if cas == "deux_completed":
        assert any("plusieurs transactions" in a for a in alertes)


# --- Revue, 2e passe : recherche tronquée, session payée sans transaction, nouvel essai ---

TRONQUEE = {None: reel.liste([], has_more=True, next_cursor="c1"), "c1": reel.liste([], has_more=True, next_cursor="c2"),
            "c2": reel.liste([], has_more=True, next_cursor="c3")}
RECHERCHE = "recherche incomplète"
INTROUVABLE = "transaction completed introuvable"  # 3e passe : libellé « transaction completed introuvable »


def _ligne_reelle(s, t, age):
    p = _paiement(s, t, plan="essentiel", session_id=reel.SESSION_ID, age=age)
    p.wapy_ref = reel.REF
    s.commit()
    return p


def _session(statut):
    return dict(reel.copie(reel.SESSION), status=statut)


def test_r2_recherche_tronquee_garde_la_ligne_et_alerte_une_fois_par_jour(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    _lomi_reel(monkeypatch, TRONQUEE, session=_session("open"))
    assert paiement.rattraper(sf, now=MAINTENANT) == VIDE
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=3)) == VIDE
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    # 3e passe : jamais d'alerte pour une session ouverte de moins de 60 min.
    assert alertes == []
    # Le lendemain (plus de 24 h) : toujours en attente, jamais expirée (session ouverte) ;
    # un seul récapitulatif dans la journée.
    plus_tard = MAINTENANT + timedelta(days=1)
    assert paiement.rattraper(sf, now=plus_tard) == dict(VIDE, gardes=1)
    assert paiement.rattraper(sf, now=plus_tard + timedelta(hours=1, minutes=1)) == dict(VIDE, gardes=1)
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    assert len([a for a in alertes if RECHERCHE in a]) == 1 and f"n°{p.id}" in alertes[0]
    assert len(alertes) == 1


@pytest.mark.parametrize("statut_session, age", [("expired", timedelta(hours=3)), ("pending", timedelta(hours=30)),
                                                 ("completed", timedelta(hours=30))])
def test_r2_recherche_tronquee_ne_ferme_ni_n_expire_jamais(sf, monkeypatch, alertes, statut_session, age):
    # 3e passe : session terminée ET plus de 24 h -> expirée (voir test_r3_...) ; sinon jamais.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=age)
    _lomi_reel(monkeypatch, TRONQUEE, session=_session(statut_session))
    bilan = paiement.rattraper(sf, now=MAINTENANT)
    assert bilan["fermes"] == 0 and bilan["actives"] == 0
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    if statut_session != "completed":  # session payée : son alerte propre, après deux relectures
        assert any(RECHERCHE in a for a in alertes)
    else:  # 4e passe : à la première lecture, c’est l’alerte « plus de 24 h » qui part
        assert len([a for a in alertes if GARDE in a]) == 1


@pytest.mark.parametrize("statut_tx", ["failed", "pending"])
def test_r2_recherche_tronquee_avec_une_transaction_non_concluante_garde_la_ligne(sf, monkeypatch, alertes, statut_tx):
    # Une transaction failed ou pending trouvée dans une recherche tronquée ne ferme ni n'expire jamais.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=30))
    pages = dict(TRONQUEE)
    pages[None] = reel.liste([reel.transaction(status=statut_tx)], has_more=True, next_cursor="c1")
    # 3e passe : session encore ouverte (une session terminée de plus de 24 h expire la ligne).
    _lomi_reel(monkeypatch, pages, session=_session("open"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, gardes=1)
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")


@pytest.mark.parametrize("pages", [{None: reel.liste([])}, TRONQUEE], ids=["complete", "tronquee"])
def test_r2_session_payee_sans_transaction_alerte_apres_30_min_une_fois_par_jour(sf, monkeypatch, alertes, pages):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    _lomi_reel(monkeypatch, pages)  # session réelle : « completed »
    assert paiement.rattraper(sf, now=MAINTENANT)["actives"] == 0
    assert not [a for a in alertes if INTROUVABLE in a]  # moins de 30 min : le webhook peut encore arriver
    for minutes in (21, 25, 40):
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=minutes))["actives"] == 0
    introuvables = [a for a in alertes if INTROUVABLE in a]
    assert len(introuvables) == 1 and "session payée" in introuvables[0] and "Chez Awa" in introuvables[0]
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")  # jamais activée sur cette base
    # Le lendemain : une alerte de plus.
    paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1))
    assert len([a for a in alertes if INTROUVABLE in a]) == 2
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")


def test_r2_echec_puis_nouvel_essai_dans_la_meme_session_active(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    pages = {None: reel.liste([reel.transaction(transaction_id="tx_essai_1", status="failed")])}
    session = _session("open")
    _lomi_reel(monkeypatch, pages, session=session)
    # Session encore ouverte : le client peut réessayer, la ligne n'est pas fermée.
    assert paiement.rattraper(sf, now=MAINTENANT) == VIDE
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    # Nouvel essai réussi dans la même session.
    pages[None] = reel.liste([reel.transaction(transaction_id="tx_essai_1", status="failed"), reel.TRANSACTION])
    session["status"] = "completed"
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=3)) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:3] == ("completed", reel.TX_ID, "active")


@pytest.mark.parametrize("statut_session", ["expired", "failed", "cancelled"])
def test_r2_echec_avec_session_terminee_ferme_la_ligne(sf, monkeypatch, alertes, statut_session):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=30))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="failed")])}, session=_session(statut_session))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "failed"


def test_r2_echec_session_ouverte_apres_24h_ferme_la_ligne(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=25))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="failed")])}, session=_session("open"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "failed"


# --- Revue, 3e passe ---------------------------------------------------------------------

def _cycles(sf, debut, minutes):
    """Un rattrapage à chaque instant `debut + m` (minutes) ; rend les bilans."""
    return [paiement.rattraper(sf, now=debut + timedelta(minutes=m)) for m in minutes]


@pytest.mark.parametrize("statut_tx", ["failed", "pending", "expired"])
@pytest.mark.parametrize("age", [timedelta(hours=2), timedelta(hours=25)])
def test_r3_session_payee_jamais_fermee_ni_expiree_et_alerte(sf, monkeypatch, alertes, statut_tx, age):
    """Premier essai échoué (tx A), second réussi (tx B) mais B invisible et son webhook perdu :
    la session lomi dit `completed`. La ligne n'est jamais fermée ni expirée ; alerte durable."""
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=age)
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(transaction_id="tx_A", status=statut_tx)])})
    # Deux relectures de suite (une heure d'écart au-delà de 24 h), 30 min au moins depuis la première.
    bilans = _cycles(sf, MAINTENANT, [0, 61, 122])
    assert all(b["fermes"] == 0 and b["actives"] == 0 for b in bilans)
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    introuvables = [a for a in alertes if INTROUVABLE in a]
    assert len(introuvables) == 1 and "session payée côté lomi" in introuvables[0]
    assert statut_tx in introuvables[0]  # la transaction lue est nommée


def test_r3_session_payee_puis_transaction_completed_visible_active(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=25))
    pages = {None: reel.liste([reel.transaction(transaction_id="tx_A", status="failed")])}
    _lomi_reel(monkeypatch, pages)
    paiement.rattraper(sf, now=MAINTENANT)
    assert _en_base(sf, p)[0] == "pending"
    pages[None] = reel.liste([reel.transaction(transaction_id="tx_A", status="failed"), reel.TRANSACTION])
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=61)) == dict(VIDE, actives=1)
    assert _en_base(sf, p)[:3] == ("completed", reel.TX_ID, "active")


def test_r3_horloge_de_la_session_payee_part_de_la_premiere_lecture_vide(sf, monkeypatch, alertes):
    # Ligne ancienne (2 h) : le retard de la liste ne doit pas déclencher d'alerte à la
    # première lecture ; il faut deux lectures de suite et 30 min depuis la première.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=2))
    session = _session("completed")
    _lomi_reel(monkeypatch, {None: reel.liste([])}, session=session)
    _cycles(sf, MAINTENANT, [0, 5, 10])
    assert not [a for a in alertes if INTROUVABLE in a]
    # La session redevient ouverte une fois : le compte repart de zéro.
    session["status"] = "open"
    _cycles(sf, MAINTENANT, [15])
    session["status"] = "completed"
    _cycles(sf, MAINTENANT, [20, 40])
    assert not [a for a in alertes if INTROUVABLE in a]
    _cycles(sf, MAINTENANT, [50])
    assert len([a for a in alertes if INTROUVABLE in a]) == 1
    assert _en_base(sf, p)[0] == "pending"


@pytest.mark.parametrize("age", [timedelta(minutes=10), timedelta(minutes=59)])
def test_r3_pas_d_alerte_de_recherche_pour_une_session_ouverte_recente(sf, monkeypatch, alertes, age):
    s = sf()
    t = _etablissement(s)
    _ligne_reelle(s, t, age=age)
    _lomi_reel(monkeypatch, TRONQUEE, session=_session("open"))
    assert paiement.rattraper(sf, now=MAINTENANT) == VIDE
    assert alertes == []


def test_r3_recherches_incompletes_regroupees_en_un_recapitulatif_par_jour(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    lignes = []
    for i in range(12):
        p = _paiement(s, t, plan="essentiel", session_id=f"cs_r3_{i}", age=timedelta(hours=2, minutes=i))
        lignes.append(p)
    # Session ouverte (2 h : seuil des 60 min passé) ; liste toujours tronquée.
    def get(url, params=None, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        if chemin.startswith("/checkout-sessions/"):
            return _RepReelle(dict(reel.copie(reel.SESSION), status="open",
                                   checkout_session_id=chemin.rsplit("/", 1)[1]))
        return _RepReelle(TRONQUEE[(params or {}).get("cursor")])

    monkeypatch.setattr(requests, "get", get)
    paiement.rattraper(sf, now=MAINTENANT)
    recaps = [a for a in alertes if RECHERCHE in a]
    assert len(recaps) == 1 and len(alertes) == 1
    assert "12 ligne(s)" in recaps[0]
    numeros = [int(n) for n in re.findall(r"n°(\d+)", recaps[0])]
    assert len(numeros) == 10 and set(numeros) <= {p.id for p in lignes}  # 10 numéros au plus
    # Cycles suivants de la journée : plus rien.
    _cycles(sf, MAINTENANT, [5, 10])
    assert len([a for a in alertes if RECHERCHE in a]) == 1
    assert all(_en_base(sf, p)[0] == "pending" for p in lignes)


@pytest.mark.parametrize("statut_session", ["expired", "failed", "cancelled"])
def test_r3_recherche_tronquee_session_terminee_de_plus_de_24h_expire_avec_une_alerte(
        sf, monkeypatch, alertes, statut_session):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=30))
    _lomi_reel(monkeypatch, TRONQUEE, session=_session(statut_session))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[:3] == ("expired", None, "trial")
    expirees = [a for a in alertes if "session lomi terminée" in a]
    assert len(expirees) == 1 and f"n°{p.id}" in expirees[0]
    assert len(alertes) == 1
    paiement.rattraper(sf, now=MAINTENANT + timedelta(hours=2))  # ligne close : plus rien
    assert len(alertes) == 1


@pytest.mark.parametrize("statut_session, age", [("expired", timedelta(hours=23)), ("completed", timedelta(hours=30)),
                                                 ("open", timedelta(hours=30)), ("zzz", timedelta(hours=30))])
def test_r3_recherche_tronquee_n_expire_que_session_terminee_et_24h(sf, monkeypatch, alertes, statut_session, age):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=age)
    _lomi_reel(monkeypatch, TRONQUEE, session=_session(statut_session))
    assert paiement.rattraper(sf, now=MAINTENANT)["fermes"] == 0
    assert _en_base(sf, p)[0] == "pending"


def test_r3_recherche_tronquee_session_sans_statut_jamais_expiree(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=30))
    session = reel.copie(reel.SESSION)
    del session["status"]
    _lomi_reel(monkeypatch, TRONQUEE, session=session)
    assert paiement.rattraper(sf, now=MAINTENANT)["fermes"] == 0
    assert _en_base(sf, p)[0] == "pending"


def test_r3_lignes_anciennes_nombreuses_toutes_relues_et_saturation_signalee(sf, monkeypatch, alertes):
    """Plus de 200 lignes de 24 h ou plus : aucune n'est affamée (les jamais relues
    passent d'abord) ; une alerte de saturation par jour quand un cycle ne suffit pas."""
    s = sf()
    t = _etablissement(s)
    lignes = [models.Payment(tenant_id=t.id, provider="lomi", kind="subscription", plan="pro", addons=[],
                             amount=billing.price_for("pro", []), currency="XOF", status="pending",
                             wapy_ref=uuid.uuid4().hex, provider_session_id=f"cs_vieux_{i}",
                             environnement="sandbox", created_at=MAINTENANT - timedelta(hours=30, minutes=i))
              for i in range(250)]
    s.add_all(lignes)
    s.commit()
    lire = _Lecteur({"statut": "pending", "source": "transaction", "par_liste": True,
                     "statut_session": "completed"})  # jamais fermées : session payée
    lues = set()
    for cycle in range(14):
        lire.appels.clear()
        paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2 * cycle), lecteur=lire)
        lues |= {a["session_id"] for a in lire.appels}
    assert lues == {p.provider_session_id for p in lignes}
    sature = [a for a in alertes if "saturé" in a]
    assert len(sature) == 1 and "250" in sature[0]


def test_r3_remboursement_partiel_par_le_rattrapage(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(refunded_amount=500)])})
    for m in (0, 3):
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=m))["actives"] == 0
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    rembourses = [a for a in alertes if "remboursée en partie" in a]
    assert len(rembourses) == 1 and "décision manuelle" in rembourses[0]


def test_r3_rattrapage_passe_la_date_de_la_ligne_a_la_relecture(sf, monkeypatch):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    q = _paiement(s, t, tx_id="tx_connu", age=timedelta(minutes=12))
    vus = []

    def lire(session_id="", tx_id="", **options):
        vus.append((session_id, tx_id, options))
        return {"statut": "pending"}

    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    par_session = {v[0]: v for v in vus}
    assert par_session[reel.SESSION_ID][2] == {"depuis": p.created_at, "avec_echecs": False,
                                                "wapy_ref": reel.REF}  # 7e passe : la référence aussi
    assert par_session[q.provider_session_id][2] == {}  # transaction connue : lue par son identifiant
    # Ligne de 24 h ou plus : les transactions non completed sont aussi demandées.
    vus.clear()
    paiement._DERNIERS_ESSAIS.clear()
    paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1), lecteur=lire)
    assert {v[0]: v for v in vus}[reel.SESSION_ID][2] == {"depuis": p.created_at, "avec_echecs": True,
                                                         "wapy_ref": reel.REF}


# --- Confirmé par le support lomi (27/10/2026) : limite de débit (429) -------------------------

def test_support_rattrapage_429_arrete_le_cycle_et_n_escalade_pas(sf, alertes, journal):
    s = sf()
    t = _etablissement(s)
    lignes = [_paiement(s, t, age=timedelta(minutes=10 + i)) for i in range(3)]
    lire = _Lecteur(lomi.LomiLimiteError(120))
    # Un 429 : le reste du cycle est sauté (aucune autre relecture), sans compter d'erreur de ligne.
    assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == dict(VIDE, erreurs=1)
    assert len(lire.appels) == 1 and paiement._ERREURS_CONSECUTIVES == {}
    assert any(ligne.startswith("WARNING") and "429" in ligne for ligne in journal)
    # Pendant le délai demandé par lomi (Retry-After) : aucun appel.
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(seconds=119), lecteur=lire) == VIDE
    assert len(lire.appels) == 1
    # Ensuite, la relecture reprend ; des 429 répétés n'alertent jamais « rattrapage impossible ».
    for i in range(4):
        paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=3 + 3 * i), lecteur=lire)
    assert len(lire.appels) == 5
    assert not [a for a in alertes if IMPOSSIBLE in a]
    lire.reponse = {"statut": "pending"}
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=30), lecteur=lire)
    assert len(lire.appels) == 5 + len(lignes)
    assert all(_en_base(sf, p)[0] == "pending" for p in lignes)


# --- Revue, 4e passe ---------------------------------------------------------------------

EN_COURS = "transaction en cours"  # alerte : session terminée chez lomi, transaction held/pending


@pytest.mark.parametrize("statut_tx", ["held", "pending"])
def test_r4_session_expiree_avec_transaction_en_cours_jamais_fermee_a_2h(sf, monkeypatch, alertes, statut_tx):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=3))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status=statut_tx)])}, session=_session("expired"))
    for m in (0, 5):
        assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=m))["fermes"] == 0
    assert _en_base(sf, p)[:3] == ("pending", None, "trial")
    en_cours = [a for a in alertes if EN_COURS in a]
    assert len(en_cours) == 1 and statut_tx in en_cours[0]  # une alerte par ligne et par jour


def test_r4_session_expiree_transaction_held_apres_24h_gardee_et_alertee_chaque_jour(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=25))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="held")])}, session=_session("expired"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, gardes=1)
    paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1))
    assert _en_base(sf, p)[0] == "pending"
    assert len([a for a in alertes if EN_COURS in a]) == 2
    assert not [a for a in alertes if GARDE in a and EN_COURS not in a]  # pas de seconde alerte du jour


def test_r4_session_expiree_seulement_un_echec_fermee(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=3))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="failed")])}, session=_session("expired"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "failed"


def test_r4_session_expiree_sans_aucune_transaction_expiree_a_2h(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=3))
    _lomi_reel(monkeypatch, {None: reel.liste([])}, session=_session("expired"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "expired"
    assert alertes == []


def test_r4_regle_b_ne_ferme_jamais_une_transaction_held(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=30))
    pages = dict(TRONQUEE)
    pages[None] = reel.liste([reel.transaction(status="held")], has_more=True, next_cursor="c1")
    _lomi_reel(monkeypatch, pages, session=_session("expired"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, gardes=1)
    assert _en_base(sf, p)[0] == "pending"
    assert len([a for a in alertes if EN_COURS in a]) == 1
    assert not [a for a in alertes if "session lomi terminée" in a]


@pytest.mark.parametrize("statut_tx", ["pending", "failed", "expired"])
def test_r4_regle_b_ferme_sur_une_transaction_non_retenue(sf, monkeypatch, alertes, statut_tx):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=30))
    pages = dict(TRONQUEE)
    pages[None] = reel.liste([reel.transaction(status=statut_tx)], has_more=True, next_cursor="c1")
    _lomi_reel(monkeypatch, pages, session=_session("expired"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "expired"
    # 5e passe : l'expiration figure dans l'alerte regroupée « expirée(s) ».
    expirees = [a for a in alertes if "session lomi terminée" in a]
    assert len(expirees) == 1 and f"n°{p.id}" in expirees[0]


def test_r4_ligne_tronquee_apres_le_recapitulatif_du_jour_est_signalee(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    a = _paiement(s, t, plan="essentiel", session_id="cs_matin", age=timedelta(hours=2))
    # B est créée 30 min après MAINTENANT : 23 h 30 au 2e jour, 24 h 31 une heure plus tard.
    b = _paiement(s, t, plan="essentiel", session_id="cs_soir", age=timedelta(minutes=-30))
    tronquees = {"cs_matin"}

    def get(url, params=None, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        if chemin.startswith("/checkout-sessions/"):
            sid = chemin.rsplit("/", 1)[1]
            etat["derniere"] = sid
            return _RepReelle(dict(reel.copie(reel.SESSION), status="open", checkout_session_id=sid))
        if etat["derniere"] in tronquees:
            return _RepReelle(TRONQUEE[(params or {}).get("cursor")])
        return _RepReelle(reel.liste([]))

    etat = {"derniere": ""}
    monkeypatch.setattr(requests, "get", get)
    paiement.rattraper(sf, now=MAINTENANT)
    recaps = [x for x in alertes if RECHERCHE in x]
    assert len(recaps) == 1 and f"n°{a.id}" in recaps[0]
    # 2e jour, matin : récapitulatif avec A (26 h) ; B (23 h 30) lue en entier, rien à dire.
    alertes.clear()
    jour2 = MAINTENANT + timedelta(days=1)
    paiement.rattraper(sf, now=jour2)
    assert len(alertes) == 1 and RECHERCHE in alertes[0] and f"n°{a.id}" in alertes[0]
    # Une heure plus tard, B (24 h 31) devient tronquée : le récapitulatif du jour est parti,
    # B n'est pas passée sous silence (alerte « plus de 24 h ») ; A, déjà récapitulée, rien.
    alertes.clear()
    tronquees.add("cs_soir")
    paiement.rattraper(sf, now=jour2 + timedelta(hours=1, minutes=1))
    assert len(alertes) == 1 and GARDE in alertes[0] and b.wapy_ref in alertes[0]
    # Cycle suivant de la journée : pas de déluge.
    paiement.rattraper(sf, now=jour2 + timedelta(hours=2, minutes=2))
    assert len(alertes) == 1


def test_r4_limite_de_debit_persistante_une_alerte_par_jour(sf, alertes):
    s = sf()
    t = _etablissement(s)
    debut = datetime(2026, 10, 26, 0, 30)
    lignes = [_paiement(s, t, age=timedelta(minutes=10 + i), maintenant=debut) for i in range(3)]
    lire = _Lecteur(lomi.LomiLimiteError(60))
    for h in range(48):
        paiement.rattraper(sf, now=debut + timedelta(hours=h), lecteur=lire)
    persistantes = [a for a in alertes if "limite de débit lomi persistante" in a]
    assert len(persistantes) == 2  # le 26 (à 1 h 30, après une heure) et le 27
    assert "00:30" in persistantes[0] and "3 paiement(s)" in persistantes[0]
    assert not [a for a in alertes if IMPOSSIBLE in a]  # jamais d'escalade par ligne
    assert paiement._ERREURS_CONSECUTIVES == {}
    # 6e passe : une lecture réussie d'une ligne de l'épisode y met fin (les lignes restent
    # en attente : statut illisible) ; un nouveau 429 ouvre un nouvel épisode, parti de zéro.
    lire.reponse = {"statut": "inconnu"}
    paiement.rattraper(sf, now=debut + timedelta(hours=48), lecteur=lire)
    assert all(_en_base(sf, p)[0] == "pending" for p in lignes)
    assert not {"depuis", "cycles", "lignes"} & set(paiement._LIMITE_DEBIT)
    lire.reponse = lomi.LomiLimiteError(60)
    paiement.rattraper(sf, now=debut + timedelta(hours=49), lecteur=lire)
    assert paiement._LIMITE_DEBIT["depuis"] == debut + timedelta(hours=49)
    assert paiement._LIMITE_DEBIT["cycles"] == 1
    assert len([a for a in alertes if "limite de débit lomi persistante" in a]) == 2  # pas encore une heure


def test_r4_limite_de_debit_quinze_cycles_de_suite_alerte(sf, alertes):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(minutes=10))
    lire = _Lecteur(lomi.LomiLimiteError(1))
    for i in range(14):
        paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2 * i), lecteur=lire)
    assert not [a for a in alertes if "limite de débit lomi persistante" in a]  # 14 cycles, 26 min
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=28), lecteur=lire)
    assert len([a for a in alertes if "limite de débit lomi persistante" in a]) == 1


@pytest.mark.parametrize("statut_tx, ferme", [("held", False), ("pending", False), ("failed", True), (None, True)])
def test_r4_session_expiree_lomi_applique_le_filtre_completed(sf, monkeypatch, alertes, statut_tx, ferme):
    """F1 : lomi applique `status=completed` ; une transaction held/pending n'apparaît que
    dans la seconde liste, qui doit être lue avant la règle des 2 h."""
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=3))
    txs = [] if statut_tx is None else [reel.transaction(status=statut_tx)]
    listes = []

    def get(url, params=None, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        if chemin.startswith("/checkout-sessions/"):
            return _RepReelle(_session("expired"))
        if chemin.startswith("/transactions/"):  # 7e passe : relecture par identifiant
            return _RepReelle(next(x for x in txs if x["transaction_id"] == chemin.rsplit("/", 1)[1]))
        params = dict(params or {})
        listes.append(params)
        return _RepReelle(reel.liste([x for x in txs if "status" not in params or x["status"] == params["status"]]))

    monkeypatch.setattr(requests, "get", get)
    bilan = paiement.rattraper(sf, now=MAINTENANT)
    assert len(listes) == 2 and "status" not in listes[1]  # seconde liste, sans filtre de statut
    if ferme:
        assert bilan == dict(VIDE, fermes=1)
        assert _en_base(sf, p)[0] == ("failed" if statut_tx else "expired")
    else:
        assert bilan["fermes"] == 0 and _en_base(sf, p)[0] == "pending"
        assert len([a for a in alertes if EN_COURS in a]) == 1


# --- Revue, 5e passe : 429 persistant à la cadence réelle (2 min) ---------------------------

PERSISTANTE = "limite de débit lomi persistante"


def _cadence(sf, lire, debut, minutes, pas=2):
    """Un rattrapage toutes les `pas` minutes pendant `minutes` ; rend les instants."""
    instants = [debut + timedelta(minutes=m) for m in range(0, minutes + 1, pas)]
    for now in instants:
        paiement.rattraper(sf, now=now, lecteur=lire)
    return instants


def _premiere_alerte(sf, lire, alertes, debut, minutes, pas=2):
    """Instant du premier cycle après lequel une alerte « persistante » est partie."""
    premiere = None
    for m in range(0, minutes + 1, pas):
        now = debut + timedelta(minutes=m)
        paiement.rattraper(sf, now=now, lecteur=lire)
        if premiere is None and [a for a in alertes if PERSISTANTE in a]:
            premiere = now
    return premiere


def test_r5_429_persistant_ligne_de_3h_une_alerte_apres_une_heure(sf, alertes):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(hours=3))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    premiere = _premiere_alerte(sf, lire, alertes, MAINTENANT, 3 * 60)
    assert premiere is not None and timedelta(hours=1) <= premiere - MAINTENANT < timedelta(hours=1, minutes=6)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1  # une seule sur 3 h (même jour)
    assert len(lire.appels) > 20  # une tentative toutes les 5 à 6 min, jamais plus souvent
    assert not [a for a in alertes if IMPOSSIBLE in a] and paiement._ERREURS_CONSECUTIVES == {}


@pytest.mark.parametrize("retry_after", [60, 300])
def test_r5_429_persistant_ligne_de_25h(sf, alertes, retry_after):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(hours=25))
    lire = _Lecteur(lomi.LomiLimiteError(retry_after))
    premiere = _premiere_alerte(sf, lire, alertes, MAINTENANT, 3 * 60)
    assert premiere is not None and timedelta(hours=1) <= premiere - MAINTENANT < timedelta(hours=1, minutes=6)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1
    assert len(lire.appels) == 4  # une tentative par heure (0, 1 h, 2 h, 3 h)


def test_r5_cycles_sans_rien_a_relire_ne_remettent_pas_a_zero(sf, alertes):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(hours=3))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    etat = dict(paiement._LIMITE_DEBIT)
    assert etat["depuis"] == MAINTENANT and etat["cycles"] == 1
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire)  # rien de dû
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=4), lecteur=lire)
    assert len(lire.appels) == 1
    assert (paiement._LIMITE_DEBIT["depuis"], paiement._LIMITE_DEBIT["cycles"]) == (MAINTENANT, 1)


def test_r5_api_retablie_remet_a_zero_et_une_alerte_par_jour(sf, alertes):
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(minutes=10))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    # Jour 1 : 70 min de 429 -> une alerte.
    _cadence(sf, lire, MAINTENANT, 70)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1
    # Une lecture réussie : remise à zéro.
    lire.reponse = {"statut": "pending"}
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=72), lecteur=lire)
    assert "depuis" not in paiement._LIMITE_DEBIT and "cycles" not in paiement._LIMITE_DEBIT
    # Nouvel épisode le même jour, 2 h : pas de seconde alerte ce jour-là.
    lire.reponse = lomi.LomiLimiteError(60)
    _cadence(sf, lire, MAINTENANT + timedelta(minutes=74), 120)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1
    # Le lendemain, l'épisode continue : une alerte (une seule), datée de la veille.
    _cadence(sf, lire, MAINTENANT.replace(hour=0, minute=0) + timedelta(days=1), 30)
    persistantes = [a for a in alertes if PERSISTANTE in a]
    assert len(persistantes) == 2
    assert MAINTENANT.strftime("%d/%m") in persistantes[1]  # l'épisode a commencé la veille


def test_r5_echec_autre_qu_une_limite_ne_remet_pas_a_zero(sf, alertes):
    # Seule une lecture RÉUSSIE prouve que lomi répond de nouveau.
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, age=timedelta(minutes=10))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    lire.reponse = lomi.LomiError("lomi a répondu HTTP 503")
    paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=2), lecteur=lire)
    assert paiement._LIMITE_DEBIT["depuis"] == MAINTENANT


@pytest.mark.parametrize("statut_session", ["expired", "failed"])
def test_r5_expiration_a_24h_d_une_session_terminee_dans_l_alerte_regroupee(sf, monkeypatch, alertes, statut_session):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=25))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="pending")])}, session=_session(statut_session))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "expired"
    expirees = [a for a in alertes if "session lomi terminée" in a]
    assert len(expirees) == 1 and f"n°{p.id}" in expirees[0]
    assert not [a for a in alertes if EN_COURS in a]  # pas de « rien n'a été fermé » dans le même cycle


def test_r5_expiration_a_24h_session_ouverte_reste_un_simple_journal(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(hours=25))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.transaction(status="pending")])}, session=_session("open"))
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, fermes=1)
    assert _en_base(sf, p)[0] == "expired" and alertes == []



# --- Revue, 6e passe : un épisode de 429 est lié aux lignes qui l'ont reçu ---------------------

def test_r6_429_passager_puis_ligne_close_ailleurs_aucune_alerte(sf, alertes):
    """Reproduction du relecteur : un seul 429 sur une ligne de 3 h, lomi se rétablit, le
    webhook rejoué clôt la ligne avant toute nouvelle relecture : plus rien n'est à relire,
    l'épisode est clos ; aucune alerte à +1 h ni les jours suivants."""
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=3))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    assert paiement._LIMITE_DEBIT["lignes"] == {p.id}
    v = sf()
    v.get(models.Payment, p.id).status = "completed"  # webhook rejoué entre-temps
    v.commit()
    v.close()
    _cadence(sf, lire, MAINTENANT + timedelta(minutes=2), 3 * 60)
    _cadence(sf, lire, MAINTENANT + timedelta(days=1), 10)
    _cadence(sf, lire, MAINTENANT + timedelta(days=2), 10)
    assert not [a for a in alertes if PERSISTANTE in a]
    assert not {"depuis", "cycles", "lignes"} & set(paiement._LIMITE_DEBIT)
    assert len(lire.appels) == 1


def test_r6_429_passager_il_ne_reste_qu_une_ligne_sans_identifiant(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=3))
    _paiement(s, t, age=timedelta(hours=3), session_id=None)  # jamais relue (aucun identifiant)
    lire = _Lecteur(lomi.LomiLimiteError(60))
    paiement.rattraper(sf, now=MAINTENANT, lecteur=lire)
    v = sf()
    v.get(models.Payment, p.id).status = "completed"
    v.commit()
    v.close()
    _cadence(sf, lire, MAINTENANT + timedelta(minutes=2), 3 * 60)
    _cadence(sf, lire, MAINTENANT + timedelta(days=1), 10)
    assert not [a for a in alertes if PERSISTANTE in a]


def test_r6_lectures_reussies_d_une_autre_ligne_ne_closent_pas_l_episode(sf, alertes):
    """Écart par point d'accès : S (session + liste) reçoit un 429 à chaque essai, T
    (transaction connue, GET /transactions/{id}) se lit bien à chaque cycle."""
    s = sf()
    t = _etablissement(s)
    ligne_s = _paiement(s, t, age=timedelta(hours=3))
    ligne_t = _paiement(s, t, age=timedelta(minutes=10), tx_id="tx_connu")

    def lomi_par_point_d_acces(session_id, tx_id):
        return {"statut": "pending"} if tx_id else lomi.LomiLimiteError(60)

    lire = _Lecteur(lomi_par_point_d_acces)
    premiere = _premiere_alerte(sf, lire, alertes, MAINTENANT, 3 * 60)
    assert premiere is not None and timedelta(hours=1) <= premiere - MAINTENANT < timedelta(hours=1, minutes=8)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1  # une par jour
    assert "1 paiement(s)" in [a for a in alertes if PERSISTANTE in a][0]  # seulement S, encore en attente
    assert any(a["tx_id"] == "tx_connu" for a in lire.appels)  # T a bien été relue
    assert paiement._LIMITE_DEBIT["lignes"] == {ligne_s.id}
    assert all(_en_base(sf, x)[0] == "pending" for x in (ligne_s, ligne_t))


def test_r6_lecture_reussie_de_la_ligne_du_429_clot_l_episode(sf, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, age=timedelta(hours=3))
    lire = _Lecteur(lomi.LomiLimiteError(60))
    _cadence(sf, lire, MAINTENANT, 70)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1
    lire.reponse = {"statut": "pending"}
    _cadence(sf, lire, MAINTENANT + timedelta(minutes=72), 6)  # la ligne redevient lisible
    assert not {"depuis", "cycles", "lignes"} & set(paiement._LIMITE_DEBIT)
    # Nouvel épisode le même jour : pas de seconde alerte ce jour-là ; le lendemain, une seule.
    lire.reponse = lomi.LomiLimiteError(60)
    _cadence(sf, lire, MAINTENANT + timedelta(minutes=80), 120)
    assert len([a for a in alertes if PERSISTANTE in a]) == 1
    _cadence(sf, lire, MAINTENANT.replace(hour=0, minute=0) + timedelta(days=1), 30)
    assert len([a for a in alertes if PERSISTANTE in a]) == 2
    assert _en_base(sf, p)[0] == "pending"


def test_r6_un_echec_autre_qu_un_429_n_ajoute_pas_la_ligne(sf, alertes):
    s = sf()
    t = _etablissement(s)
    a = _paiement(s, t, age=timedelta(minutes=10))
    b = _paiement(s, t, age=timedelta(minutes=12))
    lire = _Lecteur(lambda session_id, tx_id: lomi.LomiLimiteError(60) if session_id == a.provider_session_id
                    else lomi.LomiError("lomi a répondu HTTP 503"))
    for m in (0, 2, 4):
        paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=m), lecteur=lire)
    assert paiement._LIMITE_DEBIT["lignes"] == {a.id} and b.id not in paiement._LIMITE_DEBIT["lignes"]



# --- Revue, 7e passe : option payée par carte, retrouvée par le rattrapage ----------------------

def test_r7_option_par_carte_activee_par_le_rattrapage(sf, monkeypatch, alertes):
    """Le second paiement réel : option de 3 000 XOF par carte, webhook perdu. La liste
    (environment NULL) la trouve par notre `wapy_ref` (pas de checkoutSessionId), la
    relecture par identifiant (environment « test ») décide : activée une fois."""
    s = sf()
    fin = MAINTENANT + timedelta(days=9)
    t = _etablissement(s, statut="active", plan="essentiel", fin=fin)
    p = _paiement(s, t, kind="addon", plan="", addons=["suggestions"], amount=billing.ADDONS["suggestions"]["price"],
                  session_id="cs_carte", age=timedelta(minutes=8))
    p.wapy_ref = reel.CARTE_REF
    s.commit()
    vus = []

    def get(url, params=None, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        vus.append(chemin)
        if chemin == "/checkout-sessions/cs_carte":
            return _RepReelle(dict(reel.copie(reel.SESSION), checkout_session_id="cs_carte",
                                   metadata={"wapy_ref": reel.CARTE_REF}))
        if chemin == "/transactions":
            return _RepReelle(reel.liste([reel.en_liste(reel.CARTE), reel.en_liste(reel.TRANSACTION)]))
        if chemin == f"/transactions/{reel.CARTE_TX_ID}":
            return _RepReelle(reel.CARTE)
        raise AssertionError(f"chemin inattendu {chemin}")

    monkeypatch.setattr(requests, "get", get)
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, actives=1)
    assert vus == ["/checkout-sessions/cs_carte", "/transactions", f"/transactions/{reel.CARTE_TX_ID}"]
    v = sf()
    assert (v.get(models.Payment, p.id).status, v.get(models.Payment, p.id).provider_tx_id) == (
        "completed", reel.CARTE_TX_ID)
    assert v.get(models.Subscription, t.id).addons == ["suggestions"]
    v.close()
    assert alertes == []
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(minutes=3)) == VIDE  # une seule fois


def test_r7_rattrapage_mtn_relu_par_identifiant(sf, monkeypatch, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, age=timedelta(minutes=10))
    _lomi_reel(monkeypatch, {None: reel.liste([reel.en_liste(reel.TRANSACTION)])})
    assert paiement.rattraper(sf, now=MAINTENANT) == dict(VIDE, actives=1)
    assert RELECTURES == [reel.TX_ID]
    assert _en_base(sf, p)[:2] == ("completed", reel.TX_ID)
