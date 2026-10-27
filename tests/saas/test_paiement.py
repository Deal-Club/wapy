"""Logique de paiement neutre : démarrer, appliquer, traiter une relecture."""
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from saas import billing, lomi, models, paiement
from saas.app import create_app
from saas.db import Base, make_engine

MAINTENANT = datetime(2026, 10, 26, 12, 0, 0)
PERIODE = timedelta(days=billing.PERIOD_DAYS)


@pytest.fixture
def sf():
    eng = make_engine("sqlite://")
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, future=True)


@pytest.fixture
def sf_fichier(tmp_path):
    # Base sur fichier (et non en mémoire, connexion partagée) : une autre session
    # ne voit que ce qui est réellement validé, ce qui prouve les commits.
    eng = make_engine(f"sqlite:///{(tmp_path / 'wapy.db').as_posix()}")
    Base.metadata.create_all(eng)
    yield sessionmaker(bind=eng, future=True)
    eng.dispose()


@pytest.fixture(autouse=True)
def alertes(monkeypatch):
    envoyees = []
    monkeypatch.setattr(paiement.telegram, "envoyer", lambda texte, *a, **k: envoyees.append(texte) or True)
    # Mémoire « une alerte par paiement et par processus » : vierge à chaque test
    # (les bases de test réutilisent les mêmes identifiants).
    monkeypatch.setattr(paiement, "_INDETERMINES", set(), raising=False)
    # Mémoires « une fois par jour » et du rattrapage : vierges aussi, l'ordre des tests ne compte pas.
    for memoire in ("_AVERTIS", "_GARDES_SIGNALES", "_DERNIERS_ESSAIS", "_ERREURS_CONSECUTIVES",
                    "_ERREURS_SIGNALEES", "_ERREURS_JOURNALISEES", "_NON_CONCLUS", "_CLES_ABSENTES",
                    "_JOURNAUX_LIMITES"):
        monkeypatch.setattr(paiement, memoire, {}, raising=False)
    for memoire in ("_ENV_SIGNALES", "_SUCCES_SIGNALES"):
        monkeypatch.setattr(paiement, memoire, set(), raising=False)
    return envoyees


def _etablissement(s, statut="active", plan="pro", addons=None, fin=None):
    t = models.Tenant(name="Chez Awa", slug=f"chez-awa-{uuid.uuid4().hex[:6]}")
    s.add(t)
    s.flush()
    if statut is not None:
        s.add(models.Subscription(tenant_id=t.id, plan=plan, addons=list(addons or []),
                                  status=statut, current_period_end=fin))
    s.commit()
    return t


def _paiement(s, tenant, kind, plan="", addons=None, amount=None, status="pending"):
    if amount is None:
        amount = billing.price_for(plan, addons) if kind == "subscription" else 5000
    p = models.Payment(tenant_id=tenant.id, provider="lomi", kind=kind, plan=plan,
                       addons=list(addons or []), amount=amount, currency="XOF",
                       status=status, wapy_ref=uuid.uuid4().hex)
    s.add(p)
    s.commit()
    return p


def _envoyer(s, alertes):
    """Aucune alerte ne part avant le commit de l'appelant ; envoyer_alertes les expédie."""
    assert alertes == [], "alerte envoyée avant le commit"
    s.commit()
    assert paiement.envoyer_alertes(s) == len(alertes)
    assert paiement.envoyer_alertes(s) == 0  # file vidée
    return alertes


def _lecture(p, **k):
    lu = {"statut": "completed", "montant": p.amount, "devise": "XOF", "ref": p.wapy_ref,
          "tx_id": "tx_1", "session_id": "cs_1"}
    lu.update(k)
    return lu


# --- demarrer ---------------------------------------------------------------

def test_demarrer_cree_la_ligne_avant_l_appel(sf_fichier, monkeypatch):
    sf = sf_fichier
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    vu = {}

    def faux_checkout(amount, titre, ref, success_url, cancel_url, email=""):
        # Lecture par une AUTRE session : la ligne doit déjà être validée en base.
        autre = sf()
        lignes = autre.query(models.Payment).all()
        vu["lignes"] = [(p.wapy_ref, p.status, p.provider, p.kind, p.plan, p.addons, p.amount,
                         p.currency, p.tenant_id) for p in lignes]
        autre.close()
        vu["appel"] = (amount, titre, ref, success_url, cancel_url)
        return {"session_id": "cs_123", "url": "https://checkout.lomi/cs_123", "expires_at": ""}

    monkeypatch.setattr(paiement.lomi, "create_checkout", faux_checkout)
    res = paiement.demarrer(s, t, "subscription", "pro", ["voice"], 28900, "Abonnement Wapy Pro",
                            "https://wapy.pro")

    assert res == {"checkout_url": "https://checkout.lomi/cs_123", "amount": 28900}
    assert len(vu["lignes"]) == 1
    ref, statut, fournisseur, kind, plan, addons, montant, devise, tid = vu["lignes"][0]
    assert (statut, fournisseur, kind, plan, addons, montant, devise, tid) == (
        "pending", "lomi", "subscription", "pro", ["voice"], 28900, "XOF", t.id)
    assert len(ref) == 32 and int(ref, 16) >= 0  # uuid4 hex
    assert vu["appel"] == (28900, "Abonnement Wapy Pro", ref,
                           "https://wapy.pro/dashboard?paid=1", "https://wapy.pro/dashboard")

    # Après l'appel : session et lien enregistrés et validés, ligne toujours en attente.
    autre = sf()
    p = autre.query(models.Payment).one()
    assert p.provider_session_id == "cs_123"
    assert p.checkout_url == "https://checkout.lomi/cs_123"
    assert p.provider_tx_id is None  # rempli seulement après une relecture vérifiée
    assert p.status == "pending" and p.wapy_ref == ref


@pytest.mark.parametrize("erreur", [lomi.LomiError("lomi a répondu HTTP 503"), RuntimeError("boum")])
def test_demarrer_echec_lomi_marque_failed_et_remonte(sf_fichier, monkeypatch, erreur):
    sf = sf_fichier
    s = sf()
    t = _etablissement(s, statut="trial", plan="")

    def faux_checkout(*a, **k):
        raise erreur

    monkeypatch.setattr(paiement.lomi, "create_checkout", faux_checkout)
    with pytest.raises(lomi.LomiError):
        paiement.demarrer(s, t, "subscription", "pro", [], 24900, "Abonnement Wapy Pro", "https://wapy.pro")

    p = sf().query(models.Payment).one()
    assert p.status == "failed"
    assert not p.checkout_url and p.provider_session_id is None


# --- appliquer --------------------------------------------------------------

