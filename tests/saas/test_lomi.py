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


def test_live_sans_base_vise_l_adresse_live_par_defaut(monkeypatch):
    # Confirmé par le support lomi (27/10/2026) : sans LOMI_API_BASE, le live vise
    # https://api.lomi.africa (auparavant : refusé faute d'adresse).
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    assert lomi.configure() is True and lomi.base_url() == "https://api.lomi.africa"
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
    assert lomi.configure() is True  # blanc = absent : adresse live par défaut (support lomi)
    assert lomi.base_url() == "https://api.lomi.africa"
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
    # la transaction, elle, est retenue : c'est elle qui décide. Confirmé sur le
    # sandbox : la session ne donne pas sa transaction, elle est cherchée dans la liste.
    session = {"checkout_session_id": "cs_1", "status": "completed", "amount": 28900, "currency_code": "XOF",
               "metadata": {"wapy_ref": "ref-9"}}
    tx = dict(TX, transaction_status="held", metadata={"checkoutSessionId": "cs_1"})
    appels = _routeur_reel(monkeypatch, {"/checkout-sessions/cs_1": session},
                           pages={None: {"object": "list", "data": [tx], "has_more": False}})
    r = lomi.lire_paiement_verifie(session_id="cs_1")
    assert appels == ["/checkout-sessions/cs_1", ("liste", None)]
    assert r["statut"] == "held" and r["tx_id"] == "tx_1" and r["source"] == "transaction"


@pytest.mark.parametrize("statut_session, attendu", [("completed", "completed"), ("expired", "expired"),
                                                     ("open", "pending"), ("failed", "failed")])
def test_verifie_session_sans_transaction_jamais_completed(monkeypatch, statut_session, attendu):
    session = {"checkout_session_id": "cs_1", "status": statut_session, "amount": 28900, "currency_code": "XOF",
               "metadata": {"wapy_ref": "ref-9"}}
    appels = _routeur_reel(monkeypatch, {"/checkout-sessions/cs_1": session},
                           pages={None: {"object": "list", "data": [], "has_more": False}})
    r = lomi.lire_paiement_verifie(session_id="cs_1")
    # Support lomi : la liste demande d'abord les paiements completed ; une session
    # échouée ou annulée appelle une seconde liste, sans filtre de statut.
    assert appels == ["/checkout-sessions/cs_1", ("liste", None)] + (
        [("liste", None)] if statut_session == "failed" else [])
    assert r["statut"] == "inconnu" and r["statut_session"] == attendu and r["source"] == "session"
    # Rien n'est repris de la session : ni montant, ni référence, ni identifiant.
    assert (r["montant"], r["montant_brut"], r["devise"], r["ref"], r["tx_id"], r["session_id"]) == (
        0, 0, "", "", "", "")


def test_verifie_transaction_sans_session_n_en_invente_pas(monkeypatch):
    sans = {k: v for k, v in TX.items() if k != "checkout_session_id"}
    _routeur(monkeypatch, {"/transactions/tx_1": sans})
    r = lomi.lire_paiement_verifie(session_id="cs_1", tx_id="tx_1")
    assert r["session_id"] == ""  # jamais l'écho de l'identifiant passé en argument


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


# --- Formats confirmés sur le sandbox (27/10/2026) ----------------------------------
# Réponses réelles (tests/saas/lomi_reel.py) : elles priment sur la documentation.

import lomi_reel as reel  # noqa: E402  (module voisin, non collecté)


# Relectures par identifiant servies depuis les pages de la liste (7e passe : une
# transaction trouvée dans la liste est relue par GET /transactions/{id}).
RELECTURES = []


def _par_id_dans(pages, tx_id):
    """L'entrée `tx_id` des pages de liste connues (lomi la rend aussi par identifiant)."""
    for page in pages:
        if isinstance(page, dict) and isinstance(page.get("data"), list):
            for entree in page["data"]:
                if isinstance(entree, dict) and entree.get("transaction_id") == tx_id:
                    return reel.copie(entree)
    raise KeyError(f"/transactions/{tx_id}")


def _routeur_reel(monkeypatch, reponses=None, pages=None):
    """Faux GET : `reponses` par chemin, `pages` de GET /transactions par curseur
    (None = première page). Note les chemins, et ("liste", curseur) pour la liste ;
    une relecture par identifiant absente de `reponses` est servie depuis les pages
    et notée à part (`RELECTURES`)."""
    appels = []
    RELECTURES.clear()

    def get(url, params=None, **kw):
        chemin = url[len(SANDBOX):]
        assert kw.get("allow_redirects") is False and kw.get("timeout") == (1, 2)
        if chemin == "/transactions":
            params = dict(params or {})
            assert params.get("limit") == 50
            appels.append(("liste", params.get("cursor")))
            r = (pages or {})[params.get("cursor")]
        elif chemin.startswith("/transactions/") and chemin not in (reponses or {}):
            tx_id = chemin.rsplit("/", 1)[1]
            RELECTURES.append(tx_id)
            r = _par_id_dans((pages or {}).values(), tx_id)
        else:
            appels.append(chemin)
            r = (reponses or {})[chemin]
        return r if isinstance(r, Rep) else Rep(r)

    monkeypatch.setattr(requests, "get", get)
    return appels


