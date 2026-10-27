"""Webhook lomi : signé (HMAC du corps brut), relu chez lomi, idempotent, échec fermé."""
import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import event as sa_event
from sqlalchemy.orm import sessionmaker

from saas import billing, lomi, models, paiement
from saas.app import create_app
from saas.db import Base, make_engine

WHSEC = "whsec_lomi_essai"
CLE = "lomi_sk_test_abc"
PERIODE = timedelta(days=billing.PERIOD_DAYS)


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
    monkeypatch.setattr(paiement, "_INDETERMINES", set(), raising=False)  # « une alerte par processus » : vierge par test
    # Mémoires « une fois par jour » et du rattrapage : vierges aussi, l'ordre des tests ne compte pas.
    for memoire in ("_AVERTIS", "_GARDES_SIGNALES", "_DERNIERS_ESSAIS", "_ERREURS_CONSECUTIVES",
                    "_ERREURS_SIGNALEES", "_ERREURS_JOURNALISEES", "_NON_CONCLUS", "_CLES_ABSENTES",
                    "_JOURNAUX_LIMITES"):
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
def client(sf):
    return TestClient(create_app(session_factory=sf))


class _Lomi:
    """Faux `lomi.lire_paiement_verifie` : rend `reponse` (dict, exception ou fonction), note les appels."""

    def __init__(self):
        self.appels = []
        self.reponse = None

    def __call__(self, session_id="", tx_id=""):
        self.appels.append({"session_id": session_id, "tx_id": tx_id})
        r = self.reponse(session_id=session_id, tx_id=tx_id) if callable(self.reponse) else self.reponse
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def lomi_lu(monkeypatch):
    faux = _Lomi()
    monkeypatch.setattr(lomi, "lire_paiement_verifie", faux)
    return faux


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


# --- Données ----------------------------------------------------------------

def _etablissement(s, statut="trial", plan="", addons=None, fin=None):
    t = models.Tenant(name="Chez Awa", slug=f"chez-awa-{uuid.uuid4().hex[:6]}")
    s.add(t)
    s.flush()
    s.add(models.Subscription(tenant_id=t.id, plan=plan, addons=list(addons or []),
                              status=statut, current_period_end=fin))
    s.commit()
    return t


def _paiement(s, tenant, kind="subscription", plan="pro", addons=None, amount=None,
              status="pending", session_id="cs_1", tx_id=None, environnement="sandbox"):
    if amount is None:
        amount = billing.price_for(plan, addons) if kind == "subscription" else 5000
    p = models.Payment(tenant_id=tenant.id, provider="lomi", kind=kind, plan=plan,
                       addons=list(addons or []), amount=amount, currency="XOF", status=status,
                       wapy_ref=uuid.uuid4().hex, provider_session_id=session_id,
                       provider_tx_id=tx_id, environnement=environnement)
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


def _maintenant(decalage=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=decalage)).isoformat()


def _enveloppe(event="PAYMENT_SUCCEEDED", event_id="evt_1", ref="", tx_id="tx_1", session_id="cs_1"):
    data = {}
    if tx_id:
        data["transaction_id"] = tx_id
    if session_id:
        data["checkout_session_id"] = session_id
    if ref:
        data["metadata"] = {"wapy_ref": ref}
    env = {"event": event, "timestamp": _maintenant(), "data": data, "lomi_environment": "test"}
    if event_id:
        env["id"] = event_id
    return env


def _signer(corps, secret=WHSEC):
    """HMAC-SHA256 hexadécimal des octets EXACTS envoyés."""
    return hmac.new(secret.encode(), corps, hashlib.sha256).hexdigest()


def _corps(enveloppe):
    return json.dumps(enveloppe, separators=(",", ":")).encode()


def _poster(client, corps, signature=None, horodatage=None, en_tetes=None):
    h = {"Content-Type": "application/json",
         "X-Lomi-Signature": _signer(corps) if signature is None else signature,
         "X-Lomi-Timestamp": _maintenant() if horodatage is None else horodatage}
    if en_tetes is not None:
        h = en_tetes
    return client.post("/webhook/lomi", content=corps, headers=h)


def _envoyer(client, enveloppe, **k):
    return _poster(client, _corps(enveloppe), **k)


def _rien_n_a_bouge(sf, p, t, statut_sub="trial", statut_paiement="pending"):
    v = sf()
    try:
        assert v.get(models.Payment, p.id).status == statut_paiement
        assert v.get(models.Subscription, t.id).status == statut_sub
        assert v.query(models.WebhookEvent).count() == 0
    finally:
        v.close()


# --- Signature, fraîcheur, configuration --------------------------------------

def test_webhook_signature_invalide_400(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    for signature in (_signer(corps, "autre_secret"), _signer(corps, ""), "0" * 64, "pas-hex", ""):
        r = _poster(client, corps, signature=signature)
        assert r.status_code == 400 and r.json()["detail"] == "Invalid signature"
    # En-tête de signature absent.
    r = _poster(client, corps, en_tetes={"Content-Type": "application/json", "X-Lomi-Timestamp": _maintenant()})
    assert r.status_code == 400 and r.json()["detail"] == "Invalid signature"
    assert lomi_lu.appels == []
    _rien_n_a_bouge(sf, p, t)


def test_webhook_corps_modifie_400(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    env = _enveloppe(ref=p.wapy_ref)
    corps = _corps(env)
    signature = _signer(corps)
    variantes = [
        json.dumps(env).encode(),            # re-sérialisé : même JSON, autres octets
        corps + b" ",                         # un octet ajouté
        corps[:-1],                           # un octet retiré
        corps.replace(b"tx_1", b"tx_2"),      # un octet changé
    ]
    for corps_modifie in variantes:
        assert corps_modifie != corps
        r = _poster(client, corps_modifie, signature=signature)
        assert r.status_code == 400 and r.json()["detail"] == "Invalid signature"
    assert lomi_lu.appels == []
    _rien_n_a_bouge(sf, p, t)


def test_webhook_horodatage_perime_400(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    # M1 : tolérance de 24 h (lomi rejoue ; l'id d'événement dédoublonne).
    for horodatage in (_maintenant(-86401), _maintenant(+86401), "pas une date", ""):
        r = _poster(client, corps, horodatage=horodatage)
        assert r.status_code == 400 and r.json()["detail"] == "Stale request"
    r = _poster(client, corps, en_tetes={"Content-Type": "application/json", "X-Lomi-Signature": _signer(corps)})
    assert r.status_code == 400 and r.json()["detail"] == "Stale request"
    assert lomi_lu.appels == []
    _rien_n_a_bouge(sf, p, t)


@pytest.mark.parametrize("reglage", ["secret_absent", "secret_blanc", "cle_absente", "cle_live_en_sandbox"])
def test_webhook_sans_secret_configure_refuse(sf, client, lomi_lu, alertes, monkeypatch, reglage):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    if reglage == "secret_absent":
        monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    elif reglage == "secret_blanc":
        monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "   ")
    elif reglage == "cle_absente":
        monkeypatch.delenv("LOMI_SECRET_KEY")
    else:
        monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    # Échec fermé : ni la bonne signature, ni une signature à secret vide ne passent.
    for signature in (_signer(corps), _signer(corps, ""), _signer(corps, "   ")):
        r = _poster(client, corps, signature=signature)
        assert r.status_code == 503
    assert lomi_lu.appels == [] and alertes == []
    _rien_n_a_bouge(sf, p, t)


def test_webhook_secret_entoure_d_espaces_verifie_quand_meme(sf, client, lomi_lu, monkeypatch):
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", f"  {WHSEC} \n")
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    assert _envoyer(client, _enveloppe(ref=p.wapy_ref)).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


@pytest.mark.parametrize("corps", [b"{pas du json", b"\xff\xfe\x00\x01", b""])
def test_webhook_json_invalide_400(sf, client, lomi_lu, corps):
    r = _poster(client, corps)
    assert r.status_code == 400 and r.json()["detail"] == "Invalid JSON"
    assert lomi_lu.appels == []
    assert sf().query(models.WebhookEvent).count() == 0


# --- Traitement ---------------------------------------------------------------

def test_webhook_succes_active_une_fois_et_repond_200(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, plan="pro", addons=["voice"])
    lomi_lu.reponse = _lecture(p, tx_id="tx_9")
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref, tx_id="tx_9"))
    assert r.status_code == 200 and r.json() == {"received": True}
    # Relu chez lomi par la transaction CERTAINE du corps signé (I2) : seule la
    # transaction prouve l'encaissement.
    assert lomi_lu.appels == [{"session_id": "cs_1", "tx_id": "tx_9"}]
    v = sf()
    pay = v.get(models.Payment, p.id)
    assert (pay.status, pay.provider_tx_id) == ("completed", "tx_9")
    sub = v.get(models.Subscription, t.id)
    assert (sub.status, sub.plan, sub.addons) == ("active", "pro", ["voice"])
    ev = v.get(models.WebhookEvent, "evt_1")
    assert ev is not None and ev.provider == "lomi"
    assert alertes == []