def test_abonnement_active_et_prolonge(sf):
    s = sf()
    # Essai en cours : l'abonnement démarre maintenant (l'essai restant n'est pas reporté).
    t = _etablissement(s, statut="trial", plan="", fin=MAINTENANT + timedelta(days=5))
    p = _paiement(s, t, "subscription", plan="pro", addons=["voice"])
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    sub = s.get(models.Subscription, t.id)
    assert (sub.status, sub.plan, sub.addons) == ("active", "pro", ["voice"])
    assert sub.current_period_end == MAINTENANT + PERIODE
    assert (t.plan, t.status) == ("pro", "active")
    assert t.wapy_model == billing.entitlements_for("pro", ["voice"])["model"]
    assert p.status == "completed"

    # Abonnement actif avec une échéance future : on prolonge à partir de l'échéance.
    t2 = _etablissement(s, statut="active", plan="essentiel", fin=MAINTENANT + timedelta(days=10))
    p2 = _paiement(s, t2, "subscription", plan="essentiel")
    assert paiement.appliquer(s, p2, MAINTENANT) == "completed"
    assert s.get(models.Subscription, t2.id).current_period_end == MAINTENANT + timedelta(days=10) + PERIODE

    # Abonnement échu (ou sans ligne d'abonnement) : on repart de maintenant.
    t3 = _etablissement(s, statut="expired", plan="pro", fin=MAINTENANT - timedelta(days=3))
    t3.status = "suspended"
    t4 = _etablissement(s, statut=None)
    for tenant in (t3, t4):
        pp = _paiement(s, tenant, "subscription", plan="business")
        assert paiement.appliquer(s, pp, MAINTENANT) == "completed"
        sub = s.get(models.Subscription, tenant.id)
        assert (sub.status, sub.plan, sub.current_period_end) == ("active", "business", MAINTENANT + PERIODE)
        assert tenant.status == "active"


def test_abonnement_plan_inconnu_est_anomalie(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="platine", amount=24900)
    assert paiement.appliquer(s, p, MAINTENANT) == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert p.status == "anomalie" and len(_envoyer(s, alertes)) == 1


def test_montee_en_gamme_applique_le_plan(sf):
    s = sf()
    fin = MAINTENANT + timedelta(days=20)
    t = _etablissement(s, statut="active", plan="pro", addons=["modele_avance"], fin=fin)
    p = _paiement(s, t, "upgrade", plan="business")
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    sub = s.get(models.Subscription, t.id)
    # Plan changé ; période et options conservées.
    assert (sub.plan, sub.addons, sub.current_period_end, sub.status) == ("business", ["modele_avance"], fin, "active")
    assert t.plan == "business"
    assert t.wapy_model == billing.MODELE_AVANCE
    assert p.status == "completed"


@pytest.mark.parametrize("statut, plan_actuel, cible", [
    ("active", "business", "pro"),       # plan actuel supérieur
    ("active", "business", "business"),  # déjà au même plan
    ("expired", "pro", "business"),      # plus d'abonnement actif
    ("active", "pro", "platine"),        # plan inconnu
])
def test_montee_en_gamme_obsolete_est_anomalie_et_n_applique_rien(sf, alertes, statut, plan_actuel, cible):
    s = sf()
    fin = MAINTENANT + timedelta(days=20)
    t = _etablissement(s, statut=statut, plan=plan_actuel, fin=fin)
    t.plan = plan_actuel
    s.commit()
    p = _paiement(s, t, "upgrade", plan=cible, amount=25000)
    assert paiement.appliquer(s, p, MAINTENANT) == "anomalie"
    sub = s.get(models.Subscription, t.id)
    assert (sub.plan, sub.status, sub.current_period_end) == (plan_actuel, statut, fin)
    assert t.plan == plan_actuel
    assert p.status == "anomalie"
    assert len(_envoyer(s, alertes)) == 1
    assert "Chez Awa" in alertes[0] and "25000" in alertes[0] and "upgrade" in alertes[0]


@pytest.mark.parametrize("plan_actuel, options, option", [
    ("pro", [], "voice"),                                   # fonction déjà dans le plan
    ("essentiel", ["conversations_1000"], "conversations_1000"),  # option déjà prise
])
def test_option_deja_incluse_est_deja_inclus(sf, alertes, plan_actuel, options, option):
    s = sf()
    t = _etablissement(s, statut="active", plan=plan_actuel, addons=options, fin=MAINTENANT + timedelta(days=9))
    p = _paiement(s, t, "addon", addons=[option], amount=billing.ADDONS[option]["price"])
    assert paiement.appliquer(s, p, MAINTENANT) == "deja_inclus"
    assert s.get(models.Subscription, t.id).addons == options
    assert p.status == "deja_inclus"
    assert len(_envoyer(s, alertes)) == 1 and "Chez Awa" in alertes[0] and str(p.amount) in alertes[0]


@pytest.mark.parametrize("statut, options", [
    ("expired", ["booking"]),  # abonnement non actif
    ("trial", ["booking"]),    # essai : pas d'option à la carte
    ("active", ["inconnue"]),  # option inconnue
    ("active", []),            # aucune option
])
def test_option_sans_abonnement_actif_ou_invalide_est_anomalie(sf, alertes, statut, options):
    s = sf()
    t = _etablissement(s, statut=statut, plan="essentiel", fin=MAINTENANT + timedelta(days=9))
    p = _paiement(s, t, "addon", addons=options)
    assert paiement.appliquer(s, p, MAINTENANT) == "anomalie"
    assert s.get(models.Subscription, t.id).addons == []
    assert p.status == "anomalie" and len(_envoyer(s, alertes)) == 1


def test_option_ajoutee_et_modele_avance_change_le_modele(sf):
    s = sf()
    fin = MAINTENANT + timedelta(days=9)
    t = _etablissement(s, statut="active", plan="essentiel", addons=["booking"], fin=fin)
    p = _paiement(s, t, "addon", addons=["modele_avance"])
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    sub = s.get(models.Subscription, t.id)
    assert sub.addons == ["booking", "modele_avance"] and sub.current_period_end == fin
    assert t.wapy_model == billing.MODELE_AVANCE
    assert p.status == "completed"


def test_genre_inconnu_est_anomalie(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=MAINTENANT + timedelta(days=9))
    p = _paiement(s, t, "renew", plan="pro")
    assert paiement.appliquer(s, p, MAINTENANT) == "anomalie"
    assert p.status == "anomalie" and len(_envoyer(s, alertes)) == 1


def test_intention_explicite_prime_sur_la_ligne(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    # Ligne GeniusPay : l'intention n'est que dans les métadonnées du fournisseur.
    p = models.Payment(tenant_id=t.id, provider="geniuspay", reference="GP-1", amount=9900, status="pending")
    s.add(p)
    s.commit()
    intent = {"kind": "subscription", "plan": "essentiel", "addons": ["booking", "inconnue"]}
    assert paiement.appliquer(s, p, MAINTENANT, intent=intent) == "completed"
    sub = s.get(models.Subscription, t.id)
    assert (sub.plan, sub.addons, sub.status) == ("essentiel", ["booking"], "active")


def test_ligne_transitoire_n_est_jamais_ecrite(sf):
    """Webhook GeniusPay pour une référence jamais enregistrée : l'activation a
    lieu, mais la ligne transitoire ne doit pas entrer en base."""
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    cible = models.Payment(tenant_id=t.id, provider="geniuspay", reference="GP-X")
    intent = {"kind": "subscription", "plan": "pro", "addons": []}
    assert paiement.appliquer(s, cible, MAINTENANT, intent=intent) == "completed"
    s.commit()
    assert s.query(models.Payment).count() == 0
    assert s.get(models.Subscription, t.id).status == "active"


# --- traiter_lecture --------------------------------------------------------

@pytest.mark.parametrize("champ, valeur", [
    ("montant", 100),
    ("montant", 28898),  # 1 XOF d'écart est toléré (arrondi des frais lomi) : 2 ne l'est pas
    ("montant", -28900),
])
def test_lecture_montant_different_est_anomalie(sf, alertes, champ, valeur):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro", addons=["voice"])
    assert p.amount == 28900
    assert paiement.traiter_lecture(s, p, _lecture(p, **{champ: valeur}), MAINTENANT) == "anomalie"
    assert p.status == "anomalie" and p.provider_tx_id is None
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(_envoyer(s, alertes)) == 1 and "Chez Awa" in alertes[0] and "28900" in alertes[0]


@pytest.mark.parametrize("devise", ["EUR", "xof"])
def test_lecture_devise_differente_est_anomalie(sf, alertes, devise):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, devise=devise), MAINTENANT) == "anomalie"
    assert p.status == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(_envoyer(s, alertes)) == 1


