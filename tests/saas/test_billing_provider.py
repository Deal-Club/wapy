"""Choix du fournisseur de facturation (lomi par défaut, GeniusPay en secours)."""
import logging

import pytest

from saas import billing


@pytest.fixture(autouse=True)
def env_vide(monkeypatch):
    for nom in ("BILLING_PROVIDER", "LOMI_SECRET_KEY", "LOMI_WEBHOOK_SECRET", "LOMI_ENV",
                "LOMI_API_BASE", "LOMI_SANDBOX_TENANTS", "GENIUSPAY_API_KEY", "GENIUSPAY_API_SECRET"):
        monkeypatch.delenv(nom, raising=False)


def _lomi_configure(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("LOMI_ENV", "sandbox")


def _geniuspay_configure(monkeypatch):
    monkeypatch.setenv("GENIUSPAY_API_KEY", "pk")
    monkeypatch.setenv("GENIUSPAY_API_SECRET", "sk")


def test_provider_actif_defaut_et_bascule(monkeypatch):
    # Rien de configuré : GeniusPay (le code historique).
    assert billing.provider_actif() == "geniuspay"
    # Clés lomi de SANDBOX posées, fournisseur vide : GeniusPay reste le défaut (C1).
    _lomi_configure(monkeypatch)
    assert billing.provider_actif() == "geniuspay"
    # Bascule manuelle vers le secours, même avec lomi configuré.
    monkeypatch.setenv("BILLING_PROVIDER", "geniuspay")
    assert billing.provider_actif() == "geniuspay"
    # Casse et espaces tolérés.
    monkeypatch.setenv("BILLING_PROVIDER", "  GeniusPay ")
    assert billing.provider_actif() == "geniuspay"
    monkeypatch.setenv("BILLING_PROVIDER", " LOMI ")
    assert billing.provider_actif() == "lomi"
    # Valeur inconnue : ignorée, retour au défaut (GeniusPay en sandbox).
    monkeypatch.setenv("BILLING_PROVIDER", "stripe")
    assert billing.provider_actif() == "geniuspay"
    # lomi forcé alors qu'il n'est pas configuré : le choix est respecté.
    monkeypatch.delenv("LOMI_SECRET_KEY")
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    assert billing.provider_actif() == "lomi"


def test_billing_enabled_suit_le_fournisseur_actif(monkeypatch):
    assert not billing.billing_enabled()
    # GeniusPay seul configuré, choisi par défaut : actif.
    _geniuspay_configure(monkeypatch)
    assert billing.billing_enabled()
    # lomi forcé sans ses clés : désactivé, même si GeniusPay a les siennes.
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    assert not billing.billing_enabled()
    # lomi configuré et choisi : actif.
    _lomi_configure(monkeypatch)
    assert billing.billing_enabled()
    # GeniusPay forcé sans ses clés : désactivé, même si lomi a les siennes.
    monkeypatch.delenv("GENIUSPAY_API_KEY")
    monkeypatch.setenv("BILLING_PROVIDER", "geniuspay")
    assert not billing.billing_enabled()
    # Mode lomi incohérent (clé de test en live) : désactivé (échec fermé).
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    monkeypatch.setenv("LOMI_ENV", "live")
    assert not billing.billing_enabled()


@pytest.fixture
def journal():
    """Messages de `wapy.saas`, captés sur le logger lui-même : `app.py` coupe la
    propagation de « wapy » vers la racine, ce qui aveugle `caplog`."""
    lignes = []

    class _H(logging.Handler):
        def emit(self, record):
            lignes.append(record.getMessage())

    lg = logging.getLogger("wapy.saas")
    h, niveau = _H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    yield lignes
    lg.removeHandler(h)
    lg.setLevel(niveau)


def test_valeur_inconnue_journalisee_une_seule_fois(monkeypatch, journal):
    monkeypatch.setattr(billing, "_DEJA_SIGNALE", set())
    monkeypatch.setenv("BILLING_PROVIDER", "stripe")
    for _ in range(3):
        assert billing.provider_actif() == "geniuspay"
        billing.billing_enabled()
    msgs = list(journal)
    assert len(msgs) == 1 and "BILLING_PROVIDER" in msgs[0]


def test_cles_lomi_incoherentes_journalisees_une_seule_fois(monkeypatch, journal):
    monkeypatch.setattr(billing, "_DEJA_SIGNALE", set())
    _lomi_configure(monkeypatch)
    monkeypatch.setenv("LOMI_ENV", "live")  # clé de test en live : lomi refusé
    for _ in range(3):
        assert billing.provider_actif() == "geniuspay"
    msgs = list(journal)
    assert len(msgs) == 1 and "lomi" in msgs[0].lower()
    assert "lomi_sk_test_abc" not in msgs[0]  # jamais la clé dans le journal
    # Sans aucune clé lomi : rien à signaler.
    monkeypatch.setattr(billing, "_DEJA_SIGNALE", set())
    journal.clear()
    for nom in ("LOMI_SECRET_KEY", "LOMI_WEBHOOK_SECRET"):
        monkeypatch.delenv(nom)
    assert billing.provider_actif() == "geniuspay"
    assert journal == []


# --- C1 : la sandbox ne facture jamais un vrai client ---------------------------

def _lomi_live(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_API_BASE", "https://api.lomi.example")


def test_live_configure_choisit_lomi_par_defaut(monkeypatch):
    _lomi_live(monkeypatch)
    assert billing.provider_actif() == "lomi"
    assert billing.provider_pour(7) == "lomi"
    assert billing.billing_enabled_pour(7) is True


def test_sandbox_sans_fournisseur_explicite_reste_sur_geniuspay(monkeypatch):
    _lomi_configure(monkeypatch)
    _geniuspay_configure(monkeypatch)
    monkeypatch.setenv("LOMI_SANDBOX_TENANTS", "7")  # la liste blanche seule ne suffit pas
    assert billing.provider_actif() == "geniuspay"
    assert billing.provider_pour(7) == "geniuspay"
    assert billing.billing_enabled_pour(7) is True


@pytest.mark.parametrize("liste, tenant, attendu", [
    ("", 7, "geniuspay"),
    ("3,8", 7, "geniuspay"),
    ("7", 7, "lomi"),
    (" 3 , 7 ,", 7, "lomi"),
    ("x,7a,07", 7, "geniuspay"),  # valeurs illisibles ignorées : jamais de devinette
])
def test_sandbox_lomi_force_seulement_pour_la_liste_blanche(monkeypatch, liste, tenant, attendu):
    _lomi_configure(monkeypatch)
    _geniuspay_configure(monkeypatch)
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    monkeypatch.setenv("LOMI_SANDBOX_TENANTS", liste)
    assert billing.provider_actif() == "lomi"
    assert billing.provider_pour(tenant) == attendu
    assert billing.billing_enabled_pour(tenant) is True


def test_geniuspay_actif_vaut_pour_tous(monkeypatch):
    _lomi_live(monkeypatch)
    monkeypatch.setenv("BILLING_PROVIDER", "geniuspay")
    monkeypatch.setenv("LOMI_SANDBOX_TENANTS", "7")
    assert billing.provider_pour(7) == "geniuspay"
    assert billing.billing_enabled_pour(7) is False  # GeniusPay sans ses clés


def test_billing_enabled_pour_suit_le_fournisseur_du_tenant(monkeypatch):
    _lomi_configure(monkeypatch)
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    monkeypatch.setenv("LOMI_SANDBOX_TENANTS", "7")
    # Tenant hors liste : GeniusPay, qui n'a pas de clés ici.
    assert billing.billing_enabled_pour(8) is False
    assert billing.billing_enabled_pour(7) is True


def test_lomi_force_mais_inutilisable_journalise_une_fois(monkeypatch, journal):
    monkeypatch.setattr(billing, "_DEJA_SIGNALE", set())
    monkeypatch.setenv("BILLING_PROVIDER", "lomi")
    for _ in range(3):
        assert billing.provider_actif() == "lomi"
    msgs = [m for m in journal if "BILLING_PROVIDER" in m]
    assert len(msgs) == 1 and "lomi" in msgs[0]
    # lomi utilisable : rien à signaler.
    monkeypatch.setattr(billing, "_DEJA_SIGNALE", set())
    journal.clear()
    _lomi_live(monkeypatch)
    assert billing.provider_actif() == "lomi"
    assert journal == []