def test_webhook_rejoue_cinq_fois_une_seule_activation(sf, client, lomi_lu):
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, plan="pro")
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    for _ in range(5):
        r = _poster(client, corps)
        assert r.status_code == 200 and r.json() == {"received": True}
    assert len(lomi_lu.appels) == 1  # les rejeux sont écartés par l'id d'événement
    v = sf()
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.query(models.WebhookEvent).count() == 1
    v.close()

    # La même notification sous de nouveaux identifiants : ligne déjà tranchée, rien
    # de réappliqué, et pas même de relecture.
    for i in range(4):
        assert _envoyer(client, _enveloppe(event_id=f"evt_bis_{i}", ref=p.wapy_ref)).status_code == 200
    v = sf()
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.get(models.Payment, p.id).status == "completed"
    assert len(lomi_lu.appels) == 1


def test_webhook_reference_inconnue_200_sans_activation_et_alerte(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    # Référence inconnue (et caractères HTML : l'alerte part en mode HTML).
    r = _envoyer(client, _enveloppe(ref="ref<inconnue>", tx_id="tx_x", session_id="cs_x"))
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_lu.appels == []
    assert len(alertes) == 1 and "non rapproché" in alertes[0]
    assert "ref&lt;inconnue&gt;" in alertes[0] and "<inconnue>" not in alertes[0]
    assert WHSEC not in alertes[0] and CLE not in alertes[0]
    _rien_n_a_bouge(sf, p, t)

    # Une référence connue d'une ligne GeniusPay ne rapproche pas un événement lomi.
    s.add(models.Payment(tenant_id=t.id, provider="geniuspay", reference="GP-1", wapy_ref="ref_gp",
                         amount=24900, status="pending"))
    s.commit()
    assert _envoyer(client, _enveloppe(event_id="evt_gp", ref="ref_gp", tx_id="", session_id="")).status_code == 200
    assert len(alertes) == 2 and lomi_lu.appels == []

    # Identifiants contradictoires : référence inconnue mais session d'une ligne existante.
    assert _envoyer(client, _enveloppe(event_id="evt_c", ref="autre_ref", tx_id="", session_id="cs_1")).status_code == 200
    assert len(alertes) == 3 and lomi_lu.appels == []

    # Un échec non rapproché n'est que journalisé (revue, 2e passe : bruit), rien n'est écrit.
    assert _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref="inconnue")).status_code == 200
    assert len(alertes) == 3
    _rien_n_a_bouge(sf, p, t)


def test_webhook_lecture_impossible_500_et_evenement_non_enregistre(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = lomi.LomiError("lomi injoignable (Timeout)")
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    r = _poster(client, corps)
    assert r.status_code == 500
    _rien_n_a_bouge(sf, p, t)
    # I1 : succès signé non conclu -> alerte immédiate, identifiants seulement.
    assert len(alertes) == 1 and f"n°{p.id}" in alertes[0] and "Chez Awa" not in alertes[0]
    assert CLE not in alertes[0] and WHSEC not in alertes[0]
    assert _poster(client, corps).status_code == 500
    assert len(alertes) == 1  # une fois par paiement et par jour

    # lomi rejoue la même livraison : cette fois la relecture répond.
    lomi_lu.reponse = _lecture(p)
    r = _poster(client, corps)
    assert r.status_code == 200 and r.json() == {"received": True}
    v = sf()
    assert v.get(models.Payment, p.id).status == "completed"
    assert v.get(models.Subscription, t.id).status == "active"
    assert v.get(models.WebhookEvent, "evt_1") is not None
    assert len(lomi_lu.appels) == 3


@pytest.mark.parametrize("evenement", ["SUBSCRIPTION_CREATED", "CUSTOMER_CREATED", ""])
def test_webhook_evenement_inconnu_200(sf, client, lomi_lu, alertes, journal, evenement):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    r = _envoyer(client, _enveloppe(event=evenement, event_id="evt_x", ref=p.wapy_ref))
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_lu.appels == [] and alertes == []
    _rien_n_a_bouge(sf, p, t)
    assert any("ignoré" in ligne for ligne in journal)


def test_webhook_retrouve_le_paiement_par_session_puis_par_transaction(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    # Pas de référence dans l'événement : la session suffit.
    p = _paiement(s, t, session_id="cs_A")
    lomi_lu.reponse = _lecture(p, tx_id="tx_A")
    r = _envoyer(client, _enveloppe(event_id="evt_A", ref="", session_id="cs_A", tx_id="tx_A"))
    assert r.status_code == 200
    assert lomi_lu.appels == [{"session_id": "cs_A", "tx_id": "tx_A"}]
    assert sf().get(models.Payment, p.id).status == "completed"

    # Ni référence ni session : l'identifiant de transaction déjà noté sur la ligne
    # (rapproché : événement noté, aucune alerte « non rapproché »).
    q = _paiement(s, t, kind="addon", addons=["booking"], session_id="cs_B", tx_id="tx_B")
    r = _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_B", ref="", session_id="", tx_id="tx_B"))
    assert r.status_code == 200
    v = sf()
    assert v.get(models.WebhookEvent, "evt_B") is not None
    assert v.get(models.Payment, q.id).status == "pending"
    assert alertes == []


def test_webhook_relit_par_transaction_sinon_par_session(sf, client, lomi_lu, alertes):
    """I2 : la transaction certaine du corps signé, sinon celle de la ligne, sinon la
    session (lue seulement pour y trouver la transaction)."""
    s = sf()
    t = _etablissement(s)
    # Transaction certaine dans l'événement : relue telle quelle.
    p1 = _paiement(s, t, session_id="cs_1")
    lomi_lu.reponse = _lecture(p1, tx_id="tx_evt")
    assert _envoyer(client, _enveloppe(event_id="e1", ref=p1.wapy_ref, tx_id="tx_evt")).status_code == 200
    assert lomi_lu.appels[-1] == {"session_id": "cs_1", "tx_id": "tx_evt"}
    # ...même quand la ligne n'a pas de session...
    p2 = _paiement(s, t, session_id=None, tx_id="tx_ligne_2")
    lomi_lu.reponse = _lecture(p2, tx_id="tx_evt_2")
    assert _envoyer(client, _enveloppe(event_id="e2", ref=p2.wapy_ref, tx_id="tx_evt_2", session_id="")).status_code == 200
    assert lomi_lu.appels[-1] == {"session_id": "", "tx_id": "tx_evt_2"}
    # ...sinon la transaction déjà notée sur la ligne...
    p3 = _paiement(s, t, session_id=None, tx_id="tx_ligne_3")
    lomi_lu.reponse = _lecture(p3, tx_id="tx_ligne_3")
    assert _envoyer(client, _enveloppe(event_id="e3", ref=p3.wapy_ref, tx_id="", session_id="")).status_code == 200
    assert lomi_lu.appels[-1] == {"session_id": "", "tx_id": "tx_ligne_3"}
    # ...sinon la session (de la ligne, à défaut celle de l'événement).
    p4 = _paiement(s, t, session_id=None)
    lomi_lu.reponse = _lecture(p4, tx_id="tx_4")
    assert _envoyer(client, _enveloppe(event_id="e4", ref=p4.wapy_ref, tx_id="", session_id="cs_4")).status_code == 200
    assert lomi_lu.appels[-1] == {"session_id": "cs_4", "tx_id": ""}
    # Transaction seulement devinée (objet sans marqueur de type) : jamais relue telle quelle.
    p6 = _paiement(s, t, session_id="cs_6")
    lomi_lu.reponse = _lecture(p6, tx_id="tx_6")
    devinee = {"id": "e6", "event": "PAYMENT_SUCCEEDED", "timestamp": _maintenant(),
               "data": {"id": "obj_sans_type", "metadata": {"wapy_ref": p6.wapy_ref}}}
    assert _envoyer(client, devinee).status_code == 200
    assert lomi_lu.appels[-1] == {"session_id": "cs_6", "tx_id": ""}
    v = sf()
    assert [v.get(models.Payment, p.id).status for p in (p1, p2, p3, p4, p6)] == ["completed"] * 5
    v.close()
    assert alertes == []

    # Aucun identifiant lomi connu : impossible de relire, rien d'appliqué, opérateur prévenu.
    p5 = _paiement(s, t, session_id=None)
    n = len(lomi_lu.appels)
    r = _envoyer(client, _enveloppe(event_id="e5", ref=p5.wapy_ref, tx_id="", session_id=""))
    assert r.status_code == 200 and len(lomi_lu.appels) == n
    assert len(alertes) == 1 and p5.wapy_ref in alertes[0]
    v = sf()
    assert v.get(models.Payment, p5.id).status == "pending"
    assert v.get(models.WebhookEvent, "e5") is None


# --- Relecture incomplète, en attente ou non conforme (I1, M1, M7) ---------------

@pytest.mark.parametrize("champ, valeur", [("ref", ""), ("montant", 0), ("devise", "")])
def test_webhook_relecture_incomplete_500_reste_en_attente_et_alerte_une_fois(
        sf, client, lomi_lu, alertes, champ, valeur):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p, **{champ: valeur})
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    for _ in range(3):
        assert _poster(client, corps).status_code == 500  # lomi rejouera ; le rattrapage aussi
        _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and p.wapy_ref in alertes[0]
    # Relecture enfin complète : la même livraison active.
    lomi_lu.reponse = _lecture(p)
    assert _poster(client, corps).status_code == 200
    v = sf()
    assert v.get(models.Payment, p.id).status == "completed"
    assert v.get(models.WebhookEvent, "evt_1") is not None


@pytest.mark.parametrize("statut", ["pending", "held", "inconnu"])
def test_webhook_relecture_en_attente_500_sans_noter_l_evenement(sf, client, lomi_lu, alertes, statut):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p, statut=statut)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    for _ in range(3):
        assert _poster(client, corps).status_code == 500
    _rien_n_a_bouge(sf, p, t)
    # I1 : `pending` est l'attente normale (rien à signaler) ; `held` ou un statut
    # inconnu après un succès signé : alerte immédiate, une fois par jour.
    if statut == "pending":
        assert alertes == []
    else:
        assert len(alertes) == 1 and f"n°{p.id}" in alertes[0] and statut in alertes[0]
    lomi_lu.reponse = _lecture(p)
    assert _poster(client, corps).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