@pytest.mark.parametrize("ref", ["autre", "x" * 32])
def test_lecture_reference_differente_est_anomalie(sf, alertes, ref):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, ref=ref), MAINTENANT) == "anomalie"
    assert p.status == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(_envoyer(s, alertes)) == 1


@pytest.mark.parametrize("champ, valeur", [
    ("ref", ""), ("ref", None),
    ("montant", 0), ("montant", None), ("montant", "28900"), ("montant", True),
    ("devise", ""), ("devise", None),
])
def test_lecture_incomplete_est_indeterminee_et_alerte_une_fois(sf, alertes, champ, valeur):
    """Un paiement payé et vérifiable ne devient jamais `anomalie` (issue définitive)
    parce que la relecture omet un champ : la ligne reste en attente, sera relue,
    et l'opérateur est prévenu une seule fois."""
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    for _ in range(3):
        assert paiement.traiter_lecture(s, p, _lecture(p, **{champ: valeur}), MAINTENANT) == "indetermine"
        assert p.status == "pending" and p.provider_tx_id is None
        assert s.get(models.Subscription, t.id).status == "trial"
    textes = _envoyer(s, alertes)
    assert len(textes) == 1 and "Chez Awa" in textes[0] and "None" not in textes[0]
    # Plus tard, une relecture complète et conforme active normalement.
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    assert s.get(models.Subscription, t.id).status == "active"


def test_alerte_d_une_lecture_incomplete_survit_au_rollback(sf, alertes):
    # Le webhook annule sa transaction (rien à valider) puis envoie : l'alerte
    # décrit un fait observé chez lomi, elle ne dépend pas du sort de la transaction.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, ref=""), MAINTENANT) == "indetermine"
    s.rollback()
    assert alertes == []
    assert paiement.envoyer_alertes(s) == 1 and len(alertes) == 1
    # Une alerte d'anomalie, elle, disparaît avec la transaction annulée.
    q = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, q, _lecture(q, montant=1), MAINTENANT) == "anomalie"
    s.rollback()
    assert paiement.envoyer_alertes(s) == 0 and len(alertes) == 1


def test_lecture_ligne_sans_reference_ni_montant_n_active_jamais(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro", amount=0)
    p.wapy_ref = None
    s.commit()
    lu = {"statut": "completed", "montant": 0, "devise": "XOF", "ref": None, "tx_id": "tx_1"}
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"


@pytest.mark.parametrize("statut", ["held", "pending", "inconnu", "autre_chose", None])
def test_lecture_held_n_active_pas(sf, alertes, statut):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, statut=statut), MAINTENANT) == "attente"
    assert p.status == "pending" and p.provider_tx_id is None
    assert s.get(models.Subscription, t.id).status == "trial"
    assert _envoyer(s, alertes) == []


@pytest.mark.parametrize("statut, alerte", [("failed", False), ("expired", False), ("refunded", True)])
def test_lecture_echec_expire_rembourse_ferme_la_ligne(sf, alertes, statut, alerte):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, statut=statut), MAINTENANT) == statut
    assert p.status == statut
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(_envoyer(s, alertes)) == (1 if alerte else 0)


def test_lecture_completed_active_et_note_la_transaction(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, tx_id="tx_42"), MAINTENANT) == "completed"
    assert p.status == "completed" and p.provider_tx_id == "tx_42"
    assert s.get(models.Subscription, t.id).status == "active"


def test_transaction_signalee_notee_si_la_relecture_n_en_donne_pas(sf):
    """Relecture par session sans `transaction_id` : la transaction annoncée par le
    webhook signé est notée, seulement une fois les contrôles passés, sans jamais
    remplacer une transaction déjà connue."""
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, tx_id=""), MAINTENANT, tx_signale="tx_evt") == "completed"
    assert p.provider_tx_id == "tx_evt"

    # La relecture reste prioritaire quand elle donne une transaction.
    q = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, q, _lecture(q, tx_id="tx_lu"), MAINTENANT, tx_signale="tx_x") == "completed"
    assert q.provider_tx_id == "tx_lu"

    # Une transaction déjà notée n'est jamais remplacée par celle de l'événement.
    r = _paiement(s, t, "subscription", plan="pro")
    r.provider_tx_id = "tx_ancien"
    s.commit()
    assert paiement.traiter_lecture(s, r, _lecture(r, tx_id=""), MAINTENANT, tx_signale="tx_evt2") == "completed"
    assert r.provider_tx_id == "tx_ancien"


@pytest.mark.parametrize("lecture_k, issue", [
    ({"montant": 1}, "anomalie"), ({"ref": ""}, "indetermine"), ({"statut": "pending"}, "attente"),
])
def test_transaction_signalee_jamais_notee_si_les_controles_echouent(sf, lecture_k, issue):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    lu = _lecture(p, tx_id="", **lecture_k)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT, tx_signale="tx_evt") == issue
    assert p.provider_tx_id is None


