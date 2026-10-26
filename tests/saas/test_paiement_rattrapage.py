"""Rattrapage des paiements lomi en attente : le filet de sécurité d'un webhook perdu."""
import asyncio
import hashlib
import hmac
import json
import logging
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
    monkeypatch.setattr(paiement, "_GARDES_SIGNALES", {}, raising=False)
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
    """Faux `lomi.lire_paiement` : rend `reponse` (dict, exception ou fonction), note les appels."""

    def __init__(self, reponse=None):
        self.appels = []
        self.reponse = reponse

    def __call__(self, session_id="", tx_id=""):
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
              tx_id=None, provider="lomi"):
    if amount is None:
        amount = billing.price_for(plan, addons) if kind == "subscription" else 5000
    if session_id == "auto":
        session_id = f"cs_{uuid.uuid4().hex[:10]}"
    p = models.Payment(tenant_id=tenant.id, provider=provider, kind=kind, plan=plan,
                       addons=list(addons or []), amount=amount, currency="XOF", status=status,
                       wapy_ref=uuid.uuid4().hex, provider_session_id=session_id,
                       provider_tx_id=tx_id, created_at=maintenant - age)
    s.add(p)
    s.commit()
    return p


def _lecture(p, **k):
    lu = {"statut": "completed", "montant": p.amount, "devise": "XOF", "ref": p.wapy_ref,
          "tx_id": "tx_1", "session_id": p.provider_session_id or ""}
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
    assert lire.appels == [{"session_id": "cs_A", "tx_id": ""}, {"session_id": "", "tx_id": "tx_B"}]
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
    p = _paiement(s, t, age=timedelta(hours=23, minutes=59))
    lire = _Lecteur(_lecture(p, **lecture_k))
    for _ in range(3):
        assert paiement.rattraper(sf, now=MAINTENANT, lecteur=lire) == VIDE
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
    for minutes in (0, 2, 4, 600):  # même journée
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
    assert paiement.rattraper(sf, now=MAINTENANT + timedelta(days=1), lecteur=lire) == dict(VIDE, actives=1)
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

@pytest.mark.parametrize("reglage", ["cle_absente", "secret_absent", "cle_live_en_sandbox"])
def test_rattrapage_lomi_non_configure_rend_zero_sans_appel(monkeypatch, journal, reglage):
    if reglage == "cle_absente":
        monkeypatch.delenv("LOMI_SECRET_KEY")
    elif reglage == "secret_absent":
        monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    else:
        monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")

    def usine():
        raise AssertionError("aucun accès à la base attendu")

    lire = _Lecteur(AssertionError("aucune relecture attendue"))
    assert paiement.rattraper(usine, now=MAINTENANT, lecteur=lire) == VIDE
    assert lire.appels == [] and journal == []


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
    lire.appels.clear()
    paiement.rattraper(sf, now=MAINTENANT, limite=3, lecteur=lire)
    assert [a["session_id"] for a in lire.appels] == [p.provider_session_id for p in par_age[:3]]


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
    monkeypatch.setattr(lomi, "lire_paiement", _Lecteur(_lecture(p)))
    client = TestClient(create_app(session_factory=sf))
    # Webhook traité d'abord, puis rattrapage : la ligne n'est plus en attente.
    assert _webhook(client, p).status_code == 200
    lire = _Lecteur(_lecture(p))
    assert paiement.rattraper(sf, now=maintenant, lecteur=lire) == VIDE
    assert lire.appels == []
    assert _en_base(sf, p) == ("completed", "tx_1", "active", fin + PERIODE)


def test_webhook_pendant_la_relecture_du_rattrapage_active_une_fois(sf, monkeypatch, chemin):
    maintenant, fin, p = _abonne(sf)
    monkeypatch.setattr(lomi, "lire_paiement", _Lecteur(_lecture(p)))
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