def test_reel_transaction_normalisee(monkeypatch):
    appels = _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.TRANSACTION})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert appels == [f"/transactions/{reel.TX_ID}"]
    assert r["statut"] == "completed" and r["source"] == "transaction"
    assert (r["tx_id"], r["session_id"], r["ref"], r["devise"]) == (reel.TX_ID, reel.SESSION_ID, "", "XOF")
    # Wapy reçoit le net (prix à 0,02 près), le client a payé le brut (frais inclus).
    assert r["montant"] == 9900 and type(r["montant"]) is int
    assert r["montant_net"] == 9900.02 and r["montant_brut"] == 10359
    assert r["environnement"] == "test"


def test_reel_transaction_ne_lit_jamais_l_identifiant_de_session_passe(monkeypatch):
    # La session vient de la TRANSACTION (metadata.checkoutSessionId), jamais de l'argument.
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.transaction(session="cs_autre")})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, tx_id=reel.TX_ID)
    assert r["session_id"] == "cs_autre"


@pytest.mark.parametrize("net, attendu", [
    (9900.02, 9900), (9899.6, 9900), (9900.4, 9900), (9900.5, 9901), ("9900.02", 9900), (9900, 9900),
    ("9900", 9900),
])
def test_reel_montant_net_arrondi_valeur_exacte_conservee(monkeypatch, net, attendu):
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.transaction(net_amount=net)})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert r["montant"] == attendu and type(r["montant"]) is int
    assert r["montant_net"] == float(net)


@pytest.mark.parametrize("net", [True, False, -5, "-5", 0, "0", "abc", "", None, [], {}, "1e4",
                                 float("nan"), float("inf")])
def test_reel_montant_net_illisible_est_absent(monkeypatch, net):
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.transaction(net_amount=net)})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert (r["montant"], r["montant_net"]) == (0, 0)
    assert r["montant_brut"] == 10359


def test_reel_amount_seulement_en_repli_du_net(monkeypatch):
    tx = reel.transaction(amount=12345)  # présent ET net présent : le net prime
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    assert lomi.lire_paiement_verifie(tx_id=reel.TX_ID)["montant"] == 9900
    tx = reel.transaction(amount=9900)
    del tx["net_amount"]
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert (r["montant"], r["montant_net"]) == (9900, 9900)
    del tx["amount"]
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert (r["montant"], r["montant_net"], r["montant_brut"]) == (0, 0, 10359)


@pytest.mark.parametrize("brut, attendu", [("test", "test"), (" LIVE ", "live"), ("production", "production"),
                                           ("staging", "staging"), (None, ""), (5, ""), ("", "")])
def test_reel_environnement_de_la_transaction(monkeypatch, brut, attendu):
    tx = reel.transaction(environment=brut)
    if brut is None:
        del tx["environment"]
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    assert lomi.lire_paiement_verifie(tx_id=reel.TX_ID)["environnement"] == attendu


def test_reel_session_puis_liste_paginee_transaction_en_page_2(monkeypatch):
    autres = [reel.transaction(transaction_id=f"tx_autre_{i}", session=f"cs_autre_{i}") for i in range(3)]
    appels = _routeur_reel(
        monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
        pages={None: reel.liste(autres, has_more=True, next_cursor="cur_2"),
               "cur_2": reel.liste([reel.transaction(transaction_id="tx_autre_9", session="cs_9"),
                                    reel.TRANSACTION])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None), ("liste", "cur_2")]
    assert r["statut"] == "completed" and r["source"] == "transaction"
    assert (r["tx_id"], r["session_id"], r["montant"], r["montant_brut"]) == (
        reel.TX_ID, reel.SESSION_ID, 9900, 10359)
    # Notre référence est lue sur la SESSION (la transaction n'en porte pas).
    assert (r["ref"], r["ref_session"], r["statut_session"]) == ("", reel.REF, "completed")


@pytest.mark.parametrize("statuts, choisi", [
    (["pending", "held", "completed"], "completed"),
    (["failed", "pending"], "pending"),
    (["failed", "held", "pending"], "held"),
    (["failed", "expired"], "failed"),
])
def test_reel_session_priorite_des_statuts(monkeypatch, statuts, choisi):
    txs = [reel.transaction(transaction_id=f"tx_{i}", status=st) for i, st in enumerate(statuts)]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste(txs)})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert r["statut"] == choisi and r["tx_id"] == f"tx_{statuts.index(choisi)}"


def test_reel_session_deux_transactions_completed_echec_ferme(monkeypatch):
    txs = [reel.TRANSACTION, reel.transaction(transaction_id="tx_double")]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste(txs[:1], has_more=True, next_cursor="c2"), "c2": reel.liste(txs[1:])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    # Jamais completed, jamais une transaction choisie au hasard ; signalé comme ambigu.
    assert r["statut"] == "inconnu" and r["ambigu"] is True
    assert (r["tx_id"], r["montant"], r["montant_brut"]) == ("", 0, 0)
    assert r["source"] != "session"  # jamais lu « session sans transaction » (qui peut fermer la ligne)