def test_lecture_ne_commit_pas(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    s.rollback()  # l'appelant renonce : rien ne doit avoir été validé
    autre = sf()
    assert autre.get(models.Payment, p.id).status == "pending"
    assert autre.get(models.Subscription, t.id).status == "trial"


def test_deuxieme_traitement_n_active_pas_deux_fois(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    s.commit()
    fin = s.get(models.Subscription, t.id).current_period_end
    # Rejeu (webhook en double, rattrapage croisé) plus tard : période inchangée.
    plus_tard = MAINTENANT + timedelta(hours=1)
    assert paiement.traiter_lecture(s, p, _lecture(p), plus_tard) == "deja_traite"
    assert s.get(models.Subscription, t.id).current_period_end == fin

    # Option : jamais ajoutée deux fois.
    o = _paiement(s, t, "addon", addons=["data_connector"], amount=billing.ADDONS["data_connector"]["price"])
    assert paiement.traiter_lecture(s, o, _lecture(o, tx_id="tx_2"), MAINTENANT) == "completed"
    s.commit()
    assert paiement.traiter_lecture(s, o, _lecture(o, tx_id="tx_2"), MAINTENANT) == "deja_traite"
    assert s.get(models.Subscription, t.id).addons == ["data_connector"]

    # Une ligne déjà tranchée (anomalie, deja_inclus) n'est jamais rejugée.
    for issue in ("anomalie", "deja_inclus"):
        q = _paiement(s, t, "subscription", plan="business", status=issue)
        assert paiement.traiter_lecture(s, q, _lecture(q, tx_id=f"tx_{issue}"), MAINTENANT) == "deja_traite"
        assert q.status == issue and q.provider_tx_id is None
    assert s.get(models.Subscription, t.id).plan == "pro"


def test_statut_relu_sous_verrou(sf, monkeypatch):
    """Webhook et rattrapage croisés : le second relit la ligne APRÈS le verrou."""
    monkeypatch.setattr(paiement, "_postgresql", lambda s: True)  # chemin PostgreSQL
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert p.status == "pending"  # copie en mémoire, bientôt périmée
    # Un autre traitement active pendant ce temps et valide.
    autre = sf()
    q = autre.get(models.Payment, p.id)
    assert paiement.traiter_lecture(autre, q, _lecture(q), MAINTENANT) == "completed"
    autre.commit()
    fin = autre.get(models.Subscription, t.id).current_period_end
    autre.close()
    assert p.status == "pending"  # toujours périmée dans la première session
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT + timedelta(minutes=5)) == "deja_traite"
    assert s.get(models.Subscription, t.id).current_period_end == fin


def test_ligne_tenue_par_un_autre_traitement_ne_change_rien(sf, monkeypatch):
    monkeypatch.setattr(paiement, "_verrouiller", lambda s, p: None)  # SKIP LOCKED : rien
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "verrouille"
    assert p.status == "pending" and p.provider_tx_id is None
    assert s.get(models.Subscription, t.id).status == "trial"


# --- alerter ----------------------------------------------------------------

def test_alerte_qui_echoue_ne_remonte_pas(monkeypatch):
    def en_panne(*a, **k):
        raise RuntimeError("telegram en panne")

    monkeypatch.setattr(paiement.telegram, "envoyer", en_panne)
    assert paiement.alerter("Paiement à vérifier") is None


# --- relecture de revue : cas limites --------------------------------------

def test_appliquer_deux_fois_la_meme_ligne_n_applique_qu_une_fois(sf, alertes):
    s = sf()
    fin = MAINTENANT + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="essentiel", fin=fin)
    p = _paiement(s, t, "subscription", plan="essentiel")
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    assert s.get(models.Subscription, t.id).current_period_end == fin + PERIODE

    o = _paiement(s, t, "addon", addons=["booking"])
    assert paiement.appliquer(s, o, MAINTENANT) == "completed"
    assert paiement.appliquer(s, o, MAINTENANT) == "completed"
    assert s.get(models.Subscription, t.id).addons == ["booking"]

    a = _paiement(s, t, "upgrade", plan="essentiel")  # obsolète : même plan
    assert paiement.appliquer(s, a, MAINTENANT) == "anomalie"
    assert paiement.appliquer(s, a, MAINTENANT) == "anomalie"
    assert len(_envoyer(s, alertes)) == 1


def test_montee_en_gamme_depuis_un_plan_inconnu_est_appliquee(sf):
    # Ancien plan retiré de la grille : son prix vaut 0, la route a fait payer le
    # plan cible en entier ; la montée en gamme s'applique.
    s = sf()
    fin = MAINTENANT + timedelta(days=12)
    t = _etablissement(s, statut="active", plan="ancien_plan", fin=fin)
    p = _paiement(s, t, "upgrade", plan="pro", amount=billing.PLANS["pro"]["price"])
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    sub = s.get(models.Subscription, t.id)
    assert (sub.plan, sub.current_period_end) == ("pro", fin)


def test_abonnement_actif_dont_l_echeance_est_passee_repart_de_maintenant(sf):
    # Échéance dépassée mais la supervision n'a pas encore expiré la ligne.
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=MAINTENANT - timedelta(days=2))
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.appliquer(s, p, MAINTENANT) == "completed"
    assert s.get(models.Subscription, t.id).current_period_end == MAINTENANT + PERIODE


def test_renouvellement_lomi_prolonge_une_seule_fois(sf):
    s = sf()
    fin = MAINTENANT + timedelta(days=7)
    t = _etablissement(s, statut="active", plan="pro", fin=fin)
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    s.commit()
    assert s.get(models.Subscription, t.id).current_period_end == fin + PERIODE
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT + timedelta(minutes=3)) == "deja_traite"
    assert s.get(models.Subscription, t.id).current_period_end == fin + PERIODE


def test_sans_prolongation_l_echeance_repart_de_maintenant(sf):
    # Règle historique GeniusPay : maintenant + période, quelle que soit l'échéance.
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=MAINTENANT + timedelta(days=7))
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.appliquer(s, p, MAINTENANT, prolonger=False) == "completed"
    assert s.get(models.Subscription, t.id).current_period_end == MAINTENANT + PERIODE


def test_transaction_annulee_n_envoie_aucune_alerte(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, montant=1), MAINTENANT) == "anomalie"
    assert alertes == []  # en file, pas encore partie
    s.rollback()
    assert paiement.envoyer_alertes(s) == 0
    assert alertes == []
    # La session resservie ne traîne pas d'alerte fantôme.
    q = _paiement(s, t, "upgrade", plan="essentiel")
    assert paiement.appliquer(s, q, MAINTENANT) == "anomalie"
    assert len(_envoyer(s, alertes)) == 1


def test_envoyer_alertes_ne_leve_jamais(sf, monkeypatch):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "upgrade", plan="pro")
    assert paiement.appliquer(s, p, MAINTENANT) == "anomalie"
    s.commit()

    def en_panne(*a, **k):
        raise RuntimeError("telegram en panne")

    monkeypatch.setattr(paiement.telegram, "envoyer", en_panne)
    assert paiement.envoyer_alertes(s) == 1
    assert paiement.envoyer_alertes(s) == 0


def test_alerte_n_affiche_jamais_none(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="expired", plan="pro")
    # Ligne transitoire (webhook GeniusPay sans ligne) : montant jamais renseigné.
    cible = models.Payment(tenant_id=t.id, provider="geniuspay")
    assert paiement.appliquer(s, cible, MAINTENANT, intent={"kind": "upgrade", "plan": "business"}) == "anomalie"
    # Relecture sans montant ni devise.
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, montant=None, devise=None), MAINTENANT) == "indetermine"
    textes = _envoyer(s, alertes)
    assert len(textes) == 2
    assert "montant inconnu" in textes[0]
    for texte in textes:
        assert "None" not in texte


def test_demarrer_commit_de_nettoyage_en_echec_remonte_lomi_error(sf_fichier, monkeypatch):
    sf = sf_fichier
    s = sf()
    t = _etablissement(s, statut="trial", plan="")

    def commit_en_panne():
        raise RuntimeError("base indisponible")

    def faux_checkout(*a, **k):
        monkeypatch.setattr(s, "commit", commit_en_panne)  # la base tombe pendant l'appel
        raise lomi.LomiError("lomi injoignable (Timeout)")

    monkeypatch.setattr(paiement.lomi, "create_checkout", faux_checkout)
    with pytest.raises(lomi.LomiError):
        paiement.demarrer(s, t, "subscription", "pro", [], 24900, "Abonnement Wapy Pro", "https://wapy.pro")
    # La ligne validée avant l'appel reste en attente (le rattrapage la fermera).
    assert sf().query(models.Payment).one().status == "pending"


# --- webhook GeniusPay (secours) ---------------------------------------------

def _geniuspay(c, ref, meta):
    corps = json.dumps({"event": "payment.success", "data": {"reference": ref, "metadata": meta}})
    ts = str(int(time.time()))
    sig = hmac.new(b"whsec_op", f"{ts}.{corps}".encode(), hashlib.sha256).hexdigest()
    return c.post("/webhook/geniuspay", content=corps,
                  headers={"X-Webhook-Signature": sig, "X-Webhook-Timestamp": ts})


