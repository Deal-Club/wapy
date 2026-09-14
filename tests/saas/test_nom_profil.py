"""Le nom affiché au destinataire.

WhatsApp montre le nom du téléphone qui a scanné le QR code, jamais celui de
l'établissement : « Yop » au lieu de « Unico ». Ces tests fixent le contrat de
la correction.
"""
from types import SimpleNamespace

from saas import wa


class _Reponse:
    def __init__(self, data=None, ok=True, code=200):
        self._data = data or {}
        self.ok = ok
        self.status_code = code

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


def _tenant(nom, tid=2):
    return SimpleNamespace(id=tid, name=nom)


def test_le_nom_de_l_etablissement_est_pousse_a_whatsapp(monkeypatch):
    envoye = {}
    monkeypatch.setattr(wa.requests, "get", lambda *a, **k: _Reponse({"name": "Yop"}))

    def faux_put(url, json, headers, timeout):
        envoye["url"] = url
        envoye["nom"] = json["name"]
        return _Reponse()

    monkeypatch.setattr(wa.requests, "put", faux_put)
    assert wa.definir_nom_profil(_tenant("Unico")) == "defini"
    assert envoye["nom"] == "Unico"
    assert envoye["url"].endswith("/api/t2/profile/name")


def test_un_nom_deja_correct_n_est_pas_reecrit(monkeypatch):
    """La transition vers WORKING se rejoue à chaque reconnexion ; réécrire le
    profil à chaque fois exposerait le compte pour rien."""
    monkeypatch.setattr(wa.requests, "get", lambda *a, **k: _Reponse({"name": "Unico"}))

    def interdit(*a, **k):
        raise AssertionError("le profil ne doit pas être réécrit")

    monkeypatch.setattr(wa.requests, "put", interdit)
    assert wa.definir_nom_profil(_tenant("Unico")) == "deja-a-jour"


def test_le_nom_est_tronque_a_la_limite_whatsapp(monkeypatch):
    """WhatsApp refuse au-delà de 25 caractères : tronquer vaut mieux qu'un
    appel rejeté qui laisserait le numéro affiché."""
    envoye = {}
    monkeypatch.setattr(wa.requests, "get", lambda *a, **k: _Reponse({"name": ""}))
    monkeypatch.setattr(wa.requests, "put",
                        lambda url, json, headers, timeout: envoye.update(json) or _Reponse())
    wa.definir_nom_profil(_tenant("A" * 40))
    assert len(envoye["name"]) == wa.NOM_PROFIL_MAX


def test_un_tenant_sans_nom_ne_touche_pas_au_profil(monkeypatch):
    monkeypatch.setattr(wa.requests, "put",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("pas d'appel")))
    assert wa.definir_nom_profil(_tenant("   ")) == "sans-nom"


def test_une_panne_waha_ne_fait_pas_echouer_l_appelant(monkeypatch):
    """Appelée depuis le webhook : un nom d'affichage ne doit jamais casser la
    réception des messages."""
    def casse(*a, **k):
        raise RuntimeError("WAHA injoignable")

    monkeypatch.setattr(wa.requests, "get", casse)
    monkeypatch.setattr(wa.requests, "put", casse)
    assert wa.definir_nom_profil(_tenant("Unico")) == "echec"