@pytest.mark.parametrize("statut_session", ["completed", "expired", "open"])
def test_reel_session_sans_transaction_jamais_completed(monkeypatch, statut_session):
    session = dict(reel.copie(reel.SESSION), status=statut_session)
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": session},
                           pages={None: reel.liste([reel.transaction(session="cs_autre")])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)  # ne lève pas : rien trouvé n'est pas une erreur
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None)]
    assert r["statut"] == "inconnu" and r["source"] == "session" and r["tx_id"] == ""
    assert r["statut_session"] == {"open": "pending"}.get(statut_session, statut_session)
    assert (r["montant"], r["montant_brut"], r["devise"], r["session_id"]) == (0, 0, "", "")


def test_reel_session_ignore_les_ecritures_qui_ne_sont_pas_un_paiement(monkeypatch):
    # Un remboursement « completed » de la même session n'est jamais pris pour le paiement.
    txs = [reel.transaction(status="refunded"),
           reel.transaction(transaction_id="tx_rembourse", transaction_type="refund"),
           reel.transaction(transaction_id="tx_bizarre", transaction_type=5)]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste(txs)})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"]) == ("refunded", reel.TX_ID)


def test_reel_liste_bornee_a_trois_pages(monkeypatch):
    pages = {None: reel.liste([], has_more=True, next_cursor="c1")}
    for i in range(1, 6):
        pages[f"c{i}"] = reel.liste([reel.transaction(session=f"cs_{i}")], has_more=True, next_cursor=f"c{i + 1}")
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION}, pages=pages)
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None), ("liste", "c1"), ("liste", "c2")]
    assert r["statut"] == "inconnu"


@pytest.mark.parametrize("has_more, curseur", [(False, "c2"), (True, None), (True, ""), (True, True),
                                               (True, ["c2"]), ("true", "c2")])
def test_reel_liste_s_arrete_sans_page_suivante(monkeypatch, has_more, curseur):
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                           pages={None: reel.liste([], has_more=has_more, next_cursor=curseur)})
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)["statut"] == "inconnu"
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None)]


def test_reel_liste_curseur_repete_arrete(monkeypatch):
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                           pages={None: reel.liste([], has_more=True, next_cursor="c1"),
                                  "c1": reel.liste([], has_more=True, next_cursor="c1")})
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)["statut"] == "inconnu"
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None), ("liste", "c1")]


@pytest.mark.parametrize("page", [Rep({}, 500), Rep(ValueError("x")), {"object": "list", "data": "x"}, ["x"]])
def test_reel_liste_illisible_leve(monkeypatch, page):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION}, pages={None: page})
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)


def test_reel_session_introuvable_leve_sans_lister(monkeypatch):
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": Rep({}, 404)}, pages={})
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}"]


def test_reel_session_ignore_tout_identifiant_de_transaction_qu_elle_porterait(monkeypatch):
    # La session réelle n'en porte pas ; une valeur présente n'est jamais suivie (ni chemin, ni décision).
    session = dict(reel.copie(reel.SESSION), transaction_id="../x", transactions=[{"id": "tx_s"}])
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": session},
                           pages={None: reel.liste([])})
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)["statut"] == "inconnu"
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None)]


# --- Revue, 2e passe : liste dédoublonnée, recherche tronquée, remboursements, robustesse ---

def test_r2_meme_page_rendue_deux_fois_n_est_pas_un_double_paiement(monkeypatch):
    # Curseur ignoré ou tournant : la même page revient ; une seule transaction completed.
    page = reel.liste([reel.TRANSACTION, reel.transaction(transaction_id="tx_autre", session="cs_x")],
                      has_more=True, next_cursor="c1")
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: page, "c1": dict(page, next_cursor="c2"), "c2": dict(page, has_more=False)})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"], r["ambigu"]) == ("completed", reel.TX_ID, False)


def test_r2_meme_transaction_vue_deux_fois_garde_l_etat_le_plus_avance(monkeypatch):
    # 7e passe : la liste ne sert qu'à trouver l'identifiant ; la relecture par identifiant
    # (ici l'état courant, completed) décide.
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION,
                                f"/transactions/{reel.TX_ID}": reel.TRANSACTION},
                  pages={None: reel.liste([reel.transaction(status="pending")], has_more=True, next_cursor="c1"),
                         "c1": reel.liste([reel.TRANSACTION])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"], r["ambigu"]) == ("completed", reel.TX_ID, False)


def test_r2_deux_transactions_completed_distinctes_restent_ambigues(monkeypatch):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([reel.TRANSACTION, reel.TRANSACTION,
                                           reel.transaction(transaction_id="tx_double")])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["ambigu"], r["tx_id"]) == ("inconnu", True, "")


def test_r2_entree_sans_identifiant_de_transaction_ignoree(monkeypatch):
    sans_id = reel.transaction()
    del sans_id["transaction_id"]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([sans_id])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["source"]) == ("inconnu", "session")