def test_geniuspay_rejeu_d_une_anomalie_n_applique_rien(sf, alertes, monkeypatch):
    monkeypatch.setenv("GENIUSPAY_WEBHOOK_SECRET", "whsec_op")
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    t = _etablissement(s, statut="expired", plan="pro", fin=MAINTENANT - timedelta(days=1))
    s.add(models.Payment(tenant_id=t.id, provider="geniuspay", reference="R-up", amount=25000, status="pending"))
    s.commit()
    meta = {"tenant_id": t.id, "plan": "business", "kind": "upgrade"}

    # Montée en gamme payée alors que l'abonnement était échu : anomalie, une alerte.
    assert _geniuspay(c, "R-up", meta).json() == {"status": "ok"}
    s.expire_all()
    assert s.query(models.Payment).filter_by(reference="R-up").one().status == "anomalie"
    assert len(alertes) == 1

    # L'abonnement est renouvelé entre-temps, puis GeniusPay relivre la notification.
    sub = s.get(models.Subscription, t.id)
    sub.status, sub.current_period_end = "active", datetime.utcnow() + timedelta(days=30)
    s.commit()
    assert _geniuspay(c, "R-up", meta).json() == {"status": "already-processed"}
    s.expire_all()
    assert s.get(models.Subscription, t.id).plan == "pro"
    assert len(alertes) == 1


def test_geniuspay_trois_livraisons_sans_ligne_n_allongent_pas_la_periode(sf, monkeypatch):
    monkeypatch.setenv("GENIUSPAY_WEBHOOK_SECRET", "whsec_op")
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=datetime.utcnow() + timedelta(days=10))
    meta = {"tenant_id": t.id, "plan": "pro", "addons": [], "kind": "subscription"}
    fins = []
    for _ in range(3):
        assert _geniuspay(c, "GP-INCONNUE", meta).json() == {"status": "ok"}
        s.expire_all()
        fins.append(s.get(models.Subscription, t.id).current_period_end)
    # Règle historique : maintenant + 30 jours à chaque livraison, jamais +60 ni +90.
    attendu = datetime.utcnow() + PERIODE
    for fin in fins:
        assert abs((fin - attendu).total_seconds()) < 60
    assert s.query(models.Payment).count() == 0


# --- Rattachement de la transaction et montant brut (I2) ------------------------

def _avec_session(s, t, session="cs_ligne"):
    p = _paiement(s, t, "subscription", plan="pro")
    p.provider_session_id = session
    s.commit()
    return p