@pytest.mark.parametrize("champ, valeur", [("ref", "autre_reference"), ("devise", "EUR")])
def test_webhook_relecture_differente_est_anomalie(sf, client, lomi_lu, alertes, champ, valeur):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p, **{champ: valeur})
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref))
    assert r.status_code == 200
    v = sf()
    assert v.get(models.Payment, p.id).status == "anomalie"
    assert v.get(models.Subscription, t.id).status == "trial"
    assert v.get(models.WebhookEvent, "evt_1") is not None
    assert len(alertes) == 1 and "anomalie" in alertes[0]


def test_webhook_livraison_en_attente_ne_fait_pas_perdre_l_activation_concurrente(sf, client, lomi_lu):
    """Livraison A relue `completed` ; pendant sa relecture, la livraison B du même
    événement lit encore `pending`. B ne doit pas noter l'événement : sinon le
    commit de A heurterait l'unicité et l'activation serait annulée."""
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, plan="pro")
    bonne = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    codes_b = []

    def lecture(**k):
        if len(lomi_lu.appels) == 1:           # A : la livraison B arrive pendant sa relecture
            codes_b.append(_poster(client, corps).status_code)
            return bonne
        return dict(bonne, statut="pending")   # B : lomi ne montre pas encore le paiement

    lomi_lu.reponse = lecture
    assert _poster(client, corps).status_code == 200
    assert codes_b == [500]
    v = sf()
    assert v.get(models.Payment, p.id).status == "completed"
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.get(models.WebhookEvent, "evt_1") is not None


def test_webhook_ligne_tranchee_autre_transaction_alerte_double_debit(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, status="completed", tx_id="tx_paye")
    # Même transaction sous un nouvel identifiant d'événement : rien à signaler.
    assert _envoyer(client, _enveloppe(event_id="evt_a", ref=p.wapy_ref, tx_id="tx_paye")).status_code == 200
    assert alertes == []
    # Autre transaction pour une ligne déjà payée : possible double débit.
    r = _envoyer(client, _enveloppe(event_id="evt_b", ref=p.wapy_ref, tx_id="tx_autre"))
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_lu.appels == []
    assert len(alertes) == 1 and "double débit possible" in alertes[0]
    assert "tx_autre" in alertes[0] and "tx_paye" in alertes[0] and "Chez Awa" not in alertes[0]
    v = sf()
    assert v.get(models.Payment, p.id).status == "completed"
    assert v.get(models.WebhookEvent, "evt_b") is not None
    v.close()
    # Rejeu du même événement : dédoublonné, pas de seconde alerte.
    assert _envoyer(client, _enveloppe(event_id="evt_b", ref=p.wapy_ref, tx_id="tx_autre")).status_code == 200
    assert len(alertes) == 1


# --- Transaction notée après une relecture par session (N1) ----------------------

def test_webhook_relecture_par_session_sans_transaction_note_celle_de_l_evenement(sf, client, lomi_lu, alertes):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, session_id="cs_1")
    ident = p.id
    # L'objet session relu chez lomi ne porte pas de `transaction_id`.
    lomi_lu.reponse = _lecture(p, tx_id="")
    assert _envoyer(client, _enveloppe(event_id="evt_ok", ref=p.wapy_ref, tx_id="tx_evt")).status_code == 200
    assert lomi_lu.appels == [{"session_id": "cs_1", "tx_id": "tx_evt"}]
    v = sf()
    assert (v.get(models.Payment, ident).status, v.get(models.Payment, ident).provider_tx_id) == ("completed", "tx_evt")
    v.close()
    assert alertes == []

    # La garde « double débit » fonctionne donc pour ce paiement...
    assert _envoyer(client, _enveloppe(event_id="evt_2", ref=p.wapy_ref, tx_id="tx_autre")).status_code == 200
    assert len(alertes) == 1 and "double débit possible" in alertes[0]
    # ...et un remboursement qui ne cite que la transaction est rapproché.
    r = _envoyer(client, _enveloppe(event="REFUND_COMPLETED", event_id="evt_r", ref="", session_id="", tx_id="tx_evt"))
    assert r.status_code == 200
    assert len(alertes) == 2 and f"n°{ident}" in alertes[1] and "non rapproché" not in alertes[1]