@pytest.mark.parametrize("pages", [
    # 3 pages lues, `has_more` encore vrai.
    {None: reel.liste([], has_more=True, next_cursor="c1"), "c1": reel.liste([], has_more=True, next_cursor="c2"),
     "c2": reel.liste([], has_more=True, next_cursor="c3")},
    # Curseur répété.
    {None: reel.liste([], has_more=True, next_cursor="c1"), "c1": reel.liste([], has_more=True, next_cursor="c1")},
    # Page suivante annoncée sans curseur utilisable.
    {None: reel.liste([], has_more=True, next_cursor=None)},
])
def test_r2_recherche_tronquee_n_est_jamais_rien_trouve(monkeypatch, pages):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION}, pages=pages)
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["source"], r["tronquee"]) == ("inconnu", "liste_tronquee", True)
    assert r["statut_session"] == "completed" and r["tx_id"] == ""


def test_r2_recherche_complete_rien_trouve_n_est_pas_tronquee(monkeypatch):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([], has_more=False)})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["source"], r["tronquee"]) == ("session", False)


def test_r2_recherche_tronquee_qui_trouve_une_transaction_la_rend_marquee(monkeypatch):
    pages = {None: reel.liste([reel.transaction(status="failed")], has_more=True, next_cursor="c1"),
             "c1": reel.liste([], has_more=True, next_cursor="c2"), "c2": reel.liste([], has_more=True, next_cursor="c3")}
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION}, pages=pages)
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"], r["tronquee"], r["par_liste"]) == ("failed", reel.TX_ID, True, True)


def test_r2_lecture_par_identifiant_n_est_pas_par_liste(monkeypatch):
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.TRANSACTION})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert (r["par_liste"], r["tronquee"]) == (False, False)


@pytest.mark.parametrize("brut, attendu", [
    (0, 0), ("0", 0), (None, 0), ("", 0), (500, 500), ("500", 500), (458.98, 458.98), ("458.98", 458.98),
    ("abc", None), (True, None), (-5, None), ([], None), (float("nan"), None), (10 ** 400, None),
])
def test_r2_montant_rembourse_normalise(monkeypatch, brut, attendu):
    tx = reel.transaction(refunded_amount=brut)
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    assert lomi.lire_paiement_verifie(tx_id=reel.TX_ID)["montant_rembourse"] == attendu


def test_r2_montant_rembourse_absent_vaut_zero(monkeypatch):
    tx = reel.transaction()
    del tx["refunded_amount"]
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    assert lomi.lire_paiement_verifie(tx_id=reel.TX_ID)["montant_rembourse"] == 0


@pytest.mark.parametrize("champ", ["net_amount", "gross_amount"])
def test_r2_entier_geant_ne_leve_pas(monkeypatch, champ):
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.transaction(**{champ: 10 ** 400})})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert (r["montant"] if champ == "net_amount" else r["montant_brut"]) == 0


def test_r2_une_entree_etrange_ne_casse_pas_la_liste(monkeypatch):
    etranges = ["x", None, 5, [], {"transaction_id": "tx_g", "net_amount": 10 ** 400, "refunded_amount": 10 ** 400,
                                    "metadata": {"checkoutSessionId": reel.SESSION_ID}, "status": {"a": 1}}]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: {"object": "list", "data": etranges + [reel.copie(reel.TRANSACTION)], "has_more": False}})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"]) == ("completed", reel.TX_ID)


def test_r2_transaction_relue_differente_de_celle_demandee_refusee(monkeypatch):
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": reel.transaction(transaction_id="tx_autre")})
    with pytest.raises(lomi.LomiError) as e:
        lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert "tx_autre" not in str(e.value)


@pytest.mark.parametrize("genre, statut", [("payment", "completed"), ("PAYMENT", "completed"), (None, "completed"),
                                           ("refund", "inconnu"), ("payout", "inconnu"), (5, "inconnu")])
def test_r2_lecture_par_identifiant_seulement_un_paiement(monkeypatch, genre, statut):
    tx = reel.transaction(transaction_type=genre)
    if genre is None:
        del tx["transaction_type"]
    _routeur_reel(monkeypatch, {f"/transactions/{reel.TX_ID}": tx})
    r = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert r["statut"] == statut
    if statut == "inconnu":  # jamais une transaction à noter ni une session pour rapprocher
        assert (r["tx_id"], r["session_id"], r["montant"]) == ("", "", 0)


# --- Revue, 3e passe ------------------------------------------------------------------

from datetime import datetime as _dt  # noqa: E402


