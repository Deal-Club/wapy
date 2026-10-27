import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import pytest
import requests

from saas import lomi

SANDBOX = "https://sandbox.api.lomi.africa"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("LOMI_ENV", "sandbox")
    monkeypatch.delenv("LOMI_API_BASE", raising=False)


class Rep:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status
        self.ok = 200 <= status < 300

    def json(self):
        if isinstance(self._d, Exception):
            raise self._d
        return self._d


def _sig(secret, corps):
    return hmac.new(secret.encode(), corps, hashlib.sha256).hexdigest()


def test_signature_valide():
    corps = b'{"a":1}'
    assert lomi.verifier_signature("s", corps, _sig("s", corps))


def test_signature_refuse_un_octet_modifie():
    corps = b'{"a":1}'
    assert not lomi.verifier_signature("s", b'{"a":2}', _sig("s", corps))


def test_signature_refuse_secret_vide():
    corps = b"x"
    assert not lomi.verifier_signature("", corps, _sig("", corps))
    assert not lomi.verifier_signature("s", corps, "")


def test_horodatage_trop_vieux_refuse():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    vieux = (now - timedelta(seconds=301)).isoformat()
    ok = (now - timedelta(seconds=299)).isoformat()
    assert not lomi.recent(vieux, now)
    assert lomi.recent(ok, now)
    assert lomi.recent(ok.replace("+00:00", "Z"), now)


def test_horodatage_illisible_refuse():
    assert not lomi.recent("pas une date")
    assert not lomi.recent("")
    assert not lomi.recent(None)


def test_creation_envoie_cle_et_reference(monkeypatch):
    vus = {}

    def fake_post(url, **kw):
        vus.update(url=url, **kw)
        return Rep({"id": "cs_1", "checkout_url": "https://pay/x",
                    "status": "open", "expires_at": "2026-01-01T00:00:00Z"})

    monkeypatch.setattr(requests, "post", fake_post)
    r = lomi.create_checkout(5000, "Abonnement", "ref-9", "https://ok", "https://ko", "a@b.c")
    assert vus["url"] == SANDBOX + "/checkout-sessions"
    assert vus["headers"]["X-API-KEY"] == "lomi_sk_test_abc"
    assert vus["json"]["currency_code"] == "XOF"
    assert vus["json"]["amount"] == 5000
    assert vus["json"]["metadata"] == {"wapy_ref": "ref-9"}
    assert vus["json"]["customer_email"] == "a@b.c"
    assert vus["timeout"] == (3, 10)
    assert r == {"session_id": "cs_1", "url": "https://pay/x",
                 "expires_at": "2026-01-01T00:00:00Z"}


def test_creation_lit_la_reponse_reelle_du_sandbox(monkeypatch):
    """Réponse observée sur le sandbox le 27/10/2026 : l'identifiant de session
    est `checkout_session_id`, pas `id` comme le dit la documentation."""
    monkeypatch.setattr(requests, "post", lambda url, **kw: Rep({
        "checkout_session_id": "20664d9e-6686-4dda-9010-b4acd3a03ef2",
        "checkout_url": "https://pay.lomi.africa/cs_ar7kvtaua6uqnq",
        "amount": 9900, "currency_code": "XOF",
        "expires_at": "2026-10-27T09:55:32.495885+00:00", "environment": "test"}))
    r = lomi.create_checkout(9900, "Abonnement", "ref-9", "https://ok", "https://ko")
    assert r["session_id"] == "20664d9e-6686-4dda-9010-b4acd3a03ef2"
    assert r["url"] == "https://pay.lomi.africa/cs_ar7kvtaua6uqnq"


def test_creation_sans_aucun_identifiant_de_session_est_refusee(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda url, **kw: Rep({
        "checkout_url": "https://pay.lomi.africa/cs_x", "amount": 9900}))
    with pytest.raises(lomi.LomiError):
        lomi.create_checkout(9900, "t", "r", "https://ok", "https://ko")


def test_creation_ne_reessaie_pas(monkeypatch):
    appels = []

    def fake_post(url, **kw):
        appels.append(1)
        raise requests.Timeout("lent lomi_sk_test_abc")

    monkeypatch.setattr(requests, "post", fake_post)
    with pytest.raises(lomi.LomiError) as e:
        lomi.create_checkout(5000, "t", "r", "https://ok", "https://ko")
    assert len(appels) == 1
    assert "lomi_sk_test_abc" not in str(e.value)