def test_transaction_rattachee_par_la_session_seule_active(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _avec_session(s, t)
    assert paiement.traiter_lecture(s, p, _lecture(p, ref="", session_id="cs_ligne"), MAINTENANT) == "completed"


@pytest.mark.parametrize("ref, session, issue", [
    ("", "", "indetermine"),                 # rien ne rattache la transaction à la ligne
    (None, None, "indetermine"),
    ("autre", "cs_ligne", "anomalie"),       # une valeur présente et différente suffit
    ("MEME", "cs_autre", "anomalie"),
    ("", "cs_autre", "anomalie"),
    ("MEME", "", "completed"),
])
def test_rattachement_de_la_transaction(sf, alertes, ref, session, issue):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _avec_session(s, t)
    lu = _lecture(p, ref=p.wapy_ref if ref == "MEME" else ref, session_id=session)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == issue
    assert (s.get(models.Subscription, t.id).status == "active") is (issue == "completed")


@pytest.mark.parametrize("montant, brut, issue", [
    ("LIGNE", 0, "completed"), (0, "LIGNE", "completed"),
    ("LIGNE", 99999, "anomalie"),  # 7e passe : brut présent, il seul compte (99999 > 1,5 x prix + 1000)
    (99999, "LIGNE", "completed"), (99999, 88888, "anomalie"), (0, 0, "indetermine"),
    (99999, 0, "anomalie"),
])
def test_montant_net_ou_brut(sf, alertes, montant, brut, issue):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    lu = _lecture(p, montant=p.amount if montant == "LIGNE" else montant,
                  montant_brut=p.amount if brut == "LIGNE" else brut)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == issue


# --- demarrer : réponse de lomi contrôlée (I1) -----------------------------------

@pytest.mark.parametrize("session_id, url", [
    ("../cs", "https://checkout.lomi/x"), ("cs 1", "https://checkout.lomi/x"), ("c" * 121, "https://checkout.lomi/x"),
    ("cs_1", "http://checkout.lomi/x"), ("cs_1", "javascript:alert(1)"), ("cs_1", " https://x"),
])
def test_demarrer_refuse_une_reponse_hors_format(sf_fichier, monkeypatch, session_id, url):
    sf = sf_fichier
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    monkeypatch.setattr(paiement.lomi, "create_checkout",
                        lambda *a, **k: {"session_id": session_id, "url": url, "expires_at": ""})
    with pytest.raises(lomi.LomiError):
        paiement.demarrer(s, t, "subscription", "pro", [], 24900, "Abonnement Wapy Pro", "https://wapy.pro")
    p = sf().query(models.Payment).one()
    assert p.status == "failed" and p.provider_session_id is None and not p.checkout_url


# --- demarrer : au plus 5 paiements en cours par établissement (M5) ---------------

def test_demarrer_refuse_un_sixieme_paiement_en_cours(sf_fichier, monkeypatch):
    from fastapi import HTTPException
    sf = sf_fichier
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    autre = _etablissement(s, statut="trial", plan="")
    maintenant = datetime.utcnow()
    for _ in range(5):
        s.add(models.Payment(tenant_id=t.id, provider="lomi", status="pending", amount=1,
                             created_at=maintenant - timedelta(hours=23)))
    # Ne comptent pas : plus de 24 h, closes, GeniusPay, autre établissement.
    s.add(models.Payment(tenant_id=t.id, provider="lomi", status="pending", amount=1,
                         created_at=maintenant - timedelta(hours=25)))
    s.add(models.Payment(tenant_id=t.id, provider="lomi", status="failed", amount=1, created_at=maintenant))
    s.add(models.Payment(tenant_id=t.id, provider="geniuspay", status="pending", amount=1, created_at=maintenant))
    s.add(models.Payment(tenant_id=autre.id, provider="lomi", status="pending", amount=1, created_at=maintenant))
    s.commit()
    appels = []
    monkeypatch.setattr(paiement.lomi, "create_checkout", lambda *a, **k: appels.append(1) or {
        "session_id": "cs_n", "url": "https://checkout.lomi/cs_n", "expires_at": ""})
    avant = sf().query(models.Payment).count()
    with pytest.raises(HTTPException) as e:
        paiement.demarrer(s, t, "subscription", "pro", [], 24900, "Abonnement Wapy Pro", "https://wapy.pro")
    assert e.value.status_code == 429 and e.value.detail == "Un paiement est déjà en cours"
    assert appels == [] and sf().query(models.Payment).count() == avant
    # L'autre établissement n'est pas concerné.
    assert paiement.demarrer(s, autre, "subscription", "pro", [], 24900, "Abonnement Wapy Pro",
                             "https://wapy.pro")["checkout_url"] == "https://checkout.lomi/cs_n"


# --- Formats confirmés sur le sandbox (27/10/2026) ----------------------------------

import lomi_reel as reel  # noqa: E402  (module voisin, non collecté)


def _ligne_reelle(s, t):
    """Le paiement n°12 du sandbox : Starter à 9 900 XOF, notre référence et notre session."""
    p = _paiement(s, t, "subscription", plan="essentiel")
    assert p.amount == reel.PRIX
    p.wapy_ref, p.provider_session_id, p.environnement = reel.REF, reel.SESSION_ID, "sandbox"
    s.commit()
    return p


def _lecture_reelle(**k):
    """Ce que `lomi.lire_paiement_verifie` rend pour la transaction réelle."""
    lu = {"statut": "completed", "montant": 9900, "montant_net": 9900.02, "montant_brut": 10359,
          "devise": "XOF", "ref": "", "session_id": reel.SESSION_ID, "tx_id": reel.TX_ID,
          "environnement": "test", "ref_session": reel.REF, "statut_session": "completed",
          "source": "transaction"}
    lu.update(k)
    return lu


def test_reel_lecture_de_la_vraie_transaction_active(sf, monkeypatch, alertes):
    # Bout en bout de la normalisation : la vraie réponse de lomi, lue par le vrai client.
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setenv("LOMI_ENV", "sandbox")

    class _R:
        status_code = 200

        def json(self):
            return reel.copie(reel.TRANSACTION)

    monkeypatch.setattr(lomi.requests, "get", lambda url, **k: _R())
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = lomi.lire_paiement_verifie(tx_id=reel.TX_ID)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "completed"
    assert p.provider_tx_id == reel.TX_ID
    sub = s.get(models.Subscription, t.id)
    assert (sub.status, sub.plan) == ("active", "essentiel")
    assert p.montant_paye == 10359  # facturation : prix + frais réellement payés
    assert _envoyer(s, alertes) == []


@pytest.mark.parametrize("net, brut, issue", [
    (9900.02, 10359, "completed"),   # valeurs réelles : net à 0,02 près, le client a payé les frais
    (9899, 10359, "completed"),      # 1 XOF d'écart : toléré
    (9901.0, 10359, "completed"),
    (0, 9900, "completed"),          # lomi sans frais : le brut est notre prix
    (9900, 9900, "completed"),
    (9000, 9100, "anomalie"),        # brut sous le prix
    (9898.9, 10359, "completed"),    # 7e passe : le brut (prix + frais payés) décide, le net non
    (9000, 0, "anomalie"),           # net seul, à plus d'1 XOF du prix
    (0, 10359, "completed"),         # 7e passe : brut seul, entre le prix et 1,5 x prix + 1000
    (0, 0, "indetermine"),           # absent
])
def test_reel_montant_net_a_un_xof_pres_ou_brut_egal(sf, alertes, net, brut, issue):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = _lecture_reelle(montant=int(net + 0.5) if net else 0, montant_net=net, montant_brut=brut)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == issue
    assert (s.get(models.Subscription, t.id).status == "active") is (issue == "completed")
    textes = _envoyer(s, alertes)
    if issue == "completed":
        assert textes == []
    else:
        assert len(textes) == 1 and "9900 XOF" in textes[0]
    if issue == "anomalie":
        assert "montant lu" in textes[0]


def test_reel_montant_net_seul_sans_montant_net_exact(sf, alertes):
    # Lecture sans `montant_net` (relecture d'avant le correctif) : `montant` en tient lieu.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = _lecture_reelle(montant=9899, montant_brut=0)
    del lu["montant_net"]
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "completed"


@pytest.mark.parametrize("champ, valeur", [("montant_net", True), ("montant_net", "9900"),
                                           ("montant_net", float("nan")), ("montant_brut", "10359")])
def test_reel_montant_illisible_jamais_conforme(sf, alertes, champ, valeur):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = _lecture_reelle(montant=0, montant_net=0, montant_brut=0)
    lu[champ] = valeur
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "indetermine"


def test_reel_liaison_par_la_session_de_la_transaction(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    # Autre session : la transaction n'est pas la nôtre.
    assert paiement.traiter_lecture(s, p, _lecture_reelle(session_id="cs_autre"), MAINTENANT) == "anomalie"
    q = _paiement(s, t, "subscription", plan="essentiel")
    q.provider_session_id = "cs_q"
    s.commit()
    # Ni référence ni session lues : rien ne rattache la transaction.
    assert paiement.traiter_lecture(s, q, _lecture_reelle(session_id="", ref_session=""), MAINTENANT) == "indetermine"
    assert s.get(models.Subscription, t.id).status == "trial"


def test_reel_reference_de_la_session_differente_est_anomalie(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(ref_session="autre_ref"), MAINTENANT) == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(_envoyer(s, alertes)) == 1 and "session" in alertes[0]


def _live(monkeypatch):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_live_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setenv("LOMI_ENV", "live")
    monkeypatch.setenv("LOMI_API_BASE", "https://api.lomi.example")


@pytest.mark.parametrize("courant, env_tx, issue", [
    ("sandbox", "test", "completed"), ("sandbox", "sandbox", "completed"), ("sandbox", "TEST", "completed"),
    ("sandbox", "", "completed"),                       # absent : seule la règle de la ligne vaut
    ("sandbox", "live", "anomalie"), ("sandbox", "production", "anomalie"),  # live en sandbox
    ("live", "test", "anomalie"), ("live", "sandbox", "anomalie"),           # test en live : jamais
    ("live", "live", "completed"), ("live", "production", "completed"),
    ("sandbox", "staging", "indetermine"), ("live", "staging", "indetermine"),  # inconnu
])
def test_reel_environnement_de_la_transaction(sf, alertes, monkeypatch, courant, env_tx, issue):
    if courant == "live":
        _live(monkeypatch)
    else:
        monkeypatch.setenv("LOMI_ENV", "sandbox")
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(environnement=env_tx), MAINTENANT) == issue
    assert (s.get(models.Subscription, t.id).status == "active") is (issue == "completed")
    textes = _envoyer(s, alertes)
    assert len(textes) == (0 if issue == "completed" else 1)
    if issue != "completed":
        assert "environnement" in textes[0]


def test_reel_plusieurs_transactions_completed_indetermine_et_alerte_une_fois(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = {"statut": "inconnu", "ambigu": True, "montant": 0, "montant_brut": 0, "devise": "", "ref": "",
          "tx_id": "", "session_id": "", "statut_session": "completed", "source": "transactions"}
    for _ in range(3):
        assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "indetermine"
        assert p.status == "pending" and p.provider_tx_id is None
    textes = _envoyer(s, alertes)
    assert len(textes) == 1 and "plusieurs transactions" in textes[0]
    assert s.get(models.Subscription, t.id).status == "trial"


# --- Revue, 2e passe : nouvel essai dans la même session, remboursement partiel -------

@pytest.mark.parametrize("statut_tx", ["failed", "expired"])
@pytest.mark.parametrize("statut_session, age_h, tronquee, issue", [
    ("pending", 1, False, "attente"),     # session encore ouverte : le client peut réessayer
    ("inconnu", 1, False, "attente"),
    ("completed", 1, False, "attente"),   # session payée : un échec lu ne ferme jamais
    ("failed", 1, False, "FERMEE"),       # session terminée (échouée, annulée)
    ("expired", 1, False, "FERMEE"),      # session expirée
    ("pending", 25, False, "FERMEE"),     # plus de 24 h sans transaction completed
    ("expired", 1, True, "attente"),      # recherche tronquée : jamais fermée sur cette base
    ("pending", 25, True, "attente"),
])
def test_r2_echec_lu_par_la_liste_ne_ferme_que_si_la_session_est_finie(
        sf, alertes, statut_tx, statut_session, age_h, tronquee, issue):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    p.created_at = MAINTENANT - timedelta(hours=age_h)
    s.commit()
    lu = _lecture_reelle(statut=statut_tx, statut_session=statut_session, par_liste=True, tronquee=tronquee)
    attendu = statut_tx if issue == "FERMEE" else issue
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == attendu
    assert p.status == ("pending" if issue == "attente" else statut_tx)
    assert s.get(models.Subscription, t.id).status == "trial"


@pytest.mark.parametrize("statut_tx", ["failed", "expired"])
def test_r2_echec_lu_par_identifiant_ferme_comme_avant(sf, alertes, statut_tx):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = _lecture_reelle(statut=statut_tx, statut_session="", par_liste=False)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == statut_tx


def test_r2_nouvel_essai_dans_la_meme_session_active_ensuite(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    echec = _lecture_reelle(statut="failed", tx_id="tx_essai_1", statut_session="pending", par_liste=True)
    assert paiement.traiter_lecture(s, p, echec, MAINTENANT) == "attente"
    s.commit()
    assert paiement.traiter_lecture(s, p, _lecture_reelle(par_liste=True), MAINTENANT) == "completed"
    assert (p.status, p.provider_tx_id) == ("completed", reel.TX_ID)
    assert s.get(models.Subscription, t.id).status == "active"


@pytest.mark.parametrize("rembourse", [458.98, 9900, 1])
def test_r2_transaction_remboursee_en_partie_n_active_jamais(sf, alertes, rembourse):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    lu = _lecture_reelle(montant_rembourse=rembourse)
    for _ in range(2):
        assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "indetermine"
        assert (p.status, p.provider_tx_id) == ("pending", None)
    assert s.get(models.Subscription, t.id).status == "trial"
    textes = _envoyer(s, alertes)
    assert len(textes) == 1 and "remboursée en partie" in textes[0] and "décision manuelle" in textes[0]


def test_r2_alerte_de_remboursement_meme_apres_une_autre_relecture_incomplete(sf, alertes):
    # L'alerte de remboursement est explicite : une alerte « incomplète » antérieure ne la masque pas.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(devise=""), MAINTENANT) == "indetermine"
    assert paiement.traiter_lecture(s, p, _lecture_reelle(montant_rembourse=100), MAINTENANT) == "indetermine"
    textes = _envoyer(s, alertes)
    assert len(textes) == 2 and "remboursée en partie" in textes[1]


@pytest.mark.parametrize("rembourse", [None, "100", True, float("nan")])
def test_r2_remboursement_illisible_n_active_jamais(sf, alertes, rembourse):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(montant_rembourse=rembourse), MAINTENANT) == "indetermine"
    assert s.get(models.Subscription, t.id).status == "trial"


@pytest.mark.parametrize("rembourse", [0, 0.0])
def test_r2_sans_remboursement_active(sf, alertes, rembourse):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(montant_rembourse=rembourse), MAINTENANT) == "completed"


# --- Revue, 3e passe -------------------------------------------------------------------

@pytest.mark.parametrize("statut_tx", ["failed", "expired", "refunded"])
@pytest.mark.parametrize("age_h", [2, 25, 24 * 60])
def test_r3_session_payee_chez_lomi_jamais_fermee(sf, alertes, statut_tx, age_h):
    # Premier essai échoué, second réussi mais invisible : la session `completed` prime,
    # à tout âge et quel que soit l'état de la transaction trouvée.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    p.created_at = MAINTENANT - timedelta(hours=age_h)
    s.commit()
    lu = _lecture_reelle(statut=statut_tx, statut_session="completed", par_liste=True)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "attente"
    assert p.status == "pending"
    assert s.get(models.Subscription, t.id).status == "trial"


def test_r3_entree_completed_sans_identifiant_empeche_la_fermeture(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    p.created_at = MAINTENANT - timedelta(hours=30)
    s.commit()
    lu = _lecture_reelle(statut="failed", statut_session="expired", par_liste=True, completed_sans_id=True)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "attente"
    assert p.status == "pending"


def test_r3_remboursement_illisible_a_sa_propre_alerte(sf, alertes):
    # Une alerte « incomplète » antérieure (clé générique) ne masque pas celle du remboursement illisible.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(devise=""), MAINTENANT) == "indetermine"
    for _ in range(2):
        assert paiement.traiter_lecture(s, p, _lecture_reelle(montant_rembourse=None), MAINTENANT) == "indetermine"
    textes = _envoyer(s, alertes)
    assert len(textes) == 2 and "remboursé illisible" in textes[1] and "décision manuelle" in textes[1]


@pytest.mark.parametrize("cas", ["deux_options", "deux_renouvellements"])
def test_r3_appliquer_relit_l_etablissement_et_l_abonnement(sf_fichier, cas):
    """Deux paiements DIFFÉRENTS du même établissement : la session A tient des copies
    périmées de l'abonnement quand B valide son activation ; A doit relire (sous le
    verrou de l'établissement) avant d'appliquer, sinon un droit payé est perdu."""
    sf = sf_fichier
    s = sf()
    fin = datetime.utcnow() + timedelta(days=10)
    t = _etablissement(s, statut="active", plan="essentiel", fin=fin)
    if cas == "deux_options":
        a = _paiement(s, t, "addon", addons=["voice"], amount=billing.ADDONS["voice"]["price"])
        b = _paiement(s, t, "addon", addons=["vision"], amount=billing.ADDONS["vision"]["price"])
    else:
        a = _paiement(s, t, "subscription", plan="essentiel")
        b = _paiement(s, t, "subscription", plan="essentiel")
    sa = sf()
    pa = sa.get(models.Payment, a.id)
    sa.get(models.Tenant, t.id)
    sa.get(models.Subscription, t.id)  # copies chargées AVANT l'activation de B
    sb = sf()
    assert paiement.appliquer(sb, sb.get(models.Payment, b.id)) == "completed"
    sb.commit()
    sb.close()
    assert paiement.appliquer(sa, pa) == "completed"
    sa.commit()
    sa.close()
    v = sf()
    sub = v.get(models.Subscription, t.id)
    if cas == "deux_options":
        assert sorted(sub.addons) == ["vision", "voice"]
    else:
        assert sub.current_period_end == fin + 2 * PERIODE


def test_r3_appliquer_verrouille_l_etablissement(sf, monkeypatch):
    # Le verrou de l'établissement est toujours demandé (FOR UPDATE, sans SKIP LOCKED :
    # il attend), après celui de la ligne de paiement.
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    verrous = []
    vrai_execute = s.execute

    def execute(stmt, *a, **k):
        verrou = getattr(stmt, "_for_update_arg", None)
        if verrou is not None:
            verrous.append((stmt.column_descriptions[0]["entity"].__name__, bool(verrou.skip_locked),
                            bool(verrou.key_share)))
        return vrai_execute(stmt, *a, **k)

    monkeypatch.setattr(s, "execute", execute)
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    # 4e passe : établissement en FOR NO KEY UPDATE (key_share), ligne de paiement inchangée.
    assert verrous == [("Payment", True, False), ("Tenant", False, True)]


# --- Revue, 4e passe -------------------------------------------------------------------

def test_r4_verrou_de_l_etablissement_en_for_no_key_update_sur_postgresql(sf, monkeypatch):
    from sqlalchemy.dialects import postgresql
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    sql = []
    vrai_execute = s.execute

    def execute(stmt, *a, **k):
        if getattr(stmt, "_for_update_arg", None) is not None:
            sql.append(str(stmt.compile(dialect=postgresql.dialect())))
        return vrai_execute(stmt, *a, **k)

    monkeypatch.setattr(s, "execute", execute)
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "completed"
    assert sql[0].endswith("FOR UPDATE SKIP LOCKED") and sql[1].endswith("FOR NO KEY UPDATE")


def test_r4_etablissement_introuvable_sous_le_verrou_est_anomalie(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = models.Payment(tenant_id=t.id + 999, provider="lomi", kind="subscription", plan="pro", addons=[],
                       amount=billing.price_for("pro", []), currency="XOF", status="pending",
                       wapy_ref=uuid.uuid4().hex)
    s.add(p)
    s.commit()
    assert paiement.traiter_lecture(s, p, _lecture(p), MAINTENANT) == "anomalie"
    assert p.status == "anomalie"
    textes = _envoyer(s, alertes)
    assert len(textes) == 1 and "établissement introuvable" in textes[0]


def test_r4_geniuspay_deux_livraisons_qui_se_chevauchent_une_seule_application(sf_fichier, alertes, monkeypatch):
    """La seconde livraison passe le contrôle « déjà traité » AVANT que la première
    ne valide ; elle relit ensuite la ligne sous verrou et répond already-processed,
    au lieu de rejuger la montée en gamme (anomalie + fausse alerte « rembourser »)."""
    from sqlalchemy import event as sa_event
    from sqlalchemy.orm import Session
    sf = sf_fichier
    monkeypatch.setenv("GENIUSPAY_WEBHOOK_SECRET", "whsec_op")
    c = TestClient(create_app(session_factory=sf))
    s = sf()
    t = _etablissement(s, statut="active", plan="pro", fin=datetime.utcnow() + timedelta(days=20))
    s.add(models.Payment(tenant_id=t.id, provider="geniuspay", reference="R-up", amount=25000, status="pending"))
    s.commit()
    meta = {"tenant_id": t.id, "plan": "business", "kind": "upgrade"}
    codes = []
    etat = {"interne": False}

    def chevauchement(orm_execute_state):
        # Premier chargement de l'établissement par la livraison externe (après son
        # contrôle « déjà traité ») : la livraison interne passe entièrement.
        if (etat["interne"] or not orm_execute_state.is_select
                or orm_execute_state.bind_mapper is None
                or orm_execute_state.bind_mapper.class_ is not models.Tenant):
            return
        etat["interne"] = True
        codes.append(_geniuspay(c, "R-up", meta).json())

    sa_event.listen(Session, "do_orm_execute", chevauchement)
    try:
        externe = _geniuspay(c, "R-up", meta).json()
    finally:
        sa_event.remove(Session, "do_orm_execute", chevauchement)
    assert codes == [{"status": "ok"}]
    assert externe == {"status": "already-processed"}
    v = sf()
    assert v.query(models.Payment).filter_by(reference="R-up").one().status == "completed"
    assert v.get(models.Subscription, t.id).plan == "business"
    assert alertes == []



# --- Revue, 7e passe : second paiement réel, une OPTION payée par CARTE ---------------------

def _lecture_carte(**k):
    lu = {"statut": "completed", "montant": 2933, "montant_net": 2932.74, "montant_brut": 3404,
          "montant_rembourse": 0, "devise": "XOF", "ref": reel.CARTE_REF, "session_id": "",
          "tx_id": reel.CARTE_TX_ID, "environnement": "test", "source": "transaction"}
    lu.update(k)
    return lu


def _option_carte(s, t):
    p = _paiement(s, t, "addon", addons=["suggestions"], amount=billing.ADDONS["suggestions"]["price"])
    assert p.amount == reel.CARTE_PRIX
    p.wapy_ref = reel.CARTE_REF
    s.commit()
    return p


def test_r7_vraie_transaction_carte_active_l_option_une_fois(sf, monkeypatch, alertes):
    monkeypatch.setenv("LOMI_SECRET_KEY", "lomi_sk_test_abc")
    monkeypatch.setenv("LOMI_WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setenv("LOMI_ENV", "sandbox")

    class _R:
        status_code = 200

        def json(self):
            return reel.copie(reel.CARTE)

    monkeypatch.setattr(lomi.requests, "get", lambda url, **k: _R())
    s = sf()
    t = _etablissement(s, statut="active", plan="essentiel", fin=MAINTENANT + timedelta(days=9))
    p = _option_carte(s, t)
    lu = lomi.lire_paiement_verifie(tx_id=reel.CARTE_TX_ID)
    assert (lu["ref"], lu["session_id"], lu["montant_brut"], lu["environnement"]) == (
        reel.CARTE_REF, "", 3404, "test")
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "completed"
    s.commit()
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == "deja_traite"
    assert s.get(models.Subscription, t.id).addons == ["suggestions"]
    assert p.provider_tx_id == reel.CARTE_TX_ID
    assert _envoyer(s, alertes) == []


@pytest.mark.parametrize("brut, net, prix, issue", [
    (3404, 2932.74, 3000, "completed"),     # carte réelle : net sous le prix (frais lomi)
    (10359, 9900.02, 9900, "completed"),    # MTN réel
    (3000, 2900, 3000, "completed"),        # brut égal au prix
    (5500, 5000, 3000, "completed"),        # borne haute : 1,5 x 3000 + 1000
    (2999, 2999, 3000, "anomalie"),         # payé moins que le prix
    (9000, 8500, 3000, "anomalie"),         # bien au-delà de 1,5 x prix + 1000 = 5500
    (5501, 5000, 3000, "anomalie"),
    (0, 2900, 3000, "anomalie"),            # net seul, à plus d'1 XOF
    (0, 3000.4, 3000, "completed"),         # net seul, à moins d'1 XOF
    (0, 0, 3000, "indetermine"),            # rien de lisible
])
def test_r7_regle_du_montant_sur_le_brut(sf, alertes, brut, net, prix, issue):
    s = sf()
    t = _etablissement(s, statut="active", plan="essentiel", fin=MAINTENANT + timedelta(days=9))
    p = _option_carte(s, t)
    p.amount = prix
    s.commit()
    lu = _lecture_carte(montant_brut=brut, montant_net=net, montant=int(net + 0.5) if net else 0)
    assert paiement.traiter_lecture(s, p, lu, MAINTENANT) == issue
    assert (s.get(models.Subscription, t.id).addons == ["suggestions"]) is (issue == "completed")
    textes = _envoyer(s, alertes)
    assert len(textes) == (0 if issue == "completed" else 1)
    if issue == "anomalie":
        assert "montant lu" in textes[0]


def test_r7_frais_superieurs_au_surcout_journalises_sans_alerte(sf, alertes, caplog):
    import logging
    s = sf()
    t = _etablissement(s, statut="active", plan="essentiel", fin=MAINTENANT + timedelta(days=9))
    p = _option_carte(s, t)
    lg = logging.getLogger("wapy.saas")
    lignes = []

    class _H(logging.Handler):
        def emit(self, record):
            lignes.append((record.levelname, record.getMessage()))

    h, niveau = _H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    try:
        assert paiement.traiter_lecture(s, p, _lecture_carte(), MAINTENANT) == "completed"
    finally:
        lg.removeHandler(h)
        lg.setLevel(niveau)
    frais = [m for niv, m in lignes if "frais lomi supérieurs au surcoût payé" in m]
    assert len(frais) == 1 and "2932.74" in frais[0] and "3000" in frais[0]
    assert [niv for niv, m in lignes if "frais lomi supérieurs" in m] == ["INFO"]
    assert _envoyer(s, alertes) == []


def test_r7_mtn_net_au_prix_pas_de_journal_de_frais(sf, alertes):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _ligne_reelle(s, t)
    assert paiement.traiter_lecture(s, p, _lecture_reelle(), MAINTENANT) == "completed"
