"""Paiements lomi sur un VRAI PostgreSQL : verrou de ligne, unicité, migrations.

Le reste de la suite tourne sur SQLite, où `FOR UPDATE SKIP LOCKED` est ignoré par
le compilateur : la branche « ligne tenue ailleurs » (`_verrouiller` rend None) n'y
est qu'émulée. Ici, de vraies sessions concurrentes (un fil, une session, une
connexion chacun, synchronisés par une barrière) se disputent la même ligne.

Ignoré sans `WAPY_TEST_PG_URL` (ex. postgresql://user:mdp@hote:5432/base). Chaque
test crée son propre schéma jetable (search_path limité à lui), le supprime à la
fin, et ne touche à rien d'autre dans la base. Mode d'emploi :
docs/lomi-facturation.md, « Tests de concurrence PostgreSQL ».
"""
import hashlib
import hmac
import json
import logging
import os
import random
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
import sqlalchemy as sa
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from saas import billing, db, lomi, models, paiement
from saas.app import create_app
from saas.db import Base, make_engine

import lomi_reel as reel  # noqa: E402  (module voisin, non collecté)

PG_URL = os.environ.get("WAPY_TEST_PG_URL", "").strip()
pytestmark = pytest.mark.skipif(not PG_URL, reason="WAPY_TEST_PG_URL absent : tests PostgreSQL ignorés")

WHSEC = "whsec_lomi_essai"
CLE = "lomi_sk_test_abc"
PRIX = billing.PLANS["essentiel"]["price"]  # 9 900 : le paiement réel du sandbox
PRIX_OPTION = billing.ADDONS["voice"]["price"]
PERIODE = timedelta(days=billing.PERIOD_DAYS)
VIDE = {"actives": 0, "fermes": 0, "gardes": 0, "erreurs": 0}
TOURS = int(os.environ.get("WAPY_TEST_PG_TOURS") or 20)  # répétitions des courses, lignes neuves à chaque tour
ATTENTE = 15  # secondes : barrière et fils ; au-delà, le test échoue au lieu de pendre


# --- Base jetable ------------------------------------------------------------------

def _admin():
    return sa.create_engine(PG_URL, isolation_level="AUTOCOMMIT", poolclass=NullPool, future=True)


class _Schema:
    """Schéma jetable. Son URL ne voit que lui (search_path) et porte son nom comme
    `application_name` : les connexions restantes sont retrouvées et coupées à la fin.
    `lock_timeout` : un verrou qui ne se libère pas fait échouer le test, jamais pendre."""

    def __init__(self):
        self.nom = f"wapy_pgtest_{uuid.uuid4().hex[:12]}"
        self.url = make_url(PG_URL).update_query_dict({
            "options": f"-csearch_path={self.nom} -clock_timeout=20s",
            "application_name": self.nom,
        }).render_as_string(hide_password=False)

    def creer(self):
        eng = _admin()
        try:
            with eng.connect() as c:
                c.execute(sa.text(f'CREATE SCHEMA "{self.nom}"'))
        finally:
            eng.dispose()

    def connexions(self, etat_like: str = "%") -> int:
        eng = _admin()
        try:
            with eng.connect() as c:
                return c.execute(sa.text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :a "
                    "AND pid <> pg_backend_pid() AND coalesce(state, '') LIKE :e"),
                    {"a": self.nom, "e": etat_like}).scalar()
        finally:
            eng.dispose()

    def supprimer(self):
        eng = _admin()
        try:
            with eng.connect() as c:
                c.execute(sa.text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                                  "WHERE application_name = :a AND pid <> pg_backend_pid()"), {"a": self.nom})
                c.execute(sa.text(f'DROP SCHEMA IF EXISTS "{self.nom}" CASCADE'))
        finally:
            eng.dispose()


def _usine(eng):
    # Réglages de production (saas.db.SessionLocal) : autoflush coupé.
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, future=True)


@pytest.fixture(scope="module")
def serveur():
    eng = _admin()
    try:
        with eng.connect() as c:
            version = c.execute(sa.text("SHOW server_version")).scalar()
            isolation = c.execute(sa.text("SHOW default_transaction_isolation")).scalar()
    finally:
        eng.dispose()
    print(f"\n[pg] serveur PostgreSQL {version}, isolation par défaut : {isolation}")
    return version


@pytest.fixture
def base(serveur):
    """Schéma neuf posé par `create_all` (comme les autres tests), moteur de production."""
    sch = _Schema()
    sch.creer()
    eng = make_engine(sch.url)
    try:
        assert eng.dialect.name == "postgresql"
        Base.metadata.create_all(eng)
        yield SimpleNamespace(schema=sch, eng=eng, sf=_usine(eng))  # URL (mot de passe) jamais affichée
    finally:
        eng.dispose()
        sch.supprimer()


# --- Environnement : comme les autres tests lomi ---------------------------------------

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
    monkeypatch.setattr(paiement, "_INDETERMINES", set(), raising=False)
    for memoire in ("_AVERTIS", "_GARDES_SIGNALES", "_DERNIERS_ESSAIS", "_ERREURS_CONSECUTIVES",
                    "_ERREURS_SIGNALEES", "_ERREURS_JOURNALISEES", "_NON_CONCLUS", "_CLES_ABSENTES",
                    "_JOURNAUX_LIMITES", "_SIGNALEMENTS_LIGNE"):
        monkeypatch.setattr(paiement, memoire, {}, raising=False)
    for memoire in ("_ENV_SIGNALES", "_SUCCES_SIGNALES"):
        monkeypatch.setattr(paiement, memoire, set(), raising=False)
    return envoyees