def test_creation_forme_inattendue(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda u, **k: Rep({"id": "x"}))
    with pytest.raises(lomi.LomiError):
        lomi.create_checkout(5000, "t", "r", "https://ok", "https://ko")
    monkeypatch.setattr(requests, "post", lambda u, **k: Rep({}, 401))
    with pytest.raises(lomi.LomiError):
        lomi.create_checkout(5000, "t", "r", "https://ok", "https://ko")


def test_cle_de_test_refusee_en_live(monkeypatch):
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_API_BASE", "https://api.example")
    assert lomi.configure() is False


def test_live_sans_base_refuse(monkeypatch):
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    assert lomi.configure() is False
    monkeypatch.setenv("LOMI_API_BASE", "https://api.example")
    assert lomi.configure() is True
    assert lomi.base_url() == "https://api.example"


def test_configure_sandbox_et_incoherences(monkeypatch):
    assert lomi.configure() is True
    assert lomi.base_url() == SANDBOX
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")  # clé live en sandbox
    assert lomi.configure() is False
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    assert lomi.configure() is False


@pytest.mark.parametrize("brut,attendu", [
    ("completed", "completed"), ("COMPLETED", "completed"), ("held", "held"),
    ("open", "pending"), ("pending", "pending"), ("processing", "pending"),
    ("failed", "failed"), ("cancelled", "failed"), ("canceled", "failed"),
    ("expired", "expired"), ("refunded", "refunded"),
    ("succeeded", "inconnu"), ("complete", "inconnu"), ("zzz", "inconnu"),
    ("", "inconnu"), (None, "inconnu"),
])
def test_lire_paiement_normalise_le_statut(monkeypatch, brut, attendu):
    vus = {}

    def fake_get(url, **kw):
        vus.update(url=url, **kw)
        return Rep({"transaction_id": "tx_1", "transaction_status": brut,
                    "gross_amount": "5000", "currency_code": "XOF",
                    "metadata": {"wapy_ref": "ref-9"}})

    monkeypatch.setattr(requests, "get", fake_get)
    r = lomi.lire_paiement(tx_id="tx_1")
    assert vus["url"] == SANDBOX + "/transactions/tx_1"
    assert vus["headers"]["X-API-KEY"] == "lomi_sk_test_abc"
    assert vus["timeout"] == (1, 2)
    assert r["statut"] == attendu
    assert r["montant"] == 5000 and r["devise"] == "XOF"
    assert r["ref"] == "ref-9" and r["tx_id"] == "tx_1"


def test_lire_paiement_session(monkeypatch):
    vus = {}

    def fake_get(url, **kw):
        vus["url"] = url
        return Rep({"data": {"id": "cs_1", "status": "completed", "amount": 100,
                             "currency_code": "XOF", "metadata": {"wapy_ref": "r"}}})

    monkeypatch.setattr(requests, "get", fake_get)
    r = lomi.lire_paiement(session_id="cs_1")
    assert vus["url"] == SANDBOX + "/checkout-sessions/cs_1"
    assert r["session_id"] == "cs_1" and r["statut"] == "completed" and r["ref"] == "r"


def test_lire_paiement_echoue_ferme(monkeypatch):
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement()
    monkeypatch.setattr(requests, "get", lambda u, **k: Rep({}, 500))
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")
    monkeypatch.setattr(requests, "get", lambda u, **k: Rep(ValueError("x")))
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")

    def boom(u, **k):
        raise requests.ConnectionError("x")

    monkeypatch.setattr(requests, "get", boom)
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")


@pytest.mark.parametrize("brut, attendu", [
    (28900, 28900), ("28900", 28900), (" 28900 ", 28900),
    ("28900.00", 28900), ("28900.0", 28900), (28900.0, 28900),
])
def test_montant_lu_accepte_entiers_texte_et_decimaux_entiers(monkeypatch, brut, attendu):
    monkeypatch.setattr(requests, "get", lambda u, **k: Rep(
        {"transaction_id": "tx_1", "transaction_status": "completed", "gross_amount": brut,
         "currency_code": "XOF", "metadata": {"wapy_ref": "r"}}))
    r = lomi.lire_paiement(tx_id="tx_1")
    assert r["montant"] == attendu and type(r["montant"]) is int


