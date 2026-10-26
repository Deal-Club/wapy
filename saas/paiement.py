"""Logique de paiement des abonnements, indépendante du fournisseur.

- demarrer : enregistre la ligne `Payment` AVANT d'appeler lomi, puis y range la
  session de paiement. Une seule tentative (la création n'est pas idempotente).
- traiter_lecture : décide d'après une relecture faite chez lomi, jamais sur la
  seule foi d'une notification. Idempotente ; ligne verrouillée sur PostgreSQL.
- appliquer : applique l'intention (abonnement, montée en gamme, option) à
  l'abonnement et à l'établissement, selon la table des cas obsolètes de la spec.
- alerter : prévient l'opérateur sur Telegram, sans jamais lever.
- envoyer_alertes : expédie les alertes mises en file par les fonctions ci-dessus.
- rattraper : relit chez lomi les paiements restés en attente (webhook perdu),
  une ligne par transaction de base ; appelée par la boucle de supervision.

`appliquer` et `traiter_lecture` ne valident (commit) rien : l'appelant le fait,
pour que l'activation et l'enregistrement de l'événement de webhook tombent dans
la même transaction de base. Elles n'envoient rien non plus : leurs alertes
attendent dans la session, et l'appelant appelle `envoyer_alertes(s)` APRÈS son
commit — jamais d'appel réseau pendant que la ligne est verrouillée, jamais
d'alerte pour une transaction annulée (la file est vidée au rollback).

Exception : l'alerte d'une relecture incomplète (`indetermine`) décrit un fait
observé chez lomi, pas une écriture ; elle survit au rollback (l'appelant annule
alors sa transaction, puis appelle `envoyer_alertes(s)`).
"""
import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import event, select

from saas import billing, lomi, models, telegram

logger = logging.getLogger("wapy.saas")

# Issues définitives : une ligne qui les porte n'est plus jamais rejugée.
TRANCHES = ("completed", "anomalie", "deja_inclus")

_FILE = "alertes_paiement"  # [(texte, durable)] dans l'ordre d'émission
_ECOUTE = "alertes_paiement_ecoute"

# Paiements déjà signalés pour une relecture incomplète : une alerte par paiement
# et par processus, même si lomi rejoue et que le rattrapage relit chaque cycle.
_INDETERMINES: set = set()

# Lignes de plus de 24 h gardées en attente (relecture incomplète ou statut
# inconnu) : identifiant du paiement -> jour de la dernière alerte. Au plus une
# alerte par paiement et par jour, alors que le rattrapage les relit à chaque cycle.
_GARDES_SIGNALES: dict = {}


def alerter(texte: str) -> None:
    """Message à l'opérateur. Ne lève jamais ; un échec est journalisé."""
    try:
        if telegram.envoyer(texte):
            return
        logger.warning("Alerte facturation non transmise (Telegram indisponible) : %s", texte)
    except Exception as e:
        logger.error("Alerte facturation non transmise (erreur %s) : %s", type(e).__name__, texte)


def _vider_file(session, transaction) -> None:
    """Rollback : les alertes de la transaction annulée ne doivent jamais partir.
    Seules restent les alertes durables (faits observés chez lomi, pas des écritures)."""
    restantes = [a for a in session.info.pop(_FILE, None) or [] if a[1]]
    if restantes:
        session.info[_FILE] = restantes


def _mettre_en_file(s, texte: str, durable: bool = False) -> None:
    s.info.setdefault(_FILE, []).append((texte, durable))
    if not s.info.get(_ECOUTE):
        event.listen(s, "after_soft_rollback", _vider_file)
        s.info[_ECOUTE] = True


def alerter_apres_commit(s, texte: str) -> None:
    """Met une alerte en file : elle part à `envoyer_alertes(s)`, jamais si la
    transaction est annulée."""
    _mettre_en_file(s, texte)


def envoyer_alertes(s) -> int:
    """Envoie puis vide les alertes en file. À appeler après le commit. Ne lève jamais."""
    try:
        textes = [texte for texte, _durable in s.info.pop(_FILE, None) or []]
    except Exception as e:
        logger.error("File d'alertes facturation illisible (%s)", type(e).__name__)
        return 0
    for texte in textes:
        alerter(texte)
    return len(textes)


def _signaler(s, payment, kind: str, issue: str, raison: str, durable: bool = False) -> None:
    tenant = s.get(models.Tenant, payment.tenant_id)
    nom = telegram._echapper(tenant.name or "") if tenant else f"établissement n°{payment.tenant_id}"
    ref = payment.wapy_ref or payment.reference or "?"
    montant = f"{payment.amount} XOF" if payment.amount is not None else "montant inconnu"
    _mettre_en_file(s, (
        f"⚠️ <b>Paiement à vérifier : {issue}</b>\n"
        f"{nom}\n"
        f"Type : {telegram._echapper(kind or '?')} · Montant : {montant}\n"
        f"Réf. : {telegram._echapper(ref)}\n"
        f"{raison}"
    ), durable=durable)