def test_webhook_transaction_devinee_ou_douteuse_jamais_notee(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    # Identifiant d'un objet sans marqueur de type : rien ne dit que c'est une transaction.
    p = _paiement(s, t, session_id="cs_1")
    lomi_lu.reponse = _lecture(p, tx_id="")
    devinee = {"id": "evt_g", "event": "PAYMENT_SUCCEEDED", "timestamp": _maintenant(),
               "data": {"id": "obj_sans_type", "metadata": {"wapy_ref": p.wapy_ref}}}
    assert _envoyer(client, devinee).status_code == 200
    # Identifiant hors format (trop long) : jamais écrit en base.
    q = _paiement(s, t, session_id="cs_2")
    lomi_lu.reponse = _lecture(q, tx_id="")
    assert _envoyer(client, _enveloppe(event_id="evt_l", ref=q.wapy_ref, tx_id="t" * 200, session_id="cs_2")).status_code == 200
    v = sf()
    assert [(v.get(models.Payment, x.id).status, v.get(models.Payment, x.id).provider_tx_id) for x in (p, q)] == [
        ("completed", None), ("completed", None)]


@pytest.mark.parametrize("tx", ["t" * 200, "tx 1", "tx_1\n"])
def test_webhook_transaction_relue_hors_format_jamais_enregistree(sf, client, lomi_lu, tx):
    # Colonne de 120 caractères : un identifiant plus long ferait échouer le commit
    # (DataError sur PostgreSQL) et lomi rejouerait sans fin. Activation quand même.
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p, tx_id=tx)
    assert _envoyer(client, _enveloppe(ref=p.wapy_ref, tx_id="")).status_code == 200
    v = sf()
    pay = v.get(models.Payment, p.id)
    assert (pay.status, pay.provider_tx_id) == ("completed", None)
    assert v.get(models.Subscription, t.id).status == "active"


def test_webhook_transaction_deja_connue_jamais_remplacee(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, session_id="cs_1", tx_id="tx_ancien")
    lomi_lu.reponse = _lecture(p, tx_id="")
    assert _envoyer(client, _enveloppe(ref=p.wapy_ref, tx_id="tx_evt")).status_code == 200
    v = sf()
    assert (v.get(models.Payment, p.id).status, v.get(models.Payment, p.id).provider_tx_id) == ("completed", "tx_ancien")


# --- Succès annoncé, relecture en échec (O3) --------------------------------------

@pytest.mark.parametrize("statut", ["failed", "expired"])
def test_webhook_succes_annonce_mais_relu_en_echec_alerte_signaux_contradictoires(
        sf, client, lomi_lu, monkeypatch, statut):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    ident = p.id
    vus = []

    def envoyer(texte, *a, **k):
        autre = sf()
        vus.append((texte, autre.get(models.Payment, ident).status,
                    autre.get(models.WebhookEvent, "evt_1") is not None))
        autre.close()
        return True

    monkeypatch.setattr(paiement.telegram, "envoyer", envoyer)
    lomi_lu.reponse = _lecture(p, statut=statut)
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref))
    assert r.status_code == 200 and r.json() == {"received": True}
    assert len(vus) == 1
    texte, statut_en_base, evenement_note = vus[0]
    assert statut_en_base == statut and evenement_note  # envoyée après le commit
    assert "signaux contradictoires" in texte and "PAYMENT_SUCCEEDED" in texte and f"n°{ident}" in texte
    assert p.wapy_ref not in texte and "Chez Awa" not in texte  # événement et n° de paiement seulement
    assert sf().get(models.Subscription, t.id).status == "trial"


# --- Remboursements et litiges (M2) ----------------------------------------------

@pytest.mark.parametrize("evenement", ["REFUND_COMPLETED", "DISPUTE_CREATED"])
def test_webhook_remboursement_ou_litige_alerte_apres_commit(sf, client, lomi_lu, monkeypatch, evenement):
    s = sf()
    t = _etablissement(s, statut="active", plan="pro")
    p = _paiement(s, t, status="completed", tx_id="tx_1")
    ident = p.id
    vus = []

    def envoyer(texte, *a, **k):
        autre = sf()
        vus.append((texte, autre.get(models.WebhookEvent, "evt_r") is not None))
        autre.close()
        return True

    monkeypatch.setattr(paiement.telegram, "envoyer", envoyer)
    corps = _corps(_enveloppe(event=evenement, event_id="evt_r", ref=p.wapy_ref))
    for _ in range(3):
        r = _poster(client, corps)
        assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_lu.appels == []
    assert len(vus) == 1  # dédoublonné par l'id d'événement
    texte, evenement_note = vus[0]
    assert evenement_note  # envoyée après le commit
    assert evenement in texte and f"n°{ident}" in texte
    v = sf()
    assert v.get(models.Payment, ident).status == "completed"  # aucun changement d'état
    assert v.get(models.Subscription, t.id).status == "active"

    # Non rapproché : signalé quand même, sans numéro de paiement.
    vus.clear()
    assert _envoyer(client, _enveloppe(event=evenement, event_id="evt_r2", ref="inconnue")).status_code == 200
    assert len(vus) == 1 and evenement in vus[0][0] and "non rapproché" in vus[0][0]
    assert sf().get(models.WebhookEvent, "evt_r2") is not None


# --- Taille du corps (M5) ---------------------------------------------------------

def test_webhook_corps_trop_gros_413_avant_toute_signature(sf, client, lomi_lu, monkeypatch):
    calculs = []
    vraie = lomi.verifier_signature
    monkeypatch.setattr(lomi, "verifier_signature", lambda *a: calculs.append(1) or vraie(*a))
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    enveloppe = _enveloppe(ref=p.wapy_ref)
    enveloppe["data"]["description"] = "x" * (1024 * 1024)
    gros = _corps(enveloppe)
    assert len(gros) > 1024 * 1024
    # Longueur annoncée (Content-Length).
    r = _poster(client, gros)
    assert r.status_code == 413
    # Longueur réelle, sans Content-Length (envoi par morceaux).
    def morceaux():
        for i in range(0, len(gros), 65536):
            yield gros[i:i + 65536]

    r = client.post("/webhook/lomi", content=morceaux(),
                    headers={"Content-Type": "application/json", "X-Lomi-Signature": _signer(gros),
                             "X-Lomi-Timestamp": _maintenant()})
    assert r.status_code == 413
    assert calculs == [] and lomi_lu.appels == []
    _rien_n_a_bouge(sf, p, t)
    # Corps de taille ordinaire : traité normalement.
    assert _envoyer(client, _enveloppe(ref=p.wapy_ref)).status_code == 200
    assert calculs == [1]


def _asgi_post(app, chemin, corps, en_tetes):
    """Requête ASGI brute : le TestClient réencode les en-têtes en UTF-8, alors
    qu'uvicorn transmet les octets tels quels (Starlette les lit en latin-1)."""
    import asyncio

    messages, lu = [], [False]

    async def recevoir():
        if not lu[0]:
            lu[0] = True
            return {"type": "http.request", "body": corps, "more_body": False}
        return {"type": "http.disconnect"}

    async def envoyer(m):
        messages.append(m)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "scheme": "http", "path": chemin, "raw_path": chemin.encode(), "query_string": b"",
             "root_path": "", "headers": en_tetes, "client": ("127.0.0.1", 1234),
             "server": ("testserver", 80)}
    asyncio.run(app(scope, recevoir, envoyer))
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


@pytest.mark.parametrize("annoncee", [b"\xb2", b"\xb9\xb2\xb3"])  # « ² », « ¹²³ » : isdigit() vrai, int() échoue
def test_webhook_longueur_annoncee_non_ascii_sans_erreur_500(sf, client, lomi_lu, annoncee):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    statut = _asgi_post(client.app, "/webhook/lomi", corps, [
        (b"content-type", b"application/json"), (b"content-length", annoncee),
        (b"x-lomi-signature", _signer(corps).encode()), (b"x-lomi-timestamp", _maintenant().encode())])
    assert statut == 200  # longueur réelle contrôlée, traitement normal
    assert sf().get(models.Payment, p.id).status == "completed"