@pytest.mark.parametrize("brut", [
    True, False, "28900.5", 28900.5, -5, "-5", -28900.0, "-28900.00", 0, "0",
    "abc", "", "  ", None, [], {}, "28 900", "1e4", "٢٨٩٠٠", float("nan"), float("inf"),
])
def test_montant_lu_refuse_le_reste_comme_absent(monkeypatch, brut):
    # Absent (0) : `traiter_lecture` répond « indetermine », jamais une activation.
    monkeypatch.setattr(requests, "get", lambda u, **k: Rep(
        {"transaction_id": "tx_1", "transaction_status": "completed", "gross_amount": brut,
         "currency_code": "XOF", "metadata": {"wapy_ref": "r"}}))
    assert lomi.lire_paiement(tx_id="tx_1")["montant"] == 0


VIDE = {"event_id": "", "event": "", "tx_id": "", "session_id": "", "ref": "", "tx_certain": False}


@pytest.mark.parametrize("entree", [{}, None, "x", 3, [], {"data": "x"},
                                    {"data": None}, {"data": {"object": 5}},
                                    {"data": {"metadata": "x"}}])
def test_extraire_identifiants_tolere_les_formes_inconnues(entree):
    assert lomi.extraire_identifiants(entree) == VIDE


def test_extraire_identifiants_nominal():
    env = {"id": "evt_1", "event": "PAYMENT_SUCCEEDED",
           "data": {"transaction_id": "tx_1", "checkout_session_id": "cs_1",
                    "metadata": {"wapy_ref": "ref-9"}}}
    assert lomi.extraire_identifiants(env) == {
        "event_id": "evt_1", "event": "PAYMENT_SUCCEEDED",
        "tx_id": "tx_1", "session_id": "cs_1", "ref": "ref-9", "tx_certain": True}
    env2 = {"id": "e", "event": "PAYMENT_FAILED",
            "data": {"object": {"id": "tx_2", "object": "transaction", "metadata": {"wapy_ref": "r2"}}}}
    r = lomi.extraire_identifiants(env2)
    assert r["tx_id"] == "tx_2" and r["ref"] == "r2"


# --- Durcissement (revue 1) ---

@pytest.mark.parametrize("secret,sig", [
    ("s", "é" * 64), ("s", b"abc"), (b"s", "abc"), (None, "abc"), (123, "abc"),
    ("s", None), ("s", 5), ("s", "abc"), ("s", ""), ("", "abc"),
])
def test_signature_ne_leve_jamais(secret, sig):
    assert lomi.verifier_signature(secret, b"corps", sig) is False


def test_signature_majuscules_apres_normalisation():
    corps = b"x"
    assert lomi.verifier_signature("s", corps, "  " + _sig("s", corps).upper() + " ")


def _compte(monkeypatch):
    appels = []

    def f(url, **kw):
        appels.append(url)
        return Rep({})

    monkeypatch.setattr(requests, "get", f)
    monkeypatch.setattr(requests, "post", f)
    return appels


def test_lecture_refusee_sans_cle_et_sans_appel(monkeypatch):
    appels = _compte(monkeypatch)
    monkeypatch.delenv("LOMI_SECRET_KEY")
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")
    assert appels == []


def test_lecture_refusee_cle_live_en_sandbox(monkeypatch):
    appels = _compte(monkeypatch)
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")
    assert appels == []


@pytest.mark.parametrize("montant", [True, 4999.9, 0, -5, "abc", "5000", None])
def test_creation_refuse_montant_invalide(monkeypatch, montant):
    appels = _compte(monkeypatch)
    with pytest.raises(lomi.LomiError):
        lomi.create_checkout(montant, "t", "r", "https://ok", "https://ko")
    assert appels == []


def test_redirection_refusee(monkeypatch):
    vus = []

    def post(url, **kw):
        vus.append(kw)
        return Rep({}, 302)

    def get(url, **kw):
        vus.append(kw)
        return Rep({}, 302)

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(lomi.LomiError):
        lomi.create_checkout(5000, "t", "r", "https://ok", "https://ko")
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id="t")
    assert len(vus) == 2 and all(kw["allow_redirects"] is False for kw in vus)