@pytest.mark.parametrize("premier, second, par_id, attendu", [
    (0, 500, 500, 500), (500, 0, 0, 0), (100, 500, 100, 100),
    (0, "abc", "abc", None), ("abc", 0, 0, 0),
])
def test_r3_meme_transaction_deux_fois_au_meme_rang_la_relecture_par_identifiant_decide(
        monkeypatch, premier, second, par_id, attendu):
    # 7e passe : deux copies d'une même transaction dans la liste ne font qu'un identifiant ;
    # le remboursement retenu est celui de la relecture par identifiant (la seule qui le porte).
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION,
                                f"/transactions/{reel.TX_ID}": reel.transaction(refunded_amount=par_id)},
                  pages={None: reel.liste([reel.transaction(refunded_amount=premier)], has_more=True, next_cursor="c1"),
                         "c1": reel.liste([reel.transaction(refunded_amount=second)])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"], r["ambigu"]) == ("completed", reel.TX_ID, False)
    assert r["montant_rembourse"] == attendu


def test_r3_entree_completed_sans_identifiant_a_cote_d_un_echec(monkeypatch):
    sans_id = reel.transaction()
    del sans_id["transaction_id"]
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([sans_id, reel.transaction(transaction_id="tx_echec", status="failed")])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    # L'entrée sans identifiant n'est jamais choisie, mais elle est signalée : un échec ne fermera rien.
    assert (r["statut"], r["tx_id"], r["completed_sans_id"]) == ("failed", "tx_echec", True)


def test_r3_pas_d_entree_completed_sans_identifiant_par_defaut(monkeypatch):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([reel.transaction(status="failed")])})
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)["completed_sans_id"] is False


DEPUIS = _dt(2026, 10, 27, 9, 0, 0)  # création de la ligne (UTC, sans fuseau, comme en base)


@pytest.mark.parametrize("cree, arret", [
    ("2026-10-27T06:00:00+00:00", True),     # plus ancienne que la ligne (marge comprise) : on s'arrête
    ("2026-10-27T05:59:59Z", True),
    ("2026-10-27T08:30:00+00:00", False),    # dans la marge (horloges) : on continue
    ("2026-10-27T09:30:00+00:00", False),    # plus récente : on continue
    (None, False), ("pas une date", False), (12345, False),  # absente ou illisible : on continue
])
def test_r3_pagination_arretee_des_qu_une_entree_precede_la_ligne(monkeypatch, cree, arret):
    entree = reel.transaction(transaction_id="tx_vieux", session="cs_vieux")
    if cree is not None:
        entree["created_at"] = cree
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                           pages={None: reel.liste([entree], has_more=True, next_cursor="c1"),
                                  "c1": reel.liste([reel.TRANSACTION])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=DEPUIS)
    if arret:
        # Les pages suivantes sont plus anciennes encore : la recherche est complète, pas tronquée.
        assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None)]
        assert (r["statut"], r["source"], r["tronquee"]) == ("inconnu", "session", False)
    else:
        assert appels[-1] == ("liste", "c1") and r["statut"] == "completed"


def test_r3_sans_date_de_ligne_la_pagination_continue(monkeypatch):
    entree = reel.transaction(transaction_id="tx_vieux", session="cs_vieux", created_at="2020-01-01T00:00:00Z")
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                  pages={None: reel.liste([entree], has_more=True, next_cursor="c1"), "c1": reel.liste([reel.TRANSACTION])})
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)["statut"] == "completed"


# --- Confirmé par le support lomi (27/10/2026) -------------------------------------------

def _routeur_filtres(monkeypatch, session, repondre):
    """Faux GET : la session, puis `repondre(params)` pour GET /transactions. Note les params ;
    la relecture par identifiant est servie depuis `repondre({})` et notée à part (`RELECTURES`)."""
    vus = []
    RELECTURES.clear()

    def get(url, params=None, **kw):
        chemin = url[len(SANDBOX):]
        if chemin.startswith("/checkout-sessions/"):
            vus.append(("session", None))
            return Rep(reel.copie(session))
        if chemin.startswith("/transactions/"):
            tx_id = chemin.rsplit("/", 1)[1]
            RELECTURES.append(tx_id)
            return Rep(_par_id_dans([repondre({})], tx_id))
        assert chemin == "/transactions"
        vus.append(("liste", dict(params or {})))
        return Rep(repondre(dict(params or {})))

    monkeypatch.setattr(requests, "get", get)
    return vus


def _filtrees(txs):
    """lomi qui applique vraiment les filtres `status` et `type`."""
    def repondre(params):
        garde = [t for t in txs if ("status" not in params or t["status"] == params["status"])
                 and ("type" not in params or t["transaction_type"] == params["type"])]
        return reel.liste(garde)
    return repondre


def test_support_la_liste_demande_les_paiements_completed_depuis_la_ligne(monkeypatch):
    vus = _routeur_filtres(monkeypatch, reel.SESSION, _filtrees([reel.TRANSACTION]))
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=_dt(2026, 10, 27, 9, 1, 0))
    assert r["statut"] == "completed" and r["tx_id"] == reel.TX_ID
    assert vus == [("session", None), ("liste", {"limit": 50, "status": "completed", "type": "payment",
                                                 "startDate": "2026-10-27T08:56:00Z"})]


def test_support_sans_date_de_ligne_pas_de_startdate(monkeypatch):
    vus = _routeur_filtres(monkeypatch, reel.SESSION, _filtrees([reel.TRANSACTION]))
    lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert vus[1] == ("liste", {"limit": 50, "status": "completed", "type": "payment"})