def test_webhook_montant_different_anomalie_et_alerte_apres_commit(sf, client, lomi_lu, monkeypatch):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    ident = p.id
    vus = []

    def envoyer(texte, *a, **k):
        # Au moment où l'alerte part, l'issue et l'événement sont déjà validés en base.
        autre = sf()
        vus.append((texte, autre.get(models.Payment, ident).status,
                    autre.get(models.WebhookEvent, "evt_1") is not None))
        autre.close()
        return True

    monkeypatch.setattr(paiement.telegram, "envoyer", envoyer)
    lomi_lu.reponse = _lecture(p, montant=p.amount - 2)  # 1 XOF d'écart est toléré (arrondi des frais)
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref))
    assert r.status_code == 200
    assert len(vus) == 1
    texte, statut, evenement_note = vus[0]
    assert statut == "anomalie" and evenement_note
    assert "Chez Awa" in texte
    assert sf().get(models.Subscription, t.id).status == "trial"


@pytest.mark.parametrize("notre_lecture_conforme", [True, False])
def test_webhook_doublon_concurrent_200_une_seule_activation(sf, client, lomi_lu, alertes, notre_lecture_conforme):
    """Deux livraisons du même événement en parallèle : pendant notre relecture,
    l'autre valide l'activation ET l'événement. Notre commit heurte l'unicité de
    `webhook_events` : rollback, 200, rien d'appliqué deux fois, et aucune alerte
    issue de la transaction annulée."""
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, plan="pro")
    ident = p.id
    bonne = _lecture(p)

    def concurrente(**k):
        autre = sf()
        q = autre.get(models.Payment, ident)
        assert paiement.traiter_lecture(autre, q, bonne) == "completed"
        autre.add(models.WebhookEvent(id="evt_1", provider="lomi"))
        autre.commit()
        autre.close()
        return bonne if notre_lecture_conforme else dict(bonne, montant=1)

    lomi_lu.reponse = concurrente
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref))
    assert r.status_code == 200 and r.json() == {"received": True}
    v = sf()
    assert v.get(models.Payment, ident).status == "completed"
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.query(models.WebhookEvent).count() == 1
    assert alertes == []


def test_webhook_conflit_d_unicite_500_alerte_et_rien_d_enregistre(sf, client, lomi_lu, alertes):
    # lomi rend pour ce paiement une transaction déjà notée sur une autre ligne :
    # rien n'est validé (ni activation ni événement), l'opérateur est prévenu.
    s = sf()
    t = _etablissement(s)
    _paiement(s, t, session_id="cs_A", tx_id="tx_dup", status="completed")
    p = _paiement(s, t, session_id="cs_B")
    lomi_lu.reponse = _lecture(p, tx_id="tx_dup")
    r = _envoyer(client, _enveloppe(ref=p.wapy_ref, tx_id="tx_dup", session_id="cs_B"))
    assert r.status_code == 500
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "non enregistré" in alertes[0]


def test_webhook_ligne_tenue_ailleurs_500_sans_noter_l_evenement(sf, client, lomi_lu, monkeypatch):
    # PostgreSQL, SKIP LOCKED : un autre traitement tient la ligne. Noter l'événement
    # ici pourrait faire échouer, par unicité, le commit de celui qui active.
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    tenue = [True]
    vrai = paiement._verrouiller
    monkeypatch.setattr(paiement, "_verrouiller", lambda s, payment: None if tenue[0] else vrai(s, payment))
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    assert _poster(client, corps).status_code == 500
    _rien_n_a_bouge(sf, p, t)
    tenue[0] = False  # le verrou est libéré ; lomi rejoue
    assert _poster(client, corps).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


def test_webhook_sans_identifiant_d_evenement_reste_idempotent(sf, client, lomi_lu):
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, plan="pro")
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(event_id="", ref=p.wapy_ref))
    for _ in range(3):
        assert _poster(client, corps).status_code == 200
    v = sf()
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.query(models.WebhookEvent).count() == 0


def test_webhook_identifiant_d_evenement_trop_long_est_condense(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(event_id="e" * 300, ref=p.wapy_ref))
    assert _poster(client, corps).status_code == 200
    assert _poster(client, corps).status_code == 200
    v = sf()
    cles = [e.id for e in v.query(models.WebhookEvent).all()]
    assert len(cles) == 1 and len(cles[0]) <= 120
    assert len(lomi_lu.appels) == 1


# --- PAYMENT_FAILED -------------------------------------------------------------

def test_webhook_echec_note_l_evenement_et_laisse_la_ligne_en_attente(sf, client, lomi_lu):
    # La ligne n'est fermée que d'après une relecture (rattrapage) : un échec de
    # tentative ne la sort pas du rattrapage, une nouvelle tentative peut aboutir.
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    corps = _corps(_enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref=p.wapy_ref))
    for _ in range(2):
        assert _poster(client, corps).status_code == 200
    assert lomi_lu.appels == []
    v = sf()
    assert v.get(models.Payment, p.id).status == "pending"
    assert v.get(models.Subscription, t.id).status == "trial"
    assert v.get(models.WebhookEvent, "evt_f") is not None
    v.close()


def test_webhook_echec_puis_succes_active_apres_relecture(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    assert _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref=p.wapy_ref)).status_code == 200
    lomi_lu.reponse = _lecture(p, tx_id="tx_ok")
    assert _envoyer(client, _enveloppe(event_id="evt_ok", ref=p.wapy_ref, tx_id="tx_ok")).status_code == 200
    assert lomi_lu.appels == [{"session_id": "cs_1", "tx_id": "tx_ok"}]
    v = sf()
    assert (v.get(models.Payment, p.id).status, v.get(models.Payment, p.id).provider_tx_id) == ("completed", "tx_ok")
    assert v.get(models.Subscription, t.id).status == "active"


@pytest.mark.parametrize("statut", ["pending", "completed", "anomalie", "deja_inclus", "failed", "expired", "refunded"])
def test_webhook_echec_ne_reecrit_jamais_un_statut_definitif(sf, client, lomi_lu, statut):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, status=statut)
    r = _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref=p.wapy_ref))
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_lu.appels == []
    v = sf()
    assert v.get(models.Payment, p.id).status == statut
    assert v.get(models.WebhookEvent, "evt_f") is not None


def test_webhook_echec_n_ecrit_jamais_la_ligne_de_paiement(sf, client, lomi_lu):
    """Aucune écriture sur `payments` : un succès concurrent ne peut pas être écrasé."""
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    eng = s.get_bind()
    ecritures = []

    def avant(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith(("UPDATE PAYMENTS", "DELETE FROM PAYMENTS")):
            ecritures.append(statement)

    sa_event.listen(eng, "before_cursor_execute", avant)
    try:
        r = _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref=p.wapy_ref))
    finally:
        sa_event.remove(eng, "before_cursor_execute", avant)
    assert r.status_code == 200 and ecritures == []
    assert sf().get(models.WebhookEvent, "evt_f") is not None


# --- Journaux -------------------------------------------------------------------

def test_webhook_ne_journalise_ni_secret_ni_corps(sf, client, lomi_lu, journal):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    marqueur = "MARQUEUR-CORPS-7f3a"
    env = _enveloppe(ref=p.wapy_ref)
    env["data"]["description"] = marqueur
    corps = _corps(env)
    _poster(client, corps, signature="0" * 64)                 # signature invalide
    _poster(client, corps, horodatage=_maintenant(-90000))     # périmé (plus de 24 h)
    lomi_lu.reponse = lomi.LomiError("lomi a répondu HTTP 503")
    assert _poster(client, corps).status_code == 500           # relecture impossible
    lomi_lu.reponse = _lecture(p, montant=1)
    assert _poster(client, corps).status_code == 200           # anomalie
    inconnu = _enveloppe(event_id="evt_i", ref="inconnue")
    inconnu["data"]["description"] = marqueur
    assert _envoyer(client, inconnu).status_code == 200        # non rapproché
    assert journal
    for ligne in journal:
        assert WHSEC not in ligne and CLE not in ligne and marqueur not in ligne