@pytest.fixture
def journal():
    """Messages de `wapy.saas` (tous fils confondus)."""
    lignes = []

    class _H(logging.Handler):
        def emit(self, record):
            lignes.append(f"{record.levelname} {record.getMessage()}")

    lg = logging.getLogger("wapy.saas")
    h, niveau = _H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.DEBUG)
    yield lignes
    lg.removeHandler(h)
    lg.setLevel(niveau)


class _FauxLomi:
    """Faux `lomi._get` : les réponses RÉELLES du sandbox (tests/saas/lomi_reel.py),
    adaptées à chaque ligne. Toute la vraie relecture (`lire_paiement_verifie`,
    normalisation, filtrage de la liste) tourne au-dessus.

    `barriere` : chaque lecture de transaction (la dernière lecture avant la décision,
    pour le webhook comme pour le rattrapage) y attend les autres traitements, puis
    repart après un délai aléatoire de 0 à `ecart` secondes : selon l'écart, les
    décisions se chevauchent (ligne tenue) ou se suivent de près (déjà traitée).

    `portes` : ordre imposé. La n-ième lecture de transaction prend la n-ième porte
    (un `threading.Event`, ou None pour passer) et l'attend ; `arrivees` compte les
    lectures arrivées à leur porte."""

    def __init__(self):
        self.tx = {}         # transaction -> (session, montant)
        self.sessions = {}   # session -> (wapy_ref, montant)
        self.barriere = None
        self.ecart = 0.005
        self.ruptures = 0
        self.portes = []
        self.arrivees = 0
        self._verrou = threading.Lock()

    def enregistrer(self, ligne, tx_id):
        self.tx[tx_id] = (ligne.session_id, ligne.amount)
        self.sessions[ligne.session_id] = (ligne.wapy_ref, ligne.amount)

    def transaction(self, tx_id):
        sess, montant = self.tx[tx_id]
        if montant == reel.PRIX:
            return reel.transaction(session=sess, transaction_id=tx_id)  # 9 900.02 net, 10 359 brut
        frais = round(montant * 0.0463, 2)
        net = montant + 0.02
        return reel.transaction(session=sess, transaction_id=tx_id, net_amount=net, fee_amount=frais,
                                gross_amount=round(net + frais), gross_amount_xof=round(net + frais))

    def _rendez_vous(self):
        with self._verrou:
            porte = self.portes.pop(0) if self.portes else None
            self.arrivees += 1
        if porte is not None and not porte.wait(timeout=ATTENTE):
            raise lomi.LomiError("porte jamais ouverte (test)")
        b = self.barriere
        if b is None:
            return
        try:
            b.wait(timeout=ATTENTE)
        except threading.BrokenBarrierError:
            with self._verrou:
                self.ruptures += 1
            raise lomi.LomiError("barrière rompue (test)")
        time.sleep(random.uniform(0, self.ecart))

    def attendre_arrivees(self, n):
        fin = time.monotonic() + ATTENTE
        while time.monotonic() < fin:
            with self._verrou:
                if self.arrivees >= n:
                    return
            time.sleep(0.005)
        raise AssertionError(f"{n} lecture(s) attendue(s), {self.arrivees} arrivée(s)")

    def __call__(self, chemin, params=None):
        if chemin.startswith("/checkout-sessions/"):
            sess = chemin.rsplit("/", 1)[1]
            ref, montant = self.sessions[sess]
            o = reel.copie(reel.SESSION)
            o.update(checkout_session_id=sess, amount=montant, amount_xof=montant, metadata={"wapy_ref": ref})
            return o
        if chemin == "/transactions":
            # 7e passe : la transaction trouvée dans la liste est relue par identifiant ;
            # c'est cette relecture, la dernière avant la décision, qui passe la barrière.
            return reel.liste([self.transaction(t) for t in list(self.tx)])
        self._rendez_vous()
        return self.transaction(chemin.rsplit("/", 1)[1])


@pytest.fixture
def faux_lomi(monkeypatch):
    faux = _FauxLomi()
    monkeypatch.setattr(lomi, "_get", faux)
    return faux


# --- Données -------------------------------------------------------------------------

def _abonne(sf, plan="essentiel", addons=None, jours=10):
    """Abonnement actif à échéance future : une seconde activation se verrait (+2 périodes)."""
    fin = datetime.utcnow().replace(microsecond=0) + timedelta(days=jours)
    s = sf()
    try:
        t = models.Tenant(name="Chez Awa", slug=f"chez-awa-{uuid.uuid4().hex[:10]}")
        s.add(t)
        s.flush()
        s.add(models.Subscription(tenant_id=t.id, plan=plan, addons=list(addons or []),
                                  status="active", current_period_end=fin))
        s.commit()
        return t.id, fin
    finally:
        s.close()


def _ligne(sf, tenant_id, kind="subscription", plan="essentiel", addons=None, amount=PRIX,
           age=timedelta(minutes=10)):
    """Ligne lomi ouverte comme par `demarrer` (session notée, transaction inconnue)."""
    s = sf()
    try:
        p = models.Payment(tenant_id=tenant_id, provider="lomi", kind=kind, plan=plan,
                           addons=list(addons or []), amount=amount, currency="XOF", status="pending",
                           description="Abonnement Wapy Starter", wapy_ref=uuid.uuid4().hex,
                           provider_session_id=str(uuid.uuid4()), environnement="sandbox",
                           created_at=datetime.utcnow() - age)
        s.add(p)
        s.commit()
        return SimpleNamespace(id=p.id, tenant_id=tenant_id, wapy_ref=p.wapy_ref,
                               session_id=p.provider_session_id, amount=amount)
    finally:
        s.close()