@pytest.mark.parametrize("filtre_ignore", [False, True])
def test_support_filtres_jamais_crus_sur_parole(monkeypatch, filtre_ignore):
    # lomi applique ou ignore les filtres : statut, type et session sont revérifiés ici.
    txs = [reel.transaction(transaction_id="tx_r", transaction_type="refund"),
           reel.transaction(transaction_id="tx_s", session="cs_autre"),
           reel.transaction(transaction_id="tx_f", status="failed"),
           reel.TRANSACTION]
    repondre = (lambda params: reel.liste(txs)) if filtre_ignore else _filtrees(txs)
    _routeur_filtres(monkeypatch, reel.SESSION, repondre)
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["tx_id"], r["ambigu"]) == ("completed", reel.TX_ID, False)


@pytest.mark.parametrize("statut_session, avec_echecs, deuxieme", [
    ("failed", False, True),       # session échouée/annulée : l'échec lu ferme la ligne (I3)
    ("open", True, True),          # ligne de plus de 2 h : held/pending/failed comptent
    ("open", False, False),        # ligne récente, session ouverte : rien de plus à apprendre
    ("completed", True, False),    # session payée : jamais fermée, inutile
    ("expired", True, True),       # 4e passe : session expirée, plus de 2 h : held/pending empêchent la fermeture
    ("expired", False, False),     # session expirée récente : aucune règle de fermeture ne s'applique encore
])
def test_support_seconde_requete_sans_statut_seulement_si_utile(monkeypatch, statut_session, avec_echecs, deuxieme):
    echec = reel.transaction(transaction_id="tx_f", status="failed")
    vus = _routeur_filtres(monkeypatch, dict(reel.copie(reel.SESSION), status=statut_session), _filtrees([echec]))
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=_dt(2026, 10, 27, 9, 1, 0),
                                   avec_echecs=avec_echecs)
    listes = [v[1] for v in vus if v[0] == "liste"]
    if deuxieme:
        assert listes == [{"limit": 50, "status": "completed", "type": "payment", "startDate": "2026-10-27T08:56:00Z"},
                          {"limit": 50, "type": "payment", "startDate": "2026-10-27T08:56:00Z"}]
        assert (r["statut"], r["tx_id"], r["par_liste"]) == ("failed", "tx_f", True)
    else:
        assert len(listes) == 1
        assert r["statut"] == "inconnu" and r["tx_id"] == ""


def test_support_pas_de_seconde_requete_quand_un_completed_est_trouve(monkeypatch):
    vus = _routeur_filtres(monkeypatch, dict(reel.copie(reel.SESSION), status="failed"), _filtrees([reel.TRANSACTION]))
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, avec_echecs=True)["statut"] == "completed"
    assert len([v for v in vus if v[0] == "liste"]) == 1


def test_support_curseur_faux_ne_boucle_ni_ne_compte_deux_fois(monkeypatch):
    # Paramètre de page ignoré : la même page revient à chaque appel. Bornée à 3 pages,
    # dédoublonnée : jamais « deux transactions completed ».
    vus = _routeur_filtres(monkeypatch, reel.SESSION,
                           lambda params: reel.liste([reel.TRANSACTION], has_more=True, next_cursor="c_" + str(len(vus))))
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert (r["statut"], r["ambigu"], r["tx_id"]) == ("completed", False, reel.TX_ID)
    assert len([v for v in vus if v[0] == "liste"]) == 3


class RepEnTetes(Rep):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data, status)
        self.headers = headers or {}


@pytest.mark.parametrize("entete, attendu", [("120", 120), ("9999", 300), (" 7 ", 7), ("0", 1), ("abc", 60),
                                             (None, 60), ("-5", 60), ("Wed, 21 Oct 2026 07:28:00 GMT", 60)])
def test_support_limite_de_debit_en_lecture(monkeypatch, entete, attendu):
    en_tetes = {} if entete is None else {"Retry-After": entete}
    monkeypatch.setattr(requests, "get", lambda url, **kw: RepEnTetes({}, 429, en_tetes))
    with pytest.raises(lomi.LomiLimiteError) as e:
        lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert isinstance(e.value, lomi.LomiError)
    assert "limite de débit lomi (429)" in str(e.value) and e.value.retry_after == attendu
    assert "lomi_sk_test_abc" not in str(e.value)


def test_support_limite_de_debit_sur_la_liste_et_a_la_creation(monkeypatch):
    def get(url, params=None, **kw):
        if "/checkout-sessions/" in url:
            return Rep(reel.copie(reel.SESSION))
        return RepEnTetes({}, 429, {"Retry-After": "30"})

    monkeypatch.setattr(requests, "get", get)
    with pytest.raises(lomi.LomiLimiteError) as e:
        lomi.lire_paiement_verifie(session_id=reel.SESSION_ID)
    assert e.value.retry_after == 30
    monkeypatch.setattr(requests, "post", lambda url, **kw: RepEnTetes({}, 429, {"retry-after": "45"}))
    with pytest.raises(lomi.LomiLimiteError) as e:
        lomi.create_checkout(9900, "t", "r", "https://ok", "https://ko")
    assert e.value.retry_after == 45 and "limite de débit lomi (429)" in str(e.value)