# --- Environnement de la ligne (C1) -----------------------------------------------

def _live(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_API_BASE", "https://api.lomi.example")


@pytest.mark.parametrize("ligne, courant", [("sandbox", "live"), ("live", "sandbox"), (None, "sandbox"),
                                            (None, "live")])
@pytest.mark.parametrize("evenement", ["PAYMENT_SUCCEEDED", "PAYMENT_FAILED"])
def test_webhook_ligne_d_un_autre_environnement_rien_d_active_une_alerte(
        sf, client, lomi_lu, alertes, monkeypatch, ligne, courant, evenement):
    if courant == "live":
        _live(monkeypatch)
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, environnement=ligne)
    lomi_lu.reponse = _lecture(p)
    for i in range(3):
        r = _envoyer(client, _enveloppe(event=evenement, event_id=f"evt_{i}", ref=p.wapy_ref))
        assert r.status_code == 200 and r.json() == {"received": True}  # pas de boucle de rejeu
    assert lomi_lu.appels == []
    _rien_n_a_bouge(sf, p, t)  # ni activation, ni changement, ni événement noté
    assert len(alertes) == 1 and f"n°{p.id}" in alertes[0] and "environnement" in alertes[0]
    assert WHSEC not in alertes[0] and CLE not in alertes[0]


@pytest.mark.parametrize("annonce, courant, motif", [
    ("test", "live", "contredit"), ("sandbox", "live", "contredit"),
    ("production", "sandbox", "contredit"), ("LIVE", "sandbox", "contredit"),
    ("staging", "sandbox", "inconnu"),
])
def test_webhook_lomi_environment_contradictoire_journalise_sans_reagir(
        sf, client, lomi_lu, journal, monkeypatch, annonce, courant, motif):
    if courant == "live":
        _live(monkeypatch)
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, environnement=courant)
    lomi_lu.reponse = _lecture(p)
    env = _enveloppe(ref=p.wapy_ref)
    env["lomi_environment"] = annonce
    assert _envoyer(client, env).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"  # aucune réaction
    lignes = [ligne for ligne in journal if "lomi_environment" in ligne]
    assert len(lignes) == 1 and motif in lignes[0]


@pytest.mark.parametrize("annonce, courant", [("test", "sandbox"), ("sandbox", "sandbox"),
                                              ("production", "live"), ("live", "live"), (None, "sandbox")])
def test_webhook_lomi_environment_coherent_rien_a_journaliser(
        sf, client, lomi_lu, journal, monkeypatch, annonce, courant):
    if courant == "live":
        _live(monkeypatch)
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, environnement=courant)
    lomi_lu.reponse = _lecture(p)
    env = _enveloppe(ref=p.wapy_ref)
    if annonce is None:
        env.pop("lomi_environment")
    else:
        env["lomi_environment"] = annonce
    assert _envoyer(client, env).status_code == 200
    assert not [ligne for ligne in journal if "lomi_environment" in ligne]


# --- La session n'est pas une preuve (I2) -------------------------------------------

class _Rep:
    def __init__(self, d, status=200):
        self._d, self.status_code = d, status

    def json(self):
        return self._d


def test_webhook_session_completed_sans_transaction_n_active_pas(sf, client, monkeypatch, alertes):
    """Bout en bout avec le vrai `lire_paiement_verifie` : une session « completed »
    qui répète nos montant, devise et référence ne prouve rien sans transaction."""
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, session_id="cs_1")
    monkeypatch.setattr(lomi, "lire_paiement", lambda **k: (_ for _ in ()).throw(
        AssertionError("lire_paiement ne doit plus servir au webhook")))
    # Formats confirmés sur le sandbox (27/10/2026) : la session ne donne pas sa
    # transaction ; celle-ci est cherchée dans la liste, par metadata.checkoutSessionId.
    reponses = {"/checkout-sessions/cs_1": {"checkout_session_id": "cs_1", "status": "completed",
                                            "amount": p.amount, "currency_code": "XOF",
                                            "metadata": {"wapy_ref": p.wapy_ref}},
                "/transactions": {"object": "list", "data": [], "has_more": False, "next_cursor": None}}
    vus = []

    def get(url, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        vus.append(chemin)
        return _Rep(reponses[chemin])

    monkeypatch.setattr(requests, "get", get)
    corps = _corps(_enveloppe(ref=p.wapy_ref, tx_id="", session_id="cs_1"))
    assert _poster(client, corps).status_code == 500
    assert vus == ["/checkout-sessions/cs_1", "/transactions"]
    _rien_n_a_bouge(sf, p, t)
    # La liste montre enfin la transaction de la session, `held` : toujours rien d'activé.
    tx = {"transaction_id": "tx_7", "status": "held", "net_amount": p.amount, "gross_amount": p.amount + 459,
          "currency_code": "XOF", "environment": "test", "metadata": {"checkoutSessionId": "cs_1"}}
    reponses["/transactions"]["data"] = [tx]
    reponses["/transactions/tx_7"] = tx  # 7e passe : la transaction trouvée est relue par identifiant
    assert _poster(client, corps).status_code == 500
    _rien_n_a_bouge(sf, p, t)
    # Transaction `completed` conforme : activation, transaction notée.
    tx["status"] = "completed"
    assert _poster(client, corps).status_code == 200
    v = sf()
    assert (v.get(models.Payment, p.id).status, v.get(models.Payment, p.id).provider_tx_id) == ("completed", "tx_7")
    assert v.get(models.Subscription, t.id).status == "active"


# --- Succès signé non conclu, journaux bornés (I1, I3) ------------------------------

def test_signaler_non_conclu_une_fois_par_paiement_et_par_jour(alertes):
    jour = datetime(2026, 10, 26, 9, 0)
    assert paiement.signaler_non_conclu(4, "relecture impossible", "Événement : e1", jour) is True
    assert paiement.signaler_non_conclu(4, "relecture impossible", "Événement : e2", jour + timedelta(hours=5)) is False
    assert paiement.signaler_non_conclu(5, "statut held", "", jour) is True
    assert paiement.signaler_non_conclu(4, "relecture impossible", "", jour + timedelta(days=1)) is True
    assert len(alertes) == 3 and all("non conclu" in a for a in alertes)


def test_webhook_relecture_incomplete_signalee_une_seule_fois_dans_la_journee(sf, client, lomi_lu, alertes):
    # L'alerte « relecture incomplète » part ; l'alerte « non conclu » ne la double pas.
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p, devise="")
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    for _ in range(3):
        assert _poster(client, corps).status_code == 500
    assert len(alertes) == 1 and "relecture incomplète" in alertes[0]


def test_webhook_succes_signe_memorise_pour_le_rattrapage(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = lomi.LomiError("lomi a répondu HTTP 503")
    assert _envoyer(client, _enveloppe(ref=p.wapy_ref)).status_code == 500
    assert p.id in paiement._SUCCES_SIGNALES
    q = _paiement(s, t, session_id="cs_q")
    assert _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id="evt_f", ref=q.wapy_ref)).status_code == 200
    assert q.id not in paiement._SUCCES_SIGNALES