def _etat(sf, ligne):
    s = sf()
    try:
        p = s.get(models.Payment, ligne.id)
        sub = s.get(models.Subscription, ligne.tenant_id)
        return SimpleNamespace(statut=p.status, tx=p.provider_tx_id, sub_statut=sub.status, plan=sub.plan,
                               addons=list(sub.addons or []), fin=sub.current_period_end,
                               evenements=s.query(models.WebhookEvent).count())
    finally:
        s.close()


def _livrer(client, tx_id, event_id):
    """PAYMENT_SUCCEEDED signé, au format réel du sandbox : la transaction seule
    (ni notre référence ni la session), `lomi_environment` non fiable."""
    env = {"id": event_id, "event": "PAYMENT_SUCCEEDED", "timestamp": datetime.now(timezone.utc).isoformat(),
           "lomi_environment": "production", "data": {"transaction_id": tx_id}}
    corps = json.dumps(env, separators=(",", ":")).encode()
    return client.post("/webhook/lomi", content=corps, headers={
        "Content-Type": "application/json",
        "X-Lomi-Signature": hmac.new(WHSEC.encode(), corps, hashlib.sha256).hexdigest(),
        "X-Lomi-Timestamp": datetime.now(timezone.utc).isoformat()})


def _application(sf):
    app = create_app(session_factory=sf)
    # Pile de middlewares construite une fois, avant les requêtes concurrentes.
    r = TestClient(app).post("/webhook/lomi", content=b"{}", headers={
        "X-Lomi-Signature": "0" * 64, "X-Lomi-Timestamp": datetime.now(timezone.utc).isoformat()})
    assert r.status_code == 400
    return app


def _en_parallele(cibles):
    """Lance un fil par cible et attend la fin de tous ; rend les erreurs levées."""
    erreurs = []

    def enrobe(f):
        def courir():
            try:
                f()
            except BaseException as e:  # noqa: BLE001 (rapporté au test)
                erreurs.append(repr(e))
        return courir

    fils = [threading.Thread(target=enrobe(f), daemon=True) for f in cibles]
    for f in fils:
        f.start()
    for f in fils:
        f.join(timeout=4 * ATTENTE)
    assert not any(f.is_alive() for f in fils), "fil bloqué (verrou jamais libéré ?)"
    return erreurs


# --- 1. Deux traitements de la même ligne : une seule activation ----------------------

def _lecture_reelle(faux_lomi, ligne):
    """Relecture conforme, produite par la VRAIE `lire_paiement_verifie` sur les
    réponses réelles du sandbox (transaction lue par son identifiant)."""
    tx_id = str(uuid.uuid4())
    faux_lomi.enregistrer(ligne, tx_id)
    lu = lomi.lire_paiement_verifie(tx_id=tx_id)
    return tx_id, lu


def test_lecture_reelle_conforme_au_sandbox(base, faux_lomi):
    """La relecture utilisée par les courses ci-dessous a bien la forme réelle :
    net 9 900.02, brut 10 359, XOF, rattachée par la session, environnement « test »."""
    tid, _fin = _abonne(base.sf)
    ligne = _ligne(base.sf, tid)
    tx_id, lu = _lecture_reelle(faux_lomi, ligne)
    assert (lu["statut"], lu["devise"], lu["montant"], lu["montant_net"], lu["montant_brut"]) == (
        "completed", "XOF", 9900, 9900.02, 10359)
    assert (lu["session_id"], lu["ref"], lu["tx_id"], lu["environnement"]) == (ligne.session_id, "", tx_id, "test")
    assert lu["montant_rembourse"] == 0 and lu["source"] == "transaction"


@pytest.mark.parametrize("genre", ["abonnement", "option"])
def test_deux_traitements_concurrents_activent_une_seule_fois(base, faux_lomi, alertes, genre):
    """Deux fils, deux sessions, même ligne `pending`, même relecture conforme, départ
    simultané : un seul `completed` ; l'autre `verrouille` (SKIP LOCKED) ou
    `deja_traite` (ligne relue sous verrou après le commit du premier). La période
    n'est prolongée qu'une fois ; l'option n'est ajoutée qu'une fois."""
    perdants = Counter()
    for tour in range(TOURS):
        if genre == "abonnement":
            tid, fin = _abonne(base.sf)
            ligne = _ligne(base.sf, tid)
        else:
            tid, fin = _abonne(base.sf)  # Starter : la note vocale n'y est pas incluse
            ligne = _ligne(base.sf, tid, kind="addon", plan="", addons=["voice"], amount=PRIX_OPTION)
        tx_id, lu = _lecture_reelle(faux_lomi, ligne)
        barriere = threading.Barrier(2)
        ecart = 0.002 if tour % 2 == 0 else 0.03  # départs serrés, puis décalés
        issues = []

        def traiter():
            s = base.sf()
            try:
                p = s.get(models.Payment, ligne.id)  # copie `pending` en mémoire, bientôt périmée
                barriere.wait(timeout=ATTENTE)
                time.sleep(random.uniform(0, ecart))
                with s.no_autoflush:
                    issue = paiement.traiter_lecture(s, p, dict(lu))
                issues.append(issue)
                if issue == "completed":
                    time.sleep(random.uniform(0, 0.02))  # verrou tenu un instant avant le commit
                s.commit()
            finally:
                s.close()

        assert _en_parallele([traiter, traiter]) == []
        assert sorted(issues).count("completed") == 1, issues
        autre = next(i for i in issues if i != "completed")
        assert autre in ("verrouille", "deja_traite"), issues
        perdants[autre] += 1
        e = _etat(base.sf, ligne)
        assert (e.statut, e.tx, e.sub_statut) == ("completed", tx_id, "active")
        if genre == "abonnement":
            assert (e.plan, e.fin) == ("essentiel", fin + PERIODE)  # une seule période
        else:
            assert (e.addons, e.fin) == (["voice"], fin)  # une seule fois, période inchangée
        assert base.schema.connexions("idle in transaction%") == 0
    assert alertes == []
    print(f"\n[pg] {genre} : {TOURS} tours, 1 activation par tour ; le second traitement a rendu {dict(perdants)}")