def _refuser(s, payment, kind: str, issue: str, raison: str) -> str:
    """Rien n'est appliqué : la ligne prend l'issue, l'opérateur est prévenu."""
    payment.status = issue
    logger.warning("Paiement %s (%s) : %s, %s", payment.id, kind or "?", issue, raison)
    _signaler(s, payment, kind, issue,
              f"{raison}. Rien n'a été appliqué : rembourser ou créditer à la main.")
    return issue


def _texte(v) -> str:
    return v if isinstance(v, str) else ""


def _lisible(v) -> str:
    """Valeur pour une alerte : jamais « None »."""
    return "inconnu" if v is None else telegram._echapper(str(v))


def _prix_plan(plan) -> int:
    return billing.PLANS.get(plan, {}).get("price", 0) if isinstance(plan, str) else 0


def appliquer(s, payment, now: "datetime | None" = None, intent: "dict | None" = None,
              prolonger: bool = True) -> str:
    """Applique l'intention du paiement. Issue : completed | anomalie | deja_inclus.

    `intent` ({kind, plan, addons}) prime sur les colonnes de la ligne : le webhook
    GeniusPay n'a l'intention que dans les métadonnées du fournisseur.
    `prolonger` : un abonnement encore en cours est prolongé depuis son échéance.
    Faux pour GeniusPay, qui garde sa règle historique (maintenant + période) :
    sans ligne `Payment`, rien n'y détecte une notification relivrée, et seule
    cette règle rend la relivraison inoffensive.
    Une ligne déjà tranchée n'est jamais réappliquée. Ne valide rien (pas de commit).
    """
    if payment.status in TRANCHES:
        return payment.status
    now = now or datetime.utcnow()
    src = intent if intent is not None else {
        "kind": payment.kind, "plan": payment.plan, "addons": payment.addons}
    kind = _texte(src.get("kind"))
    plan = _texte(src.get("plan"))
    brutes = src.get("addons")
    addons = [a for a in (brutes if isinstance(brutes, list) else [])
              if isinstance(a, str) and a in billing.ADDONS]

    tenant = s.get(models.Tenant, payment.tenant_id)
    sub = s.get(models.Subscription, payment.tenant_id)
    if tenant is None:
        return _refuser(s, payment, kind, "anomalie", "établissement introuvable")

    if kind == "subscription":
        # Toujours cohérent : on active, ou on prolonge un abonnement encore en cours.
        if plan not in billing.PLANS:
            return _refuser(s, payment, kind, "anomalie", f"plan inconnu ({telegram._echapper(plan)})")
        if sub is None:
            sub = models.Subscription(tenant_id=tenant.id)
            s.add(sub)
        depart = now
        if (prolonger and sub.status == "active" and sub.current_period_end
                and sub.current_period_end > now):
            depart = sub.current_period_end
        sub.plan, sub.addons, sub.status = plan, addons, "active"
        sub.current_period_end = depart + timedelta(days=billing.PERIOD_DAYS)
        tenant.plan, tenant.status = plan, "active"
    elif kind == "upgrade":
        # Passage au plan supérieur : période et options conservées.
        if plan not in billing.PLANS:
            return _refuser(s, payment, kind, "anomalie", f"plan inconnu ({telegram._echapper(plan)})")
        if sub is None or sub.status != "active":
            return _refuser(s, payment, kind, "anomalie", "aucun abonnement actif")
        if _prix_plan(plan) <= _prix_plan(sub.plan):
            return _refuser(s, payment, kind, "anomalie",
                            f"plan actuel ({telegram._echapper(sub.plan or '?')}) déjà égal ou supérieur")
        sub.plan = plan
        tenant.plan = plan
    elif kind == "addon":
        # Ajout d'une option : débloquée immédiatement, même période.
        if len(addons) != 1:
            return _refuser(s, payment, kind, "anomalie", "option inconnue")
        if sub is None or sub.status != "active":
            return _refuser(s, payment, kind, "anomalie", "aucun abonnement actif")
        cle = addons[0]
        fonction = billing.ADDONS[cle].get("feature")
        if cle in (sub.addons or []) or (fonction and fonction in billing.PLANS.get(sub.plan, {}).get("features", [])):
            return _refuser(s, payment, kind, "deja_inclus", f"option {cle} déjà incluse")
        sub.addons = list(sub.addons or []) + [cle]  # nouvelle liste : la colonne JSON voit le changement
    else:
        return _refuser(s, payment, kind, "anomalie", "type de paiement inconnu")

    # Le modèle du cerveau suit les droits (plan + options, dont « modele_avance »).
    tenant.wapy_model = billing.entitlements_for(sub.plan, sub.addons or [])["model"] or tenant.wapy_model
    payment.status = "completed"
    logger.info("Paiement %s (%s) appliqué : tenant %s, plan %s", payment.id, kind, tenant.id, sub.plan)
    return "completed"