def test_webhook_journaux_de_refus_bornes(sf, client, lomi_lu, journal, monkeypatch):
    horloge = [1000.0]
    monkeypatch.setattr(paiement, "_horloge_journal", lambda: horloge[0])
    corps = _corps(_enveloppe(ref="r"))
    for _ in range(3):
        assert _poster(client, corps, signature="0" * 64).status_code == 400
    assert len([ligne for ligne in journal if "signature invalide" in ligne]) == 1
    horloge[0] += 61
    assert _poster(client, corps, signature="0" * 64).status_code == 400
    assert len([ligne for ligne in journal if "signature invalide" in ligne]) == 2
    # Non configuré : ERROR au plus une fois par heure, 503 à chaque fois.
    monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    for _ in range(3):
        assert _poster(client, corps).status_code == 503
    horloge[0] += 1800
    assert _poster(client, corps).status_code == 503
    assert len([ligne for ligne in journal if ligne.startswith("ERROR") and "non configurée" in ligne]) == 1
    horloge[0] += 1801
    assert _poster(client, corps).status_code == 503
    assert len([ligne for ligne in journal if ligne.startswith("ERROR") and "non configurée" in ligne]) == 2


def test_webhook_double_debit_seulement_pour_une_transaction_certaine(sf, client, lomi_lu, alertes):
    # M2 : un identifiant deviné (objet sans marqueur) n'est pas une autre transaction.
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t, status="completed", tx_id="tx_paye")
    devinee = {"id": "evt_g", "event": "PAYMENT_SUCCEEDED", "timestamp": _maintenant(),
               "data": {"id": "obj_sans_type", "metadata": {"wapy_ref": p.wapy_ref}}}
    assert _envoyer(client, devinee).status_code == 200
    assert alertes == []
    assert _envoyer(client, _enveloppe(event_id="evt_c", ref=p.wapy_ref, tx_id="tx_autre")).status_code == 200
    assert len(alertes) == 1 and "double débit possible" in alertes[0]


def test_webhook_horodatage_dans_les_24_h_accepte(sf, client, lomi_lu):
    s = sf()
    t = _etablissement(s)
    p = _paiement(s, t)
    lomi_lu.reponse = _lecture(p)
    corps = _corps(_enveloppe(ref=p.wapy_ref))
    assert _poster(client, corps, horodatage=_maintenant(-301)).status_code == 200
    assert _poster(client, corps, horodatage=_maintenant(-86000)).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


# --- Formats confirmés sur le sandbox (27/10/2026) : la ligne retrouvée par la transaction ---

import lomi_reel as reel  # noqa: E402  (module voisin, non collecté)


def _ligne_reelle(s, t, **k):
    """Le paiement n°12 du sandbox : Starter, notre référence et notre session, aucune transaction."""
    p = _paiement(s, t, plan="essentiel", session_id=reel.SESSION_ID, **k)
    assert p.amount == reel.PRIX
    p.wapy_ref = reel.REF
    s.commit()
    return p


def _enveloppe_reelle(event_id="evt_reel", data=None, event="PAYMENT_SUCCEEDED"):
    """Livraison observée : la transaction seule (ni `wapy_ref` ni session lisibles), et
    `lomi_environment` à « production » pour une transaction de test (non fiable)."""
    return {"id": event_id, "event": event, "timestamp": _maintenant(), "lomi_environment": "production",
            "data": reel.copie(reel.TRANSACTION) if data is None else data}


@pytest.fixture
def lomi_get(monkeypatch):
    """Vrai `lire_paiement_verifie`, faux GET : `reponses` par chemin (dict, _Rep ou exception)."""
    etat = {"reponses": {f"/transactions/{reel.TX_ID}": reel.copie(reel.TRANSACTION)}, "vus": []}

    def get(url, **kw):
        chemin = url[len(lomi.SANDBOX_BASE):]
        etat["vus"].append(chemin)
        r = etat["reponses"][chemin]
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, _Rep) else _Rep(r)

    monkeypatch.setattr(requests, "get", get)
    return etat


@pytest.mark.parametrize("data", ["reelle", "transaction_id_seul"])
def test_webhook_reel_transaction_seule_retrouve_la_ligne_et_active_une_fois(sf, client, lomi_get, alertes, data):
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="essentiel", fin=fin)
    p = _ligne_reelle(s, t)
    env = _enveloppe_reelle(data={"transaction_id": reel.TX_ID} if data == "transaction_id_seul" else None)
    assert lomi.extraire_identifiants(env)["ref"] == "" and lomi.extraire_identifiants(env)["session_id"] == ""
    corps = _corps(env)
    r = _poster(client, corps)
    assert r.status_code == 200 and r.json() == {"received": True}
    # Une seule relecture : celle qui a retrouvé la ligne sert aussi à décider.
    assert lomi_get["vus"] == [f"/transactions/{reel.TX_ID}"]
    v = sf()
    pay = v.get(models.Payment, p.id)
    assert (pay.status, pay.provider_tx_id) == ("completed", reel.TX_ID)
    sub = v.get(models.Subscription, t.id)
    assert (sub.status, sub.plan, sub.current_period_end) == ("active", "essentiel", fin + PERIODE)
    assert v.get(models.WebhookEvent, "evt_reel") is not None
    v.close()
    assert alertes == []
    # Rejeu de la même livraison : dédoublonné par l'id d'événement, sans relecture.
    for _ in range(3):
        assert _poster(client, corps).status_code == 200
    assert len(lomi_get["vus"]) == 1
    # La même transaction sous un nouvel id d'événement : ligne déjà tranchée, rien de réappliqué.
    assert _envoyer(client, _enveloppe_reelle(event_id="evt_reel_2")).status_code == 200
    v = sf()
    assert v.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert v.get(models.WebhookEvent, "evt_reel_2") is not None
    assert alertes == []


@pytest.mark.parametrize("panne", [requests.Timeout("lent"), _Rep({}, 503)])
def test_webhook_reel_lecture_de_la_transaction_impossible_500_et_alerte(sf, client, lomi_get, alertes, panne):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = panne
    corps = _corps(_enveloppe_reelle())
    assert _poster(client, corps).status_code == 500  # lomi rejouera
    _rien_n_a_bouge(sf, p, t)
    # I1 : le client a peut-être payé, l'opérateur est prévenu tout de suite (une fois par jour).
    assert len(alertes) == 1 and "non conclu" in alertes[0] and reel.TX_ID in alertes[0]
    assert CLE not in alertes[0] and WHSEC not in alertes[0] and "Chez Awa" not in alertes[0]
    assert _poster(client, corps).status_code == 500
    assert len(alertes) == 1
    # lomi rejoue, la relecture répond : activation.
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = reel.copie(reel.TRANSACTION)
    assert _poster(client, corps).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


@pytest.mark.parametrize("cas", ["session_inconnue", "sans_session", "ligne_geniuspay"])
def test_webhook_reel_transaction_d_une_session_inconnue_200_non_rapproche(sf, client, lomi_get, alertes, cas):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    tx = reel.transaction(session="cs_d_un_autre_compte")
    if cas == "sans_session":
        tx["metadata"] = {}
    elif cas == "ligne_geniuspay":
        # Seule une ligne lomi peut être retrouvée par sa session.
        tx = reel.transaction(session="cs_gp")
        s.add(models.Payment(tenant_id=t.id, provider="geniuspay", reference="GP-9", provider_session_id="cs_gp",
                             amount=9900, status="pending"))
        s.commit()
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = tx
    r = _envoyer(client, _enveloppe_reelle())
    assert r.status_code == 200 and r.json() == {"received": True}
    assert lomi_get["vus"] == [f"/transactions/{reel.TX_ID}"]
    _rien_n_a_bouge(sf, p, t)  # rien d'activé, événement non noté
    assert len(alertes) == 1 and "non rapproché" in alertes[0]
    # Identifiant manquant : « absent », jamais un « ? » trompeur.
    assert "Réf. : absent · session : absent" in alertes[0] and "?" not in alertes[0]
    assert reel.TX_ID in alertes[0]
    # M4 (revue, 2e passe) : la session lue sur la transaction est donnée quand elle est connue.
    if cas == "session_inconnue":
        assert "cs_d_un_autre_compte" in alertes[0]
    elif cas == "ligne_geniuspay":
        assert "cs_gp" in alertes[0]