# --- 2. Webhook et rattrapage en même temps sur la même ligne -------------------------

@pytest.mark.parametrize("livraisons", [1, 2], ids=["webhook_et_rattrapage", "deux_livraisons_et_rattrapage"])
def test_webhook_et_rattrapage_concurrents_une_activation_validee(
        base, faux_lomi, alertes, journal, monkeypatch, livraisons):
    """Le rattrapage (fil, comme asyncio.to_thread) et une ou deux livraisons du MÊME
    événement PAYMENT_SUCCEEDED (TestClient, partie synchrone dans le pool de fils,
    comme en production) traitent la même ligne au même instant.

    Une seule activation, et elle est VALIDÉE : la ligne est `completed`, la période
    prolongée une fois, aucune transaction laissée ouverte. Une livraison qui perd la
    course rend 500 (ligne tenue : lomi rejouera, rien n'est noté) ou 200 (déjà
    traité, ou événement noté en parallèle : conflit d'unicité sur `webhook_events`
    rattrapé sans rien annuler d'utile). Le rejeu de lomi rend 200 et ne change rien."""
    app = _application(base.sf)
    vraie = paiement.traiter_lecture
    issues, verrou = [], threading.Lock()

    def espion(s, payment, lecture, now=None, tx_signale="", exiger_pending=False):
        issue = vraie(s, payment, lecture, now, tx_signale=tx_signale, exiger_pending=exiger_pending)
        with verrou:
            issues.append(("rattrapage" if exiger_pending else "webhook", issue))
        return issue

    monkeypatch.setattr(paiement, "traiter_lecture", espion)
    activateurs, codes_vus, issues_vues = Counter(), Counter(), Counter()
    for tour in range(TOURS):
        issues.clear()
        journal.clear()
        tid, fin = _abonne(base.sf)
        ligne = _ligne(base.sf, tid)  # 10 min : candidate au rattrapage
        tx_id, evt = str(uuid.uuid4()), f"evt_{uuid.uuid4().hex}"
        faux_lomi.enregistrer(ligne, tx_id)
        faux_lomi.ecart = 0.002 if tour % 2 == 0 else 0.03  # départs serrés, puis décalés
        faux_lomi.barriere = threading.Barrier(1 + livraisons)
        codes, bilans = [], []

        def webhook():
            codes.append(_livrer(TestClient(app), tx_id, evt).status_code)

        def rattrapage():
            bilans.append(paiement.rattraper(base.sf, lecteur=lomi.lire_paiement_verifie))

        erreurs = _en_parallele([rattrapage] + [webhook] * livraisons)
        faux_lomi.barriere = None
        assert erreurs == [] and faux_lomi.ruptures == 0, erreurs
        # Une seule décision `completed`, et elle est en base.
        gagnants = [origine for origine, issue in issues if issue == "completed"]
        assert len(gagnants) == 1, issues
        activateurs[gagnants[0]] += 1
        issues_vues.update(f"{o}:{i}" for o, i in issues)
        e = _etat(base.sf, ligne)
        assert (e.statut, e.tx, e.sub_statut, e.fin) == ("completed", tx_id, "active", fin + PERIODE)
        assert bilans == [dict(VIDE, actives=1 if gagnants[0] == "rattrapage" else 0)]
        # Chaque 500 vient d'une ligne tenue par l'autre traitement, jamais d'un conflit.
        assert all(c in (200, 500) for c in codes), codes
        tenues = sum(1 for o, i in issues if o == "webhook" and i == "verrouille")
        assert codes.count(500) == tenues, (codes, issues)
        codes_vus.update(codes)
        assert not any("contrainte d'unicité" in m or "non traité" in m for m in journal), journal
        assert e.evenements == (1 if 200 in codes else 0)
        assert base.schema.connexions("idle in transaction%") == 0  # rien laissé non validé
        # lomi rejoue : 200, événement noté une fois, rien réappliqué ; plus rien en attente.
        assert _livrer(TestClient(app), tx_id, evt).status_code == 200
        assert paiement.rattraper(base.sf, lecteur=lomi.lire_paiement_verifie) == VIDE
        apres = _etat(base.sf, ligne)
        assert (apres.statut, apres.tx, apres.fin, apres.evenements) == ("completed", tx_id, fin + PERIODE, 1)
        # Événement noté par tour : on repart de zéro au suivant.
        s = base.sf()
        s.query(models.WebhookEvent).delete()
        s.commit()
        s.close()
        if livraisons == 2:
            paralleles = sum(1 for m in journal if "traité en parallèle" in m)
            issues_vues["conflit_webhook_events_rattrape"] += paralleles
    assert alertes == []
    print(f"\n[pg] {livraisons} livraison(s) + rattrapage : {TOURS} tours, activateur {dict(activateurs)}, "
          f"codes webhook {dict(codes_vus)}, issues {dict(issues_vues)}")


# --- Schéma ancien (production d'avant lomi) ----------------------------------------