def test_base_live_doit_etre_https(monkeypatch):
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    monkeypatch.setenv("LOMI_API_BASE", "http://api.example")
    assert lomi.configure() is False
    monkeypatch.setenv("LOMI_API_BASE", "https://api.example")
    assert lomi.configure() is True


def test_espaces_retires_et_vide_equivaut_absent(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "  lomi_sk_test_abc ")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", " whsec ")
    monkeypatch.setenv("LOMI_ENV", " Sandbox ")
    assert lomi.configure() is True
    assert lomi._cle() == "lomi_sk_test_abc"
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "   ")
    assert lomi.configure() is False
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    monkeypatch.setenv("LOMI_API_BASE", "   ")
    assert lomi.configure() is False
    monkeypatch.setenv("LOMI_API_BASE", " https://api.example/ ")
    assert lomi.base_url() == "https://api.example"


def test_secret_de_webhook_sans_espaces(monkeypatch):
    # Même lecture que configure() : un secret collé avec des espaces vérifie quand même.
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "  whsec_abc \n")
    assert lomi.webhook_secret() == "whsec_abc"
    corps = b'{"a":1}'
    assert lomi.verifier_signature(lomi.webhook_secret(), corps, _sig("whsec_abc", corps))
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "   ")
    assert lomi.webhook_secret() == ""
    monkeypatch.delenv("LOMI_WEBHOOK_SECRET")
    assert lomi.webhook_secret() == ""


@pytest.mark.parametrize("ident", ["../x", "a?b", "a/b", "a b", "é"])
def test_identifiant_invalide_refuse_sans_appel(monkeypatch, ident):
    appels = _compte(monkeypatch)
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(tx_id=ident)
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement(session_id=ident)
    assert appels == []


def test_extraire_session_par_marqueur_de_type():
    r = lomi.extraire_identifiants({"data": {"id": "cs_1", "object": "checkout_session"}})
    assert r["session_id"] == "cs_1" and r["tx_id"] == ""
    r = lomi.extraire_identifiants({"data": {"object": {"id": "cs_2", "type": "checkout_session"}}})
    assert r["session_id"] == "cs_2" and r["tx_id"] == ""


def test_extraire_transaction_par_marqueur_ou_famille():
    r = lomi.extraire_identifiants({"data": {"id": "tx_1", "object": "transaction"}})
    assert r["tx_id"] == "tx_1" and r["session_id"] == ""
    r = lomi.extraire_identifiants({"event": "PAYMENT_SUCCEEDED", "data": {"id": "tx_2"}})
    assert r["tx_id"] == "tx_2"


def test_extraire_transaction_certaine_ou_devinee():
    # Certaine : champ `transaction_id`, ou objet marqué « transaction ».
    assert lomi.extraire_identifiants({"data": {"transaction_id": "tx_1"}})["tx_certain"] is True
    r = lomi.extraire_identifiants({"data": {"object": {"id": "tx_2", "object": "transaction"}}})
    assert r["tx_id"] == "tx_2" and r["tx_certain"] is True
    # Devinée (objet sans marqueur, famille PAYMENT_) : utilisable pour rapprocher,
    # jamais pour être notée comme transaction du paiement.
    r = lomi.extraire_identifiants({"event": "PAYMENT_SUCCEEDED", "data": {"id": "tx_3"}})
    assert r["tx_id"] == "tx_3" and r["tx_certain"] is False
    assert lomi.extraire_identifiants({"data": {"id": "cs_1", "object": "checkout_session"}})["tx_certain"] is False


@pytest.mark.parametrize("ident, sur", [
    ("tx_1", True), ("a" * 120, True), ("a" * 121, False), ("", False), ("../x", False),
    ("a b", False), ("é", False), (None, False), (5, False), ("tx_1\n", False),
])
def test_identifiant_sur(ident, sur):
    assert lomi.identifiant_sur(ident) is sur


def test_extraire_type_inconnu_ne_devine_pas():
    r = lomi.extraire_identifiants({"event": "AUTRE", "data": {"id": "zz_1"}})
    assert r["tx_id"] == "" and r["session_id"] == ""
    r = lomi.extraire_identifiants({"data": {"id": "zz_1", "object": "mystere"}})
    assert r["tx_id"] == "" and r["session_id"] == ""