def test_webhook_reel_reference_contradictoire_jamais_rapprochee(sf, client, lomi_get, alertes):
    # Le corps signé cite une autre référence que celle de la ligne trouvée par la session.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    data = reel.copie(reel.TRANSACTION)
    data["metadata"]["wapy_ref"] = "une_autre_reference"
    assert _envoyer(client, _enveloppe_reelle(data=data)).status_code == 200
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "non rapproché" in alertes[0]


def test_webhook_reel_transaction_devinee_jamais_relue_pour_retrouver_la_ligne(sf, client, lomi_get, alertes):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    devinee = _enveloppe_reelle(data={"id": reel.TX_ID})  # objet sans marqueur : rien n'est certain
    assert _envoyer(client, devinee).status_code == 200
    assert lomi_get["vus"] == []
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "non rapproché" in alertes[0]


def test_webhook_reel_echec_seul_ni_relu_ni_alerte(sf, client, lomi_get, alertes, journal):
    # PAYMENT_FAILED : aucune relecture, 200 ; non rapproché, il n'est que journalisé
    # (revue, 2e passe : une alerte par tentative échouée n'était que du bruit).
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    assert _envoyer(client, _enveloppe_reelle(event="PAYMENT_FAILED")).status_code == 200
    assert lomi_get["vus"] == []
    _rien_n_a_bouge(sf, p, t)
    assert alertes == []
    assert any(ligne.startswith("INFO") and "non rapproché" in ligne for ligne in journal)


@pytest.mark.parametrize("modif, issue", [({"environment": "live"}, "anomalie"),
                                          ({"net_amount": 9000, "gross_amount": 9100}, "anomalie"),
                                          ({"currency_code": "EUR"}, "anomalie")])
def test_webhook_reel_ligne_retrouvee_mais_transaction_non_conforme(sf, client, lomi_get, alertes, modif, issue):
    # Liaison, montant, devise et environnement vérifiés par `traiter_lecture`, comme d'habitude.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = reel.transaction(**modif)
    assert _envoyer(client, _enveloppe_reelle()).status_code == 200
    assert lomi_get["vus"] == [f"/transactions/{reel.TX_ID}"]
    v = sf()
    assert v.get(models.Payment, p.id).status == issue
    assert v.get(models.Subscription, t.id).status == "trial"
    assert v.get(models.WebhookEvent, "evt_reel") is not None
    assert len(alertes) == 1 and "anomalie" in alertes[0]


def test_webhook_reel_ligne_retrouvee_d_un_autre_environnement_ignoree(sf, client, lomi_get, alertes, monkeypatch):
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t, environnement="live")
    assert _envoyer(client, _enveloppe_reelle()).status_code == 200
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "environnement" in alertes[0]


@pytest.mark.parametrize("chemin", ["ligne_connue", "ligne_retrouvee_par_la_transaction"])
def test_r2_webhook_erreur_inattendue_de_la_relecture_500_et_alerte(sf, client, lomi_lu, alertes, journal, chemin):
    # M2 : toute exception de la relecture est traitée comme une LomiError (500, alerte,
    # événement non noté), jamais une 500 muette.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_lu.reponse = OverflowError("int too large to convert to float")
    env = _enveloppe(ref=p.wapy_ref) if chemin == "ligne_connue" else _enveloppe_reelle()
    corps = _corps(env)
    r = _poster(client, corps)
    assert r.status_code == 500
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "non conclu" in alertes[0]
    assert any(ligne.startswith("ERROR") and "OverflowError" in ligne for ligne in journal)
    # lomi rejoue ; la relecture répond : activation.
    lomi_lu.reponse = {"statut": "completed", "montant": 9900, "montant_net": 9900.02, "montant_brut": 10359,
                       "devise": "XOF", "ref": "", "session_id": reel.SESSION_ID, "tx_id": reel.TX_ID,
                       "environnement": "test", "source": "transaction"}
    assert _poster(client, corps).status_code == 200
    assert sf().get(models.Payment, p.id).status == "completed"


def test_r2_webhook_entier_geant_dans_la_transaction_ne_casse_rien(sf, client, lomi_get, alertes):
    # Vrai client : un montant hors bornes vaut « absent » (relecture incomplète), jamais une exception.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = reel.transaction(net_amount=10 ** 400,
                                                                           gross_amount=10 ** 400)
    assert _envoyer(client, _enveloppe_reelle()).status_code == 500  # indetermine : lomi rejouera
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "relecture incomplète" in alertes[0]


def test_r2_webhook_transaction_relue_differente_jamais_notee(sf, client, lomi_get, alertes):
    # M3 : lomi rend une autre transaction que celle demandée : 500, alerte, rien de noté.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = reel.transaction(transaction_id="tx_autre")
    assert _envoyer(client, _enveloppe_reelle()).status_code == 500
    _rien_n_a_bouge(sf, p, t)
    v = sf()
    assert v.get(models.Payment, p.id).provider_tx_id is None
    assert len(alertes) == 1 and "non conclu" in alertes[0]


def test_r2_webhook_succes_non_rapproche_garde_son_alerte(sf, client, lomi_lu, alertes):
    r = _envoyer(client, _enveloppe(ref="ref_inconnue"))
    assert r.status_code == 200 and len(alertes) == 1 and "non rapproché" in alertes[0]


def test_r2_webhook_echec_non_rapproche_journalise_sans_alerte(sf, client, lomi_lu, alertes, journal):
    for i in range(3):
        r = _envoyer(client, _enveloppe(event="PAYMENT_FAILED", event_id=f"evt_f{i}", ref="inconnue", tx_id=f"tx_{i}"))
        assert r.status_code == 200 and r.json() == {"received": True}
    assert alertes == [] and lomi_lu.appels == []
    assert len([ligne for ligne in journal if ligne.startswith("INFO") and "non rapproché" in ligne]) == 3
    assert sf().query(models.WebhookEvent).count() == 0


def test_r3_webhook_transaction_remboursee_en_partie_n_active_jamais(sf, client, lomi_get, alertes):
    # Flux complet du webhook (format réel) : remboursement > 0 -> 500, rien d'activé, alerte explicite.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_get["reponses"][f"/transactions/{reel.TX_ID}"] = reel.transaction(refunded_amount="458.98")
    corps = _corps(_enveloppe_reelle())
    for _ in range(2):
        assert _poster(client, corps).status_code == 500  # lomi rejouera ; décision manuelle
        _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "remboursée en partie" in alertes[0] and "décision manuelle" in alertes[0]


@pytest.mark.parametrize("chemin", ["ligne_connue", "ligne_retrouvee_par_la_transaction"])
def test_support_webhook_limite_de_debit_500_et_alerte(sf, client, lomi_lu, alertes, chemin):
    # 429 (support lomi : 6000 lectures par 15 min) : comme toute LomiError, 500, rien de noté, alerte.
    s = sf()
    t = _etablissement(s)
    p = _ligne_reelle(s, t)
    lomi_lu.reponse = lomi.LomiLimiteError(30)
    env = _enveloppe(ref=p.wapy_ref) if chemin == "ligne_connue" else _enveloppe_reelle()
    assert _envoyer(client, env).status_code == 500
    _rien_n_a_bouge(sf, p, t)
    assert len(alertes) == 1 and "non conclu" in alertes[0]


def test_webhook_alerte_non_rapproche_dit_absent(sf, client, lomi_lu, alertes):
    r = _envoyer(client, _enveloppe(ref="ref_inconnue", tx_id="", session_id=""))
    assert r.status_code == 200 and lomi_lu.appels == []
    assert len(alertes) == 1 and "non rapproché" in alertes[0]
    assert "session : absent · transaction : absent" in alertes[0] and "?" not in alertes[0]