def _creer_ancien_schema(eng, estampille=None):
    """La production d'avant lomi : les tables de l'ancien `create_all`, `payments`
    SANS les colonnes lomi (modèle d'avant bc98d49), pas de `webhook_events`.
    `estampille` : révision notée dans `alembic_version` (None : base d'avant Alembic).
    Trois lignes GeniusPay existantes."""
    autres = [t for t in Base.metadata.sorted_tables if t.name not in ("payments", "webhook_events")]
    Base.metadata.create_all(eng, tables=autres)
    md = sa.MetaData()
    sa.Table("tenants", md, sa.Column("id", sa.Integer, primary_key=True))
    ancienne = sa.Table(
        "payments", md,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tenant_id", sa.Integer, sa.ForeignKey("tenants.id"), nullable=False, index=True),
        sa.Column("chat_id", sa.String(120)),
        sa.Column("reference", sa.String(120), index=True),
        sa.Column("amount", sa.Integer),
        sa.Column("currency", sa.String(10)),
        sa.Column("status", sa.String(30)),
        sa.Column("description", sa.Text),
        sa.Column("checkout_url", sa.Text),
        sa.Column("created_at", sa.DateTime),
    )
    md.create_all(eng, tables=[ancienne])
    with eng.begin() as c:
        tid = c.execute(sa.text("INSERT INTO tenants (name, slug) VALUES ('Ancien', 'ancien') RETURNING id")).scalar()
        for i, statut in enumerate(("completed", "pending", "failed"), start=1):
            c.execute(sa.text(
                "INSERT INTO payments (tenant_id, chat_id, reference, amount, currency, status, description, "
                "checkout_url, created_at) VALUES (:t, '', :r, 24900, 'XOF', :st, 'Abonnement', '', :c)"),
                {"t": tid, "r": f"gp_ref_{i}", "st": statut, "c": datetime(2026, 9, i, 12, 0, 0)})
        if estampille:
            c.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL, "
                              "CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"))
            c.execute(sa.text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": estampille})
    return tid


@pytest.fixture(params=["create_all", "migre_depuis_ancien"])
def schema_paiements(request, serveur):
    """Les deux origines du schéma de production : base neuve, ou base ancienne migrée
    (unicité posée alors par les index `ux_payments_*` de 0006, pas par le modèle)."""
    sch = _Schema()
    sch.creer()
    eng = make_engine(sch.url)
    try:
        if request.param == "create_all":
            Base.metadata.create_all(eng)
        else:
            _creer_ancien_schema(eng)
            db.migrer(sch.url)
        yield SimpleNamespace(schema=sch, eng=eng, sf=_usine(eng), origine=request.param)
    finally:
        eng.dispose()
        sch.supprimer()


def _uniques(eng, table):
    """{colonne(s): nom} des contraintes et index uniques de `table`."""
    insp = sa.inspect(eng)
    res = {tuple(u["column_names"]): u["name"] for u in insp.get_unique_constraints(table)}
    res.update({tuple(i["column_names"]): i["name"] for i in insp.get_indexes(table) if i.get("unique")})
    return res


# --- 3. Contraintes d'unicité --------------------------------------------------------

def test_unicite_des_identifiants_de_paiement_et_des_evenements(schema_paiements):
    sf, eng = schema_paiements.sf, schema_paiements.eng
    uniques = _uniques(eng, "payments")
    for col in ("wapy_ref", "provider_session_id", "provider_tx_id"):
        assert (col,) in uniques, uniques
    tid, _fin = _abonne(sf)

    def inserer(**k):
        s = sf()
        try:
            s.add(models.Payment(tenant_id=tid, provider="lomi", kind="subscription", plan="essentiel",
                                 amount=PRIX, currency="XOF", status="pending", **k))
            s.commit()
        finally:
            s.close()

    # NULL multiples autorisés (lignes GeniusPay, ligne lomi avant la réponse de lomi).
    for _ in range(3):
        inserer()
    inserer(wapy_ref="ref_a", provider_session_id="cs_a", provider_tx_id="tx_a")
    doublons = {"wapy_ref": "ref_a", "provider_session_id": "cs_a", "provider_tx_id": "tx_a"}
    for col, valeur in doublons.items():
        k = {c: f"{c}_{col}" for c in doublons}  # les autres colonnes restent distinctes
        k[col] = valeur
        with pytest.raises(IntegrityError) as e:
            inserer(**k)
        assert e.value.orig.pgcode == "23505"  # unique_violation
        assert f"({col})=({valeur})" in str(e.value.orig)
    s = sf()
    try:
        assert s.query(models.Payment).filter(models.Payment.provider == "lomi").count() == 4
        s.add(models.WebhookEvent(id="evt_x", provider="lomi"))
        s.commit()
    finally:
        s.close()
    with pytest.raises(IntegrityError) as e:
        s = sf()
        try:
            s.add(models.WebhookEvent(id="evt_x", provider="lomi"))
            s.commit()
        finally:
            s.close()
    assert e.value.orig.pgcode == "23505"

    # Deux sessions notent le même événement en même temps (deux livraisons) : la
    # seconde ATTEND le commit de la première sur l'index unique, puis échoue.
    a = sf()
    a.add(models.WebhookEvent(id="evt_y", provider="lomi"))
    a.flush()  # insertion faite, non validée
    resultat, debut = [], time.monotonic()

    def seconde():
        b = sf()
        try:
            b.add(models.WebhookEvent(id="evt_y", provider="lomi"))
            b.commit()
            resultat.append(("validee", time.monotonic() - debut))
        except IntegrityError as exc:
            resultat.append((exc.orig.pgcode, time.monotonic() - debut))
        finally:
            b.close()

    fil = threading.Thread(target=seconde, daemon=True)
    fil.start()
    time.sleep(0.5)
    assert resultat == []  # bloquée tant que la première n'a pas conclu
    a.commit()
    a.close()
    fil.join(timeout=ATTENTE)
    assert len(resultat) == 1 and resultat[0][0] == "23505" and resultat[0][1] >= 0.5, resultat
    print(f"\n[pg] unicité ({schema_paiements.origine}) : {sorted(uniques.values())} ; "
          f"insertion concurrente de webhook_events bloquée {resultat[0][1]:.2f} s puis refusée (23505)")


# --- 4. SKIP LOCKED : une ligne tenue ne bloque personne et ne change pas -------------

def test_ligne_tenue_rend_verrouille_sans_attendre_puis_deja_traite(base, faux_lomi, alertes):
    tid, fin = _abonne(base.sf)
    ligne = _ligne(base.sf, tid)
    tx_id, lu = _lecture_reelle(faux_lomi, ligne)
    app = _application(base.sf)
    requetes = []
    sa.event.listen(base.eng, "before_cursor_execute",
                    lambda conn, cur, stmt, params, ctx, many: requetes.append(stmt))

    def b_essaie(attendu):
        b = base.sf()
        try:
            pb = b.get(models.Payment, ligne.id)
            t0 = time.monotonic()
            with b.no_autoflush:
                issue = paiement.traiter_lecture(b, pb, dict(lu))
            duree = time.monotonic() - t0
            assert issue == attendu
            assert duree < 1.0, f"traiter_lecture a attendu {duree:.2f} s"
            if attendu == "verrouille":
                assert (pb.status, pb.provider_tx_id) == ("pending", None) and not b.dirty
            b.commit()
            return duree
        finally:
            b.close()

    def en_base():
        # Lecture ordinaire (MVCC) : seul ce qui est validé est visible.
        e = _etat(base.sf, ligne)
        return e.statut, e.tx, e.fin, e.evenements

    # A ouvre une transaction et prend le verrou de ligne, sans valider.
    a = base.sf()
    pa = a.get(models.Payment, ligne.id)
    assert paiement._verrouiller(a, pa) is pa
    assert any("FOR UPDATE SKIP LOCKED" in r for r in requetes), requetes
    durees = [b_essaie("verrouille")]
    assert en_base() == ("pending", None, fin, 0)

    # A décide et écrit (UPDATE envoyé, non validé) : toujours tenue, rien de visible.
    with a.no_autoflush:
        assert paiement.traiter_lecture(a, pa, dict(lu)) == "completed"
    a.flush()
    durees.append(b_essaie("verrouille"))
    assert en_base() == ("pending", None, fin, 0)
    # Le rattrapage et le webhook passent eux aussi sans attendre et sans rien changer.
    t0 = time.monotonic()
    assert paiement.rattraper(base.sf, lecteur=lomi.lire_paiement_verifie) == VIDE
    r = _livrer(TestClient(app), tx_id, "evt_tenu")
    durees.append(time.monotonic() - t0)
    assert r.status_code == 500 and durees[-1] < 3.0
    assert en_base() == ("pending", None, fin, 0)  # événement non noté : lomi rejouera

    # A valide. Un nouvel essai qui tient une copie chargée AVANT ce commit (statut
    # `pending` en mémoire) relit la ligne sous verrou (populate_existing) : deja_traite.
    c = base.sf()
    pc = c.get(models.Payment, ligne.id)
    a.commit()
    a.close()
    assert pc.status == "pending"  # copie périmée
    t0 = time.monotonic()
    with c.no_autoflush:
        assert paiement.traiter_lecture(c, pc, dict(lu)) == "deja_traite"
    durees.append(time.monotonic() - t0)
    assert pc.status == "completed" and not c.dirty  # relue en base, rien de réappliqué
    c.commit()
    c.close()
    assert en_base() == ("completed", tx_id, fin + PERIODE, 0)
    assert _livrer(TestClient(app), tx_id, "evt_tenu").status_code == 200  # rejeu de lomi
    assert en_base() == ("completed", tx_id, fin + PERIODE, 1)
    assert alertes == []
    print(f"\n[pg] SKIP LOCKED : ligne tenue -> verrouille en {durees[0] * 1000:.1f} ms et "
          f"{durees[1] * 1000:.1f} ms ; rattrapage + webhook pendant le verrou {durees[2] * 1000:.0f} ms ; "
          f"après commit -> deja_traite en {durees[3] * 1000:.1f} ms")


# --- 5. Migrations Alembic sur PostgreSQL --------------------------------------------

def _tete():
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    return ScriptDirectory.from_config(Config(os.path.join(db.RACINE, "alembic.ini"))).get_current_head()


@pytest.mark.parametrize("depart", ["vide", "ancienne_sans_alembic", "ancienne_estampillee_0005"])
def test_migrations_jusqu_a_la_tete_sur_postgresql(serveur, faux_lomi, depart):
    """`db.migrer` (alembic upgrade head, comme au démarrage de l'API) sur une base
    vide, sur la production d'avant Alembic, et sur la production d'avant lomi
    (estampillée 0005) : révision 0007, colonnes et index lomi présents, lignes
    existantes marquées GeniusPay ; deux passages sans effet ; le modèle courant
    fonctionne ensuite de bout en bout (activation d'une ligne lomi)."""
    assert _tete() == "0007"
    sch = _Schema()
    sch.creer()
    eng = make_engine(sch.url)
    try:
        if depart != "vide":
            _creer_ancien_schema(eng, estampille="0005" if depart.endswith("0005") else None)
            colonnes = {c["name"] for c in sa.inspect(eng).get_columns("payments")}
            assert "wapy_ref" not in colonnes and "environnement" not in colonnes
            assert "webhook_events" not in sa.inspect(eng).get_table_names()
        db.migrer(sch.url)
        db.migrer(sch.url)  # sans effet
        eng.dispose()
        insp = sa.inspect(eng)
        assert insp.default_schema_name == sch.nom  # tout s'est passé dans le schéma jetable
        with eng.connect() as c:
            assert c.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all() == ["0007"]
        # Colonnes : exactement celles du modèle courant.
        assert {c["name"] for c in insp.get_columns("payments")} == set(models.Payment.__table__.columns.keys())
        assert {c["name"] for c in insp.get_columns("webhook_events")} == {"id", "provider", "created_at"}
        assert insp.get_pk_constraint("webhook_events")["constrained_columns"] == ["id"]
        uniques = _uniques(eng, "payments")
        for col in ("wapy_ref", "provider_session_id", "provider_tx_id"):
            assert (col,) in uniques, uniques
        provider = next(c for c in insp.get_columns("payments") if c["name"] == "provider")
        assert provider["nullable"] is False
        with eng.connect() as c:
            anciennes = c.execute(sa.text(
                "SELECT provider, updated_at = created_at, environnement, wapy_ref, provider_tx_id, "
                "provider_session_id, kind, plan, status, amount FROM payments ORDER BY id")).all()
        if depart == "vide":
            assert anciennes == []
        else:
            assert [tuple(r) for r in anciennes] == [
                ("geniuspay", True, None, None, None, None, "", "", st, 24900)
                for st in ("completed", "pending", "failed")]
        # Le modèle courant sur le schéma migré : une ligne lomi s'active normalement.
        sf = _usine(eng)
        tid, fin = _abonne(sf)
        ligne = _ligne(sf, tid)
        tx_id, lu = _lecture_reelle(faux_lomi, ligne)
        s = sf()
        try:
            with s.no_autoflush:
                assert paiement.traiter_lecture(s, s.get(models.Payment, ligne.id), lu) == "completed"
            s.commit()
        finally:
            s.close()
        e = _etat(sf, ligne)
        assert (e.statut, e.tx, e.fin) == ("completed", tx_id, fin + PERIODE)
        print(f"\n[pg] migration depuis « {depart} » : 0007 atteinte, index uniques {sorted(uniques.values())}")
    finally:
        eng.dispose()
        sch.supprimer()


# --- 6. Deux paiements DIFFÉRENTS du même établissement en même temps ----------------
# Le verrou de ligne protège chaque paiement ; celui de l'établissement (pris par
# `paiement.appliquer`, FOR UPDATE, après celui de la ligne) protège l'abonnement
# qu'ils modifient tous deux. Défaut trouvé le 27/10/2026 (PostgreSQL 16), corrigé
# en 3e passe : ce test était `xfail(strict=True)`.

@pytest.mark.parametrize("cas", ["deux_options", "deux_renouvellements"])
def test_deux_paiements_concurrents_du_meme_etablissement_aucun_droit_perdu(base, faux_lomi, alertes, cas):
    """Deux lignes distinctes (deux options, ou deux renouvellements payés) du même
    établissement, traitées en même temps (deux webhooks, ou webhook et rattrapage) :
    chacune décide d'après l'abonnement lu, puis valide. Attendu : les deux droits
    payés sont appliqués (deux options ; deux périodes)."""
    tid, fin = _abonne(base.sf)  # Starter actif : ni note vocale ni lecture de justificatifs
    if cas == "deux_options":
        lignes = [_ligne(base.sf, tid, kind="addon", plan="", addons=[o], amount=billing.ADDONS[o]["price"])
                  for o in ("voice", "vision")]
    else:
        lignes = [_ligne(base.sf, tid) for _ in range(2)]
    lectures = [_lecture_reelle(faux_lomi, ligne)[1] for ligne in lignes]
    depart = threading.Barrier(2)
    issues = []

    def traiter(i):
        def f():
            s = base.sf()
            try:
                p = s.get(models.Payment, lignes[i].id)
                depart.wait(timeout=ATTENTE)
                with s.no_autoflush:
                    issues.append(paiement.traiter_lecture(s, p, dict(lectures[i])))
                # Décision prise, commit 200 ms plus tard : sans verrou sur l'établissement,
                # l'autre décide pendant ce temps sur l'abonnement d'avant ; avec, il attend.
                time.sleep(0.2)
                s.commit()
            finally:
                s.close()
        return f

    assert _en_parallele([traiter(0), traiter(1)]) == []
    assert issues == ["completed", "completed"]
    assert [_etat(base.sf, ligne).statut for ligne in lignes] == ["completed", "completed"]
    e = _etat(base.sf, lignes[0])
    print(f"\n[pg] {cas} : deux paiements `completed`, abonnement final addons={e.addons} "
          f"fin={'+2 périodes' if e.fin == fin + 2 * PERIODE else '+1 période' if e.fin == fin + PERIODE else e.fin}")
    if cas == "deux_options":
        assert sorted(e.addons) == ["vision", "voice"], e.addons
    else:
        assert e.fin == fin + 2 * PERIODE, e.fin


# --- 2 bis. La livraison qui perd la course d'unicité de `webhook_events` -------------

@pytest.mark.parametrize("activateur", ["autre_livraison", "rattrapage"])
def test_livraison_perdant_la_course_d_unicite_ne_defait_aucune_activation(
        base, faux_lomi, alertes, journal, activateur):
    """Ordre imposé (portes) pour atteindre à coup sûr le conflit d'unicité sur
    `webhook_events`, que les courses libres n'atteignent pas toujours.

    Deux livraisons du même événement ont passé le contrôle « déjà vu » (aucun
    événement noté) et attendent leur relecture. Puis :
    - autre_livraison : la première est libérée, active, note l'événement et valide ;
      la seconde, libérée ensuite, relit la ligne `completed` (deja_traite), note à son
      tour l'événement : conflit d'unicité, rollback, 200 ;
    - rattrapage : le rattrapage active et valide pendant ce temps ; les deux
      livraisons, libérées ensemble, relisent `deja_traite` et notent l'événement en
      même temps : l'une attend l'autre sur l'index unique, puis conflit, 200.
    Dans les deux cas, le rollback de la perdante ne défait rien : une activation,
    validée, une période, un événement noté, aucune alerte."""
    app = _application(base.sf)
    tid, fin = _abonne(base.sf)
    ligne = _ligne(base.sf, tid)
    tx_id, evt = str(uuid.uuid4()), "evt_course_unicite"
    faux_lomi.enregistrer(ligne, tx_id)
    portes = [threading.Event(), threading.Event()]
    faux_lomi.portes = list(portes) + [None]  # la 3e lecture (rattrapage) passe
    faux_lomi.arrivees = 0
    codes, fils = [], []

    def livrer():
        codes.append(_livrer(TestClient(app), tx_id, evt).status_code)

    for i in range(2):
        fils.append(threading.Thread(target=livrer, daemon=True))
        fils[-1].start()
        faux_lomi.attendre_arrivees(i + 1)  # chaque livraison attend à sa porte, dans l'ordre
    assert _etat(base.sf, ligne).statut == "pending"
    if activateur == "autre_livraison":
        portes[0].set()
        fils[0].join(timeout=ATTENTE)
        assert codes == [200] and _etat(base.sf, ligne).statut == "completed"
        portes[1].set()
    else:
        assert paiement.rattraper(base.sf, lecteur=lomi.lire_paiement_verifie) == dict(VIDE, actives=1)
        portes[0].set()
        portes[1].set()
    for f in fils:
        f.join(timeout=ATTENTE)
    assert not any(f.is_alive() for f in fils)
    assert codes == [200, 200], codes
    assert sum(1 for m in journal if "traité en parallèle" in m) == 1, journal
    assert not any("contrainte d'unicité" in m for m in journal)
    e = _etat(base.sf, ligne)
    assert (e.statut, e.tx, e.sub_statut, e.fin, e.evenements) == ("completed", tx_id, "active", fin + PERIODE, 1)
    assert base.schema.connexions("idle in transaction%") == 0
    assert alertes == []
    print(f"\n[pg] conflit d'unicité webhook_events ({activateur}) : codes {codes}, 1 activation validée, "
          "1 événement, rollback de la perdante sans effet")


# --- 5. GeniusPay : même webhook livré deux fois en même temps -----------------------

@pytest.mark.parametrize("genre", ["upgrade", "addon"])
def test_geniuspay_meme_webhook_en_double_une_seule_application(base, alertes, monkeypatch, genre):
    """Deux fils livrent le MÊME `payment.success` GeniusPay (ligne `pending`) par
    l'application complète : l'un rend `ok` (completed), l'autre `already-processed`
    (ligne verrouillée puis relue). Aucun `anomalie`/`deja_inclus` n'écrase le
    `completed`, aucune fausse alerte, l'abonnement ne change qu'une fois."""
    monkeypatch.setenv("GENIUSPAY_WEBHOOK_SECRET", "whsec_op")
    vraie = paiement.appliquer
    app = create_app(session_factory=base.sf)
    TestClient(app).post("/webhook/geniuspay", content=b"{}", headers={"X-Webhook-Signature": "0"})  # pile de middlewares
    tenir = {"s": 0.0}

    def appliquer_lent(*a, **k):
        res = vraie(*a, **k)
        time.sleep(tenir["s"])  # verrous tenus avant le commit : l'autre livraison doit attendre
        return res

    monkeypatch.setattr(paiement, "appliquer", appliquer_lent)
    cumul = Counter()
    for tour in range(TOURS):
        tenir["s"] = 0.0 if tour % 2 == 0 else 0.1
        tid, fin = _abonne(base.sf)  # Starter actif, sans option
        ref = f"GP-{uuid.uuid4().hex[:12]}"
        if genre == "upgrade":
            montant = billing.PLANS["pro"]["price"] - PRIX
            meta = {"plan": "pro", "kind": "upgrade"}
        else:
            montant = PRIX_OPTION
            meta = {"addon": "voice", "kind": "addon"}
        s = base.sf()
        try:
            p = models.Payment(tenant_id=tid, provider="geniuspay", reference=ref, kind=genre, amount=montant,
                               plan=meta.get("plan", ""), addons=[meta["addon"]] if "addon" in meta else [],
                               status="pending", description="essai", currency="XOF")
            s.add(p)
            s.commit()
            pid = p.id
        finally:
            s.close()
        corps = json.dumps({"event": "payment.success",
                            "data": {"reference": ref, "metadata": {**meta, "tenant_id": tid}}})
        ts = str(int(time.time()))
        sig = hmac.new(b"whsec_op", f"{ts}.{corps}".encode(), hashlib.sha256).hexdigest()
        barriere = threading.Barrier(2)
        reponses = []

        def livrer():
            c = TestClient(app)
            barriere.wait(timeout=ATTENTE)
            r = c.post("/webhook/geniuspay", content=corps, headers={
                "X-Webhook-Signature": sig, "X-Webhook-Timestamp": ts, "X-Webhook-Event": "payment.success"})
            reponses.append((r.status_code, r.json().get("status")))

        assert _en_parallele([livrer, livrer]) == []
        assert sorted(reponses) == [(200, "already-processed"), (200, "ok")], reponses
        s = base.sf()
        try:
            p = s.get(models.Payment, pid)
            sub = s.get(models.Subscription, tid)
            assert p.status == "completed", p.status
            if genre == "upgrade":
                assert sub.plan == "pro" and list(sub.addons or []) == []
            else:
                assert sub.plan == "essentiel" and list(sub.addons or []) == ["voice"]
            assert sub.current_period_end == fin, (sub.current_period_end, fin)  # période inchangée
        finally:
            s.close()
        assert alertes == [], alertes
        cumul["tours"] += 1
    assert base.schema.connexions("idle in transaction%") == 0
    print(f"\n[pg] geniuspay {genre} : {cumul['tours']} tours, ok + already-processed à chaque tour, "
          "completed jamais écrasé, aucune alerte")