def test_support_autre_erreur_http_n_est_pas_une_limite(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda url, **kw: RepEnTetes({}, 503, {"Retry-After": "5"}))
    with pytest.raises(lomi.LomiError) as e:
        lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert not isinstance(e.value, lomi.LomiLimiteError)


def test_support_adresse_live_par_defaut(monkeypatch):
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_abc")
    monkeypatch.delenv("LOMI_API_BASE", raising=False)
    assert lomi.configure() is True
    assert lomi.base_url() == "https://api.lomi.africa"
    monkeypatch.setenv("LOMI_API_BASE", "   ")
    assert lomi.configure() is True and lomi.base_url() == "https://api.lomi.africa"
    monkeypatch.setenv("LOMI_API_BASE", "https://autre.lomi.example/")
    assert lomi.base_url() == "https://autre.lomi.example"


@pytest.mark.parametrize("mode, cle, base, attendu", [
    ("live", "lomi_sk_test_abc", "", False),               # clé de test en live : refusée
    ("live", "lomi_sk_abc", "http://api.lomi.africa", False),  # https seulement
    ("live", "sk_abc", "", False),                          # pas une clé lomi
    ("sandbox", "lomi_sk_abc", "", False),                  # clé live en sandbox : refusée
    ("sandbox", "lomi_sk_test_abc", "", True),
])
def test_support_la_cle_choisit_l_environnement(monkeypatch, mode, cle, base, attendu):
    monkeypatch.setenv("LOMI_ENV", mode)
    monkeypatch.setenv("LOMI_SECRET_KEY", cle)
    monkeypatch.setenv("LOMI_API_BASE", base)
    assert lomi.configure() is attendu


def test_support_sandbox_garde_son_adresse(monkeypatch):
    monkeypatch.setenv("LOMI_API_BASE", "https://api.lomi.africa")
    assert lomi.base_url() == "https://sandbox.api.lomi.africa"


# --- Revue, 4e passe ------------------------------------------------------------------

from datetime import timezone as _tz  # noqa: E402


@pytest.mark.parametrize("depuis, attendu", [
    (_dt(2026, 10, 27, 9, 1, 0, tzinfo=_tz.utc), "2026-10-27T08:56:00Z"),
    (_dt(2026, 10, 27, 10, 1, 0, tzinfo=_tz(timedelta(hours=1))), "2026-10-27T08:56:00Z"),  # converti en UTC
    (_dt(2026, 10, 27, 9, 1, 0), "2026-10-27T08:56:00Z"),                                  # sans fuseau : UTC
])
def test_r4_depuis_avec_ou_sans_fuseau_normalise_en_utc(monkeypatch, depuis, attendu):
    cree = dict(reel.copie(reel.TRANSACTION), created_at="2026-10-27T09:02:00+00:00")
    vus = _routeur_filtres(monkeypatch, reel.SESSION, _filtrees([cree]))
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=depuis)
    assert (r["statut"], r["tx_id"]) == ("completed", reel.TX_ID)  # jamais perdue par une comparaison
    assert vus[1][1]["startDate"] == attendu


@pytest.mark.parametrize("cree", ["2026-10-27T09:02:00", "2026-10-27T09:02:00+00:00", "2026-10-27T09:02:00Z",
                                  "pas une date", 5])
def test_r4_comparaison_de_dates_ne_perd_jamais_une_entree(monkeypatch, cree):
    tx = dict(reel.copie(reel.TRANSACTION), created_at=cree)
    _routeur_filtres(monkeypatch, reel.SESSION, _filtrees([tx]))
    depuis = _dt(2026, 10, 27, 9, 1, 0, tzinfo=_tz.utc)
    assert lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=depuis)["statut"] == "completed"


def test_r4_arret_de_pagination_avec_depuis_conscient_du_fuseau(monkeypatch):
    vieux = reel.transaction(transaction_id="tx_vieux", session="cs_vieux", created_at="2026-10-27T05:00:00Z")
    appels = _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION},
                           pages={None: reel.liste([vieux], has_more=True, next_cursor="c1"),
                                  "c1": reel.liste([reel.TRANSACTION])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, depuis=_dt(2026, 10, 27, 9, 0, 0, tzinfo=_tz.utc))
    assert appels == [f"/checkout-sessions/{reel.SESSION_ID}", ("liste", None)]
    assert r["tronquee"] is False



# --- Revue, 7e passe : paiement par carte (référence dans la transaction), relecture par identifiant ---

SESSION_CARTE = dict(reel.copie(reel.SESSION), checkout_session_id="cs_carte", metadata={"wapy_ref": reel.CARTE_REF})


def _routeur_carte(monkeypatch, entrees, par_id=None):
    # Liste : entrées au format de la liste (environment NULL) ; par identifiant : la réponse complète.
    vus = []
    par_id = {reel.CARTE_TX_ID: reel.CARTE} if par_id is None else par_id

    def get(url, params=None, **kw):
        chemin = url[len(SANDBOX):]
        if chemin.startswith("/checkout-sessions/"):
            vus.append("session")
            return Rep(reel.copie(SESSION_CARTE))
        if chemin == "/transactions":
            vus.append("liste")
            return Rep(reel.liste(entrees))
        tx_id = chemin.rsplit("/", 1)[1]
        vus.append(("id", tx_id))
        r = par_id[tx_id]
        return r if isinstance(r, Rep) else Rep(reel.copie(r))

    monkeypatch.setattr(requests, "get", get)
    return vus


