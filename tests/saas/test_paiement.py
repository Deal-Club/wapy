"""Logique de paiement neutre : démarrer, appliquer, traiter une relecture."""
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy.orm import sessionmaker

from saas import billing, lomi, models, paiement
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
    assert p.status == "anomalie" and len(alertes) == 1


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
    assert len(alertes) == 1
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
    assert len(alertes) == 1 and "Chez Awa" in alertes[0] and str(p.amount) in alertes[0]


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
    assert p.status == "anomalie" and len(alertes) == 1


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
    assert p.status == "anomalie" and len(alertes) == 1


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
    ("montant", 28899),
    ("montant", "28900"),  # chaîne : pas un entier, refusé
    ("montant", True),
])
def test_lecture_montant_different_est_anomalie(sf, alertes, champ, valeur):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro", addons=["voice"])
    assert p.amount == 28900
    assert paiement.traiter_lecture(s, p, _lecture(p, **{champ: valeur}), MAINTENANT) == "anomalie"
    assert p.status == "anomalie" and p.provider_tx_id is None
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(alertes) == 1 and "Chez Awa" in alertes[0] and "28900" in alertes[0]


@pytest.mark.parametrize("devise", ["EUR", "xof", "", None])
def test_lecture_devise_differente_est_anomalie(sf, alertes, devise):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, devise=devise), MAINTENANT) == "anomalie"
    assert p.status == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(alertes) == 1


@pytest.mark.parametrize("ref", ["autre", "", None])
def test_lecture_reference_differente_est_anomalie(sf, alertes, ref):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, ref=ref), MAINTENANT) == "anomalie"
    assert p.status == "anomalie"
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(alertes) == 1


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
    assert alertes == []


@pytest.mark.parametrize("statut, alerte", [("failed", False), ("expired", False), ("refunded", True)])
def test_lecture_echec_expire_rembourse_ferme_la_ligne(sf, alertes, statut, alerte):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, statut=statut), MAINTENANT) == statut
    assert p.status == statut
    assert s.get(models.Subscription, t.id).status == "trial"
    assert len(alertes) == (1 if alerte else 0)


def test_lecture_completed_active_et_note_la_transaction(sf):
    s = sf()
    t = _etablissement(s, statut="trial", plan="")
    p = _paiement(s, t, "subscription", plan="pro")
    assert paiement.traiter_lecture(s, p, _lecture(p, tx_id="tx_42"), MAINTENANT) == "completed"
    assert p.status == "completed" and p.provider_tx_id == "tx_42"
    assert s.get(models.Subscription, t.id).status == "active"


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