def _postgresql(s) -> bool:
    return s.get_bind().dialect.name == "postgresql"


def _verrouiller(s, payment):
    """Relit la ligne sous verrou (PostgreSQL, FOR UPDATE SKIP LOCKED).

    None si un autre traitement la tient déjà. `populate_existing` remplace la
    copie en mémoire par l'état en base : le statut est relu APRÈS le verrou.
    Ailleurs (SQLite en test), pas de verrou : l'unicité en base garantit le reste.
    """
    if not _postgresql(s):
        return payment
    return s.execute(
        select(models.Payment).where(models.Payment.id == payment.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _indetermine(s, payment, absents: list) -> str:
    """Relecture incomplète : rien n'est changé, l'opérateur est prévenu une fois."""
    logger.warning("Paiement %s : relecture lomi incomplète (%s), rien d'appliqué",
                   payment.id, ", ".join(absents))
    if payment.id not in _INDETERMINES:
        _INDETERMINES.add(payment.id)
        _signaler(s, payment, payment.kind, "relecture incomplète",
                  f"lomi n'indique pas : {', '.join(absents)}. Rien n'a été appliqué ; "
                  "la ligne reste en attente et sera relue.", durable=True)
    return "indetermine"


def traiter_lecture(s, payment, lecture: dict, now: "datetime | None" = None,
                    tx_signale: str = "") -> str:
    """Décide d'après une relecture chez lomi (`lomi.lire_paiement`). Ne valide rien.

    `tx_signale` : transaction annoncée par un webhook SIGNÉ (identifiant sûr, de
    genre transaction). Notée seulement si la relecture conforme n'en donne pas et
    que la ligne n'en a pas déjà une (relecture par session sans `transaction_id`).

    Issue : deja_traite | verrouille | attente | indetermine | failed | expired |
    refunded | anomalie | completed | deja_inclus. Échec fermé : seule une lecture
    `completed` dont montant, devise et référence correspondent à la ligne active.

    Lecture `completed` à laquelle il manque la référence, le montant ou la devise :
    `indetermine`, rien n'est changé (la ligne reste `pending` et sera relue), une
    seule alerte par paiement et par processus. Seule une valeur PRÉSENTE et
    différente donne `anomalie` (issue définitive).
    """
    if payment.status in TRANCHES:
        return "deja_traite"
    ident = payment.id
    payment = _verrouiller(s, payment)
    if payment is None:
        logger.info("Paiement %s en cours de traitement ailleurs : ignoré pour ce passage", ident)
        return "verrouille"
    if payment.status in TRANCHES:  # relu sous verrou : un traitement concurrent a pu conclure
        return "deja_traite"

    lecture = lecture if isinstance(lecture, dict) else {}
    statut = lecture.get("statut")
    if statut in ("failed", "expired"):
        payment.status = statut
        return statut
    if statut == "refunded":
        payment.status = "refunded"
        _signaler(s, payment, payment.kind, "remboursé", "lomi indique un remboursement.")
        return "refunded"
    if statut != "completed":
        if statut != "pending":
            logger.warning("Paiement %s : statut lomi %r, aucune activation", payment.id, statut)
        return "attente"

    montant, devise, ref = lecture.get("montant"), lecture.get("devise"), lecture.get("ref")
    if not payment.wapy_ref or (payment.amount or 0) <= 0:
        # Ligne inexploitable (jamais pour une ligne ouverte par `demarrer`).
        return _refuser(s, payment, payment.kind, "anomalie",
                        "Ligne de paiement sans référence ou sans montant : impossible à vérifier")
    absents = [nom for nom, present in (
        ("référence", isinstance(ref, str) and ref != ""),
        ("montant", type(montant) is int and montant != 0),
        ("devise", isinstance(devise, str) and devise != ""),
    ) if not present]
    if absents:
        return _indetermine(s, payment, absents)

    ecarts = []
    if devise != "XOF":
        ecarts.append(f"devise lue {telegram._echapper(devise)}")
    if montant != payment.amount:
        ecarts.append(f"montant lu {_lisible(montant)} au lieu de {_lisible(payment.amount)}")
    if ref != payment.wapy_ref:
        ecarts.append("référence différente")
    if ecarts:
        return _refuser(s, payment, payment.kind, "anomalie",
                        "Paiement lu chez lomi non conforme : " + ", ".join(ecarts))

    # Contrôles passés : la transaction relue prime ; à défaut celle du webhook
    # signé, sans jamais remplacer une transaction déjà connue.
    payment.provider_tx_id = (_texte(lecture.get("tx_id")) or payment.provider_tx_id
                              or _texte(tx_signale) or None)
    return appliquer(s, payment, now)


def demarrer(s, tenant, kind: str, plan: str, addons: list, amount: int, titre: str,
             public_url: str) -> dict:
    """Ouvre un paiement lomi. `amount` est calculé côté serveur par l'appelant.

    La ligne est validée AVANT l'appel : un webhook ou le rattrapage la retrouvent
    même si la réponse de lomi se perd. Échec du client : ligne `failed`, LomiError.
    """
    ref = uuid.uuid4().hex
    p = models.Payment(
        tenant_id=tenant.id, provider="lomi", kind=kind, plan=plan or "",
        addons=list(addons or []), amount=amount, currency="XOF", status="pending",
        description=titre, wapy_ref=ref,
    )
    s.add(p)
    s.commit()
    ident = p.id
    try:
        res = lomi.create_checkout(amount, titre, ref,
                                   success_url=f"{public_url}/dashboard?paid=1",
                                   cancel_url=f"{public_url}/dashboard")
    except Exception as e:
        try:
            p.status = "failed"
            s.commit()
        except Exception as e2:
            # Base indisponible à son tour : la ligne reste `pending`, le
            # rattrapage la fermera. L'erreur remontée reste celle de lomi.
            try:
                s.rollback()
            except Exception:
                pass  # connexion perdue : la session est de toute façon à jeter
            logger.error("Paiement lomi %s : échec non enregistré (%s)", ident, type(e2).__name__)
        if isinstance(e, lomi.LomiError):
            logger.error("Paiement lomi %s : création refusée (%s)", ident, e)
            raise e
        logger.error("Paiement lomi %s : erreur inattendue du client (%s)", ident, type(e).__name__)
        raise lomi.LomiError("création du paiement impossible") from None
    p.provider_session_id = res["session_id"]
    p.checkout_url = res["url"]
    s.commit()
    return {"checkout_url": res["url"], "amount": amount}


# --- Rattrapage ------------------------------------------------------------------

RATTRAPAGE_AGE_MIN = timedelta(minutes=5)     # laisse d'abord au webhook le temps d'arriver
RATTRAPAGE_EXPIRATION = timedelta(hours=24)   # au-delà, une ligne sans issue peut expirer
_FERMEES = ("failed", "expired", "refunded", "anomalie", "deja_inclus")


def _annuler(s) -> None:
    try:
        s.rollback()
    except Exception:
        pass  # connexion perdue : la session est de toute façon à jeter


def _fermer(s) -> None:
    try:
        s.close()
    except Exception:
        pass


def _expirer(s, payment, now) -> "str | None":
    """Ferme la ligne en `expired` en passant par `traiter_lecture` : verrou de
    ligne et statut relu sous verrou, une issue concurrente n'est pas écrasée."""
    return "fermes" if traiter_lecture(s, payment, {"statut": "expired"}, now) == "expired" else None


def _garder(s, payment, cause: str, now) -> str:
    """Ligne de plus de 24 h payée peut-être mais illisible : jamais expirée.

    Elle reste en attente (relue à chaque cycle) ; l'opérateur est prévenu au plus
    une fois par jour. L'alerte décrit un fait observé chez lomi, pas une écriture :
    elle est durable (elle part même si la transaction est annulée).
    """
    jour = now.date()
    if _GARDES_SIGNALES.get(payment.id) != jour:
        _GARDES_SIGNALES[payment.id] = jour
        logger.warning("Paiement %s en attente depuis plus de 24 h (%s) : gardé, opérateur prévenu",
                       payment.id, cause)
        _signaler(s, payment, payment.kind, "en attente depuis plus de 24 h",
                  f"Relecture lomi : {cause}. La ligne n'est pas expirée (le client a peut-être "
                  "payé) et reste relue à chaque cycle : vérifier dans le tableau de bord lomi, "
                  "puis activer ou rembourser à la main.", durable=True)
    return "gardes"


def _rattraper_ligne(s, ident, now, lire) -> "str | None":
    """Relit une ligne et en tire l'issue. Rend la clé du bilan à incrémenter, ou None."""
    payment = s.get(models.Payment, ident)
    if payment is None or payment.provider != "lomi" or payment.status != "pending":
        return None  # traitée entre-temps (webhook, autre rattrapage)
    vieille = payment.created_at is not None and now - payment.created_at >= RATTRAPAGE_EXPIRATION
    # Même choix que le webhook : la session de la ligne (issue de NOTRE création,
    # elle porte nos métadonnées) d'abord, la transaction seulement à défaut.
    sess, tx = payment.provider_session_id or "", payment.provider_tx_id or ""
    if not sess and not tx:
        # Création jamais aboutie chez lomi : rien à relire. Elle attend 24 h, puis expire.
        return _expirer(s, payment, now) if vieille else None
    # Aucune transaction de base ouverte pendant l'appel réseau ; la ligne est relue après.
    s.rollback()
    lecture = lire(session_id=sess) if sess else lire(tx_id=tx)
    lecture = lecture if isinstance(lecture, dict) else {}
    payment = s.get(models.Payment, ident)
    if payment is None:
        return None
    # Écritures différées jusqu'au commit de l'appelant, comme dans le webhook.
    with s.no_autoflush:
        issue = traiter_lecture(s, payment, lecture, now)
        if issue == "completed":
            return "actives"
        if issue in _FERMEES:
            return "fermes"
        if not vieille or issue not in ("attente", "indetermine"):
            return None  # en attente, ligne tenue ailleurs ou déjà traitée : rien de plus
        statut = lecture.get("statut")
        if issue == "attente" and statut == "pending":
            return _expirer(s, payment, now)  # rien de payé en vue chez lomi après 24 h
        cause = "incomplète" if issue == "indetermine" else f"statut « {_lisible(statut)} »"
        return _garder(s, payment, cause, now)


def _rattraper_un(session_factory, ident, now, lire) -> "str | None":
    """Une ligne, une session, une transaction. Ne lève jamais."""
    s = None
    try:
        s = session_factory()
        cle = _rattraper_ligne(s, ident, now, lire)
        s.commit()
    except Exception as e:
        cle = "erreurs"
        # LomiError : message sans clé par construction ; ailleurs, le type seul.
        cause = str(e) if isinstance(e, lomi.LomiError) else type(e).__name__
        logger.error("Rattrapage lomi : paiement %s non traité (%s)", ident, cause)
        if s is not None:
            _annuler(s)
    if s is not None:
        # Après le commit ; après un rollback, seules les alertes durables restent.
        envoyer_alertes(s)
        _fermer(s)
    return cle


def rattraper(session_factory, now: "datetime | None" = None, limite: int = 20,
              lecteur=None) -> dict:
    """Relit chez lomi les paiements restés `pending` (webhook perdu). Ne lève jamais.

    Seules les lignes lomi en attente depuis au moins 5 minutes, les plus anciennes
    d'abord, `limite` au plus. Chaque ligne a sa propre session et sa propre
    transaction : une erreur est comptée, journalisée, et le cycle continue.
    Issues : `completed` active ; `failed`, `expired`, `refunded`, `anomalie`,
    `deja_inclus` ferment ; le reste laisse la ligne en attente. Au-delà de 24 h,
    une relecture `pending` (ou une ligne sans identifiant lomi) expire ; une
    relecture incomplète ou d'un statut inconnu garde la ligne et prévient
    l'opérateur une fois par jour. `lecteur` remplace `lomi.lire_paiement` (tests).
    """
    bilan = {"actives": 0, "fermes": 0, "gardes": 0, "erreurs": 0}
    if not lomi.configure():
        return bilan  # échec fermé : ni relecture ni journal
    now = now or datetime.utcnow()
    lire = lecteur or lomi.lire_paiement
    ids = []
    try:
        s = session_factory()
        try:
            ids = [i for (i,) in s.query(models.Payment.id)
                   .filter(models.Payment.provider == "lomi",
                           models.Payment.status == "pending",
                           models.Payment.created_at <= now - RATTRAPAGE_AGE_MIN)
                   .order_by(models.Payment.created_at, models.Payment.id)
                   .limit(limite).all()]
        finally:
            _fermer(s)
    except Exception as e:
        bilan["erreurs"] += 1
        logger.error("Rattrapage lomi : lecture des paiements en attente impossible (%s)",
                     type(e).__name__)
    for ident in ids:
        cle = _rattraper_un(session_factory, ident, now, lire)
        if cle:
            bilan[cle] += 1
    if any(bilan.values()):
        logger.info("Rattrapage lomi : %s", bilan)
    return bilan