def test_r7_carte_trouvee_par_wapy_ref_puis_relue_par_identifiant(monkeypatch):
    vus = _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE)])
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)
    assert vus == ["session", "liste", ("id", reel.CARTE_TX_ID)]
    # La décision vient de la relecture par identifiant : elle seule porte l'environnement.
    assert (r["statut"], r["tx_id"], r["ref"], r["environnement"], r["par_liste"]) == (
        "completed", reel.CARTE_TX_ID, reel.CARTE_REF, "test", True)
    assert (r["montant_brut"], r["montant_net"]) == (3404, 2932.74)


def test_r7_sans_wapy_ref_la_carte_n_est_pas_trouvee(monkeypatch):
    vus = _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE)])
    r = lomi.lire_paiement_verifie(session_id="cs_carte")
    assert r["statut"] == "inconnu" and r["tx_id"] == "" and ("id", reel.CARTE_TX_ID) not in vus


@pytest.mark.parametrize("ref", ["autre_reference", ""])
def test_r7_wapy_ref_d_une_autre_ligne_ne_correspond_jamais(monkeypatch, ref):
    autre = reel.en_liste(dict(reel.copie(reel.CARTE), metadata={"wapy_ref": "ref_d_une_autre_ligne"}))
    vus = _routeur_carte(monkeypatch, [autre])
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=ref)
    assert r["statut"] == "inconnu" and all(not isinstance(v, tuple) for v in vus)


def test_r7_mtn_trouvee_par_session_puis_relue_par_identifiant(monkeypatch):
    _routeur_reel(monkeypatch, {f"/checkout-sessions/{reel.SESSION_ID}": reel.SESSION,
                                f"/transactions/{reel.TX_ID}": reel.TRANSACTION},
                  pages={None: reel.liste([reel.en_liste(reel.TRANSACTION)])})
    r = lomi.lire_paiement_verifie(session_id=reel.SESSION_ID, wapy_ref="une_ref_sans_rapport")
    assert (r["statut"], r["tx_id"], r["environnement"], r["par_liste"]) == ("completed", reel.TX_ID, "test", True)


def test_r7_deux_completed_distinctes_par_l_une_ou_l_autre_cle_sont_ambigues(monkeypatch):
    mtn = reel.en_liste(reel.transaction(session="cs_carte"))
    vus = _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE), mtn])
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)
    assert (r["statut"], r["ambigu"]) == ("inconnu", True)
    assert all(not isinstance(v, tuple) for v in vus)  # aucune relecture : rien n'est choisi


def test_r7_meme_transaction_par_les_deux_cles_n_est_pas_ambigue(monkeypatch):
    double = reel.en_liste(dict(reel.copie(reel.CARTE),
                                metadata=dict(reel.CARTE["metadata"], checkoutSessionId="cs_carte")))
    _routeur_carte(monkeypatch, [double, reel.en_liste(reel.CARTE)])
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)
    assert (r["statut"], r["ambigu"], r["tx_id"]) == ("completed", False, reel.CARTE_TX_ID)


def test_r7_la_relecture_par_identifiant_fait_foi(monkeypatch):
    # La liste dit « completed » ; la transaction relue est remboursée : c'est elle qui décide.
    _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE)],
                   par_id={reel.CARTE_TX_ID: dict(reel.copie(reel.CARTE), refunded_amount=500)})
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)
    assert (r["statut"], r["montant_rembourse"]) == ("completed", 500)


@pytest.mark.parametrize("panne, erreur", [(Rep({}, 503), lomi.LomiError), (None, lomi.LomiLimiteError)])
def test_r7_relecture_par_identifiant_impossible_leve(monkeypatch, panne, erreur):
    class Rep429(Rep):
        headers = {"Retry-After": "30"}

    reponse = panne if panne is not None else Rep429({}, 429)
    _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE)], par_id={reel.CARTE_TX_ID: reponse})
    with pytest.raises(erreur):
        lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)


def test_r7_relecture_rend_une_autre_transaction_leve(monkeypatch):
    _routeur_carte(monkeypatch, [reel.en_liste(reel.CARTE)],
                   par_id={reel.CARTE_TX_ID: dict(reel.copie(reel.CARTE), transaction_id="tx_autre")})
    with pytest.raises(lomi.LomiError):
        lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)


@pytest.mark.parametrize("ident", ["../x", "a b", "t" * 121])
def test_r7_identifiant_de_liste_hors_format_jamais_dans_une_url(monkeypatch, ident):
    vus = _routeur_carte(monkeypatch, [reel.en_liste(dict(reel.copie(reel.CARTE), transaction_id=ident))])
    r = lomi.lire_paiement_verifie(session_id="cs_carte", wapy_ref=reel.CARTE_REF)
    assert r["statut"] == "inconnu" and r["completed_sans_id"] is True
    assert vus == ["session", "liste"]