# --- Relecture vérifiée : la TRANSACTION décide (I2) ---------------------------

def _routeur(monkeypatch, reponses):
    """Faux GET : réponse selon le chemin ; note les URL appelées."""
    appels = []

    def get(url, **kw):
        appels.append(url[len(SANDBOX):])
        r = reponses[url[len(SANDBOX):]]
        return r if isinstance(r, Rep) else Rep(r)

    monkeypatch.setattr(requests, "get", get)
    return appels


TX = {"transaction_id": "tx_1", "transaction_status": "completed", "amount": 28900,
      "gross_amount": 29500, "currency_code": "XOF", "checkout_session_id": "cs_1",
      "metadata": {"wapy_ref": "ref-9"}}


def test_verifie_par_transaction_connue(monkeypatch):
    appels = _routeur(monkeypatch, {"/transactions/tx_1": TX})
    r = lomi.lire_paiement_verifie(session_id="cs_1", tx_id="tx_1")
    assert appels == ["/transactions/tx_1"]  # la session n'est pas relue
    assert r["statut"] == "completed" and r["source"] == "transaction"
    assert (r["montant"], r["montant_brut"], r["devise"]) == (28900, 29500, "XOF")
    assert (r["ref"], r["session_id"], r["tx_id"]) == ("ref-9", "cs_1", "tx_1")


def test_verifie_par_session_lit_ensuite_la_transaction(monkeypatch):
    # La session se dit « completed » et porte nos montants (écho de NOTRE demande) ;
    # la transaction, elle, est retenue : c'est elle qui décide.
    session = {"id": "cs_1", "status": "completed", "amount": 28900, "currency_code": "XOF",
               "transaction_id": "tx_1", "metadata": {"wapy_ref": "ref-9"}}
    appels = _routeur(monkeypatch, {"/checkout-sessions/cs_1": session,
                                    "/transactions/tx_1": dict(TX, transaction_status="held")})
    r = lomi.lire_paiement_verifie(session_id="cs_1")
    assert appels == ["/checkout-sessions/cs_1", "/transactions/tx_1"]
    assert r["statut"] == "held" and r["tx_id"] == "tx_1" and r["source"] == "transaction"


@pytest.mark.parametrize("statut_session, attendu", [("completed", "completed"), ("expired", "expired"),
                                                     ("open", "pending"), ("failed", "failed")])
def test_verifie_session_sans_transaction_jamais_completed(monkeypatch, statut_session, attendu):
    session = {"id": "cs_1", "status": statut_session, "amount": 28900, "currency_code": "XOF",
               "metadata": {"wapy_ref": "ref-9"}}
    appels = _routeur(monkeypatch, {"/checkout-sessions/cs_1": session})
    r = lomi.lire_paiement_verifie(session_id="cs_1")
    assert appels == ["/checkout-sessions/cs_1"]
    assert r["statut"] == "inconnu" and r["statut_session"] == attendu and r["source"] == "session"
    # Rien n'est repris de la session : ni montant, ni référence, ni identifiant.
    assert (r["montant"], r["montant_brut"], r["devise"], r["ref"], r["tx_id"], r["session_id"]) == (
        0, 0, "", "", "", "")


def test_verifie_transaction_sans_session_n_en_invente_pas(monkeypatch):
    sans = {k: v for k, v in TX.items() if k != "checkout_session_id"}
    _routeur(monkeypatch, {"/transactions/tx_1": sans})
    r = lomi.lire_paiement_verifie(session_id="cs_1", tx_id="tx_1")
    assert r["session_id"] == ""  # jamais l'écho de l'identifiant passé en argument


def test_verifie_transaction_de_session_hors_format_refusee(monkeypatch):
    session = {"id": "cs_1", "status": "completed", "transaction_id": "../x"}
    appels = _routeur(monkeypatch, {"/checkout-sessions/cs_1": session})
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(session_id="cs_1")
    assert appels == ["/checkout-sessions/cs_1"]


def test_verifie_echoue_ferme(monkeypatch):
    appels = _compte(monkeypatch)
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie()
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(tx_id="a/b")
    monkeypatch.delenv("LOMI_SECRET_KEY")
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(tx_id="tx_1")
    assert appels == []
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    _routeur(monkeypatch, {"/transactions/tx_1": Rep({}, 404)})
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(tx_id="tx_1")
