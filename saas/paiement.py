"""Logique de paiement des abonnements, indépendante du fournisseur.

- demarrer : enregistre la ligne `Payment` AVANT d'appeler lomi, puis y range la
  session de paiement. Une seule tentative (la création n'est pas idempotente).
- traiter_lecture : décide d'après une relecture faite chez lomi, jamais sur la
  seule foi d'une notification. Idempotente ; ligne toujours relue (sous verrou
  sur PostgreSQL).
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
import time
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import event, or_, select
from sqlalchemy.exc import IntegrityError

from saas import billing, lomi, models, telegram

logger = logging.getLogger("wapy.saas")

PAIEMENTS_EN_COURS_MAX = 5  # paiements lomi en attente (moins de 24 h) par établissement

# Issues définitives : une ligne qui les porte n'est plus jamais rejugée.
TRANCHES = ("completed", "anomalie", "deja_inclus")

_FILE = "alertes_paiement"  # [(texte, durable)] dans l'ordre d'émission
_ECOUTE = "alertes_paiement_ecoute"

# Paiements déjà signalés pour une relecture incomplète : une alerte par paiement
# et par processus, même si lomi rejoue et que le rattrapage relit chaque cycle.
_INDETERMINES: set = set()

# Mémoires du rattrapage, par identifiant de paiement (processus de l'API) :
# - _GARDES_SIGNALES : jour de la dernière alerte « en attente depuis plus de 24 h » ;
# - _DERNIERS_ESSAIS : instant de la dernière tentative (rotation, délais) ;
# - _ERREURS_CONSECUTIVES : erreurs de suite, remis à zéro par un commit réussi ;
# - _ERREURS_SIGNALEES / _ERREURS_JOURNALISEES : jour de la dernière alerte, du
#   dernier ERROR (les suivants du jour sont des WARNING).
_GARDES_SIGNALES: dict = {}
_DERNIERS_ESSAIS: dict = {}
_ERREURS_CONSECUTIVES: dict = {}
_ERREURS_SIGNALEES: dict = {}
_ERREURS_JOURNALISEES: dict = {}
# WARNING d'une ligne gardée en attente : (paiement, motif) -> jour.
_AVERTIS: dict = {}
# Alertes du rattrapage par ligne et par motif (session payée sans transaction
# completed) : (paiement, motif) -> jour de la dernière.
_SIGNALEMENTS_LIGNE: dict = {}
# Session payée sans transaction completed, vue de suite : paiement -> (première fois, lectures).
_SESSIONS_PAYEES_VUES: dict = {}
# Récapitulatifs du rattrapage (recherches incomplètes, saturation) : motif -> jour du dernier.
_RECAPITULATIFS: dict = {}
# Constats d'un cycle de rattrapage, remis à zéro au début de chaque cycle
# (`lectures_ok` : lignes dont la relecture lomi a abouti, sans 429 ; `ligne_429` :
# la ligne qui a reçu un 429 et interrompu le cycle).
_CYCLE: dict = {"tronquees": [], "expirees": [], "lectures_ok": set(), "ligne_429": None}
# Limite de débit lomi (429) : {"jusqu_a": instant avant lequel rien n'est relu,
# "depuis": premier cycle interrompu, "cycles": cycles interrompus de suite,
# "alerte": jour de la dernière alerte « persistante »}.
_LIMITE_DEBIT: dict = {}
# Lignes lomi d'un autre environnement (ou sans environnement) déjà signalées :
# une alerte par ligne et par processus, partagée par le webhook et le rattrapage.
_ENV_SIGNALES: set = set()
# Paiements pour lesquels un webhook de succès SIGNÉ a été reçu : si le rattrapage
# les ferme ensuite (failed, expired), les signaux se contredisent.
_SUCCES_SIGNALES: set = set()
# Succès signé non conclu par le webhook : jour de la dernière alerte, par paiement.
_NON_CONCLUS: dict = {}
# Clés lomi absentes alors que des paiements lomi attendent : {"alerte": jour, "journal": instant}.
_CLES_ABSENTES: dict = {}
# Journaux bornés (refus du webhook) : clé -> instant (horloge monotone) du dernier.
_JOURNAUX_LIMITES: dict = {}
_horloge_journal = time.monotonic


def journaliser_au_plus(cle: str, intervalle: float, niveau: int, message: str, *args) -> bool:
    """Journalise au plus une fois par `intervalle` secondes pour `cle`. Vrai si écrit."""
    t = _horloge_journal()
    dernier = _JOURNAUX_LIMITES.get(cle)
    if dernier is not None and t - dernier < intervalle:
        return False
    _JOURNAUX_LIMITES[cle] = t
    logger.log(niveau, message, *args)
    return True


def noter_non_conclu(ident, now: "datetime | None" = None) -> None:
    """Le paiement vient d'être signalé (par une autre alerte) : rien de plus aujourd'hui."""
    _NON_CONCLUS[ident] = (now or datetime.utcnow()).date()


def signaler_non_conclu(ident, motif: str, detail: str = "", now: "datetime | None" = None) -> bool:
    """Succès signé que le webhook ne peut pas conclure : alerte directe (rien n'est
    écrit), une fois par paiement et par jour, identifiants seulement. Vrai si envoyée."""
    jour = (now or datetime.utcnow()).date()
    if _NON_CONCLUS.get(ident) == jour:
        return False
    _NON_CONCLUS[ident] = jour
    alerter(
        "⚠️ <b>Paiement lomi : succès signé non conclu</b>\n"
        f"Paiement n°{ident} : {motif}.\n"
        f"{detail + chr(10) if detail else ''}"
        "Rien n'a été appliqué ; lomi rejouera et le rattrapage relira la ligne. "
        "Le client a peut-être payé : vérifier dans le tableau de bord lomi.")
    return True


def signaler_transaction_non_relue(tx_id: str, detail: str = "", now: "datetime | None" = None) -> bool:
    """Succès signé qui ne cite que sa transaction, et celle-ci n'a pas pu être relue
    pour retrouver la ligne : alerte directe, une fois par transaction et par jour,
    identifiants seulement. Vrai si envoyée."""
    jour = (now or datetime.utcnow()).date()
    cle = ("transaction", tx_id)
    if _NON_CONCLUS.get(cle) == jour:
        return False
    _NON_CONCLUS[cle] = jour
    alerter(
        "⚠️ <b>Paiement lomi : succès signé non conclu</b>\n"
        f"Transaction {telegram._echapper(str(tx_id)[:120])} : relecture chez lomi impossible, "
        "ligne Wapy non retrouvée.\n"
        f"{detail + chr(10) if detail else ''}"
        "Rien n'a été appliqué ; lomi rejouera et le rattrapage relira les paiements en attente. "
        "Le client a peut-être payé : vérifier dans le tableau de bord lomi.")
    return True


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

    # Une activation à la fois par établissement : deux paiements DIFFÉRENTS du même
    # établissement ne s'excluent pas par le verrou de leur ligne, et l'abonnement est
    # calculé puis écrit en entier (sinon une option ou une période payée se perd).
    # Sa ligne est donc verrouillée (FOR NO KEY UPDATE sur PostgreSQL : les insertions
    # qui la référencent ne sont pas bloquées ; avec attente, jamais SKIP LOCKED ;
    # ignoré par SQLite) et l'abonnement relu en base APRÈS le verrou. Ordre des
    # verrous toujours « ligne de paiement (traiter_lecture), puis établissement » :
    # aucun cycle, chaque activation ne tient que sa propre ligne de paiement.
    tenant = s.execute(
        select(models.Tenant).where(models.Tenant.id == payment.tenant_id)
        .with_for_update(key_share=True).execution_options(populate_existing=True)
    ).scalar_one_or_none()
    sub = s.get(models.Subscription, payment.tenant_id, populate_existing=True)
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


def environnement_conforme(payment) -> bool:
    """Vrai si la ligne a été ouverte dans l'environnement lomi courant.
    NULL (ligne d'avant la colonne, ou non lomi) n'est jamais conforme."""
    return payment.environnement is not None and payment.environnement == lomi.environnement()


def signaler_environnement(ident, env_ligne) -> bool:
    """Ligne d'un autre environnement : alerte directe (rien n'est écrit), une fois
    par ligne et par processus. Vrai si l'alerte vient d'être envoyée."""
    return bool(_signaler_environnements([(ident, env_ligne)]))


def _signaler_environnements(lignes: list) -> int:
    """Une seule alerte pour les lignes [(id, environnement)] pas encore signalées."""
    nouvelles = [(i, e) for i, e in lignes if i not in _ENV_SIGNALES]
    if not nouvelles:
        return 0
    courant = telegram._echapper(lomi.environnement())
    detail = "\n".join(
        f"Paiement n°{i} : ouvert en « {telegram._echapper(e)} »" if e else
        f"Paiement n°{i} : environnement non noté" for i, e in nouvelles[:20])
    reste = f"\n(et {len(nouvelles) - 20} autre(s))" if len(nouvelles) > 20 else ""
    logger.warning("Paiements lomi d'un autre environnement que %s ignorés : %s", lomi.environnement(),
                   ", ".join(str(i) for i, _e in nouvelles[:20]))
    alerter(
        "⚠️ <b>Paiement lomi d'un autre environnement</b>\n"
        f"{detail}{reste}\n"
        f"Configuration actuelle : « {courant} ». Rien n'a été relu ni appliqué : vérifier dans le "
        "tableau de bord lomi de l'environnement de la ligne, puis activer, rembourser ou clore à la main.")
    _ENV_SIGNALES.update(i for i, _e in nouvelles)
    return len(nouvelles)


def _postgresql(s) -> bool:
    """Base PostgreSQL (verrou de ligne réel). Informatif : `_verrouiller` relit
    toujours la ligne, quelle que soit la base."""
    return s.get_bind().dialect.name == "postgresql"


def _verrouiller(s, payment):
    """Relit TOUJOURS la ligne, sous verrou quand la base le permet.

    PostgreSQL : FOR UPDATE SKIP LOCKED, None si un autre traitement la tient déjà.
    Ailleurs (SQLite), la clause est ignorée par le compilateur mais la ligne est
    relue quand même : `populate_existing` remplace la copie en mémoire par l'état
    en base, le statut est donc jugé sur la base et jamais sur une copie périmée
    (sinon une activation concurrente serait réappliquée).
    """
    return s.execute(
        select(models.Payment).where(models.Payment.id == payment.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def _avertir(payment, motif: str, now, message: str, *args) -> None:
    """WARNING au plus une fois par paiement, par motif et par jour : une ligne
    gardée en attente est relue par le webhook rejoué et par chaque rattrapage."""
    jour = (now or datetime.utcnow()).date()
    cle = (payment.id, motif)
    if _AVERTIS.get(cle) != jour:
        _AVERTIS[cle] = jour
        logger.warning(message, *args)


def _indetermine(s, payment, absents: list, now=None, constat: str = "", motif: str = "") -> str:
    """Relecture incomplète : rien n'est changé, l'opérateur est prévenu une fois.
    `constat` remplace « lomi n'indique pas : ... » dans l'alerte ; `motif` donne à
    ce constat sa propre alerte (une autre relecture incomplète ne la masque pas)."""
    _avertir(payment, "incomplete", now, "Paiement %s : relecture lomi incomplète (%s), rien d'appliqué",
             payment.id, ", ".join(absents))
    cle = (payment.id, motif) if motif else payment.id
    if cle not in _INDETERMINES:
        _INDETERMINES.add(cle)
        constat = constat or "lomi n'indique pas : " + ", ".join(absents)
        _signaler(s, payment, payment.kind, "relecture incomplète",
                  f"{constat}. Rien n'a été appliqué ; "
                  "la ligne reste en attente et sera relue.", durable=True)
    return "indetermine"


# Environnement d'une TRANSACTION relue (`environment`), selon LOMI_ENV. Confirmé sur
# le sandbox (27/10/2026) : « test » ; confirmé par le support lomi : « test » ou
# « live », valeur de référence (« sandbox » et « production » restent acceptées).
_ENV_TRANSACTION = {"sandbox": ("test", "sandbox"), "live": ("live", "production")}
_ENV_CONNUS = {v for valeurs in _ENV_TRANSACTION.values() for v in valeurs}


def _montant_lu(v):
    """Montant d'une relecture : nombre fini non nul (int ou float), None sinon."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (0, float("inf"), float("-inf")):
        return None
    return int(v) if isinstance(v, float) and v.is_integer() else v


_SESSIONS_FINIES = ("failed", "expired")  # session terminée : échouée, annulée (« failed ») ou expirée
# Règle (b) : statuts de la transaction choisie qui laissent expirer une ligne tronquée de
# session terminée ; une transaction retenue (held) la garde (alerte quotidienne).
_STATUTS_REGLE_B = ("inconnu", "pending", "failed", "expired")


def _session_payee(lecture: dict) -> bool:
    """lomi dit la session `completed` : la ligne n'est alors JAMAIS fermée ni expirée
    (un essai échoué puis un essai réussi mais invisible, ou au webhook perdu)."""
    return lecture.get("statut_session") == "completed"


def _echec_definitif(payment, lecture: dict, now) -> bool:
    """Échec lu sur une transaction trouvée par la session : il ne ferme la ligne que
    si la session est terminée, ou la ligne a plus de 24 h (aucune transaction
    completed trouvée : sinon elle aurait été choisie) ; jamais si la session est
    payée, si la recherche a été tronquée (une transaction completed peut être
    au-delà) ou si une entrée `completed` sans identifiant a été vue."""
    if lecture.get("tronquee") is True or lecture.get("completed_sans_id") is True or _session_payee(lecture):
        return False
    if lecture.get("statut_session") in _SESSIONS_FINIES:
        return True
    cree = payment.created_at
    return cree is not None and (now or datetime.utcnow()) - cree >= RATTRAPAGE_EXPIRATION


def traiter_lecture(s, payment, lecture: dict, now: "datetime | None" = None,
                    tx_signale: str = "", exiger_pending: bool = False) -> str:
    """Décide d'après une relecture chez lomi (`lomi.lire_paiement_verifie`). Ne valide rien.

    `tx_signale` : transaction annoncée par un webhook SIGNÉ (identifiant sûr, de
    genre transaction). Notée seulement si la relecture conforme n'en donne pas et
    que la ligne n'en a pas déjà une (relecture par session sans `transaction_id`).

    `exiger_pending` (rattrapage) : la ligne doit être encore `pending` une fois
    relue sous verrou, sinon `deja_traite` ; un statut posé entre-temps (un
    remboursement par exemple) n'est jamais écrasé par une relecture plus ancienne.

    Issue : deja_traite | verrouille | attente | indetermine | failed | expired |
    refunded | anomalie | completed | deja_inclus. Échec fermé : seule une lecture
    `completed` (d'une transaction) conforme active : devise XOF, montant payé (brut)
    entre le prix de la ligne et 1,5 x prix + 1000 (sans brut : net à 1 XOF près),
    transaction rattachée à la ligne par
    notre référence OU par notre session, environnement de la transaction (s'il est
    donné) celui de LOMI_ENV, référence de la session (si elle est donnée) la nôtre.

    Lecture `completed` sans rattachement (ni référence ni session), sans montant,
    sans devise ou d'un environnement inconnu, ou plusieurs transactions `completed`
    pour la session (`ambigu`) : `indetermine`, rien n'est changé (la ligne reste
    `pending` et sera relue), une seule alerte par paiement et par processus. Seule
    une valeur PRÉSENTE et différente donne `anomalie` (issue définitive).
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
    if exiger_pending and payment.status != "pending":
        return "deja_traite"

    lecture = lecture if isinstance(lecture, dict) else {}
    statut = lecture.get("statut")
    if statut in ("failed", "expired"):
        if lecture.get("par_liste") is True and not _echec_definitif(payment, lecture, now):
            # Transaction trouvée par la session encore ouverte : le client peut réessayer
            # dans la même session ; une recherche tronquée ne ferme jamais rien.
            _avertir(payment, "essai_echoue", now, "Paiement %s : essai %s lu, session lomi %r : "
                     "ligne laissée en attente", payment.id, statut, lecture.get("statut_session"))
            return "attente"
        payment.status = statut
        return statut
    if statut == "refunded":
        if lecture.get("par_liste") is True and _session_payee(lecture):
            # Session payée : jamais fermée sur la foi d'une transaction de la liste ;
            # le rattrapage alerte (« transaction completed introuvable »).
            _avertir(payment, "rembourse_liste", now, "Paiement %s : remboursement lu, session lomi "
                     "payée : ligne laissée en attente", payment.id)
            return "attente"
        payment.status = "refunded"
        _signaler(s, payment, payment.kind, "remboursé", "lomi indique un remboursement.")
        return "refunded"
    if lecture.get("ambigu") is True:
        # Plusieurs transactions `completed` pour notre session : aucune n'est choisie.
        return _indetermine(s, payment, ["plusieurs transactions completed"], now,
                            constat="lomi montre plusieurs transactions completed pour la même "
                                    "session (double paiement possible)")
    if statut != "completed":
        if statut != "pending":
            _avertir(payment, "statut", now, "Paiement %s : statut lomi %r, aucune activation",
                     payment.id, statut)
        return "attente"

    devise, ref, sess = lecture.get("devise"), lecture.get("ref"), lecture.get("session_id")
    if not payment.wapy_ref or (payment.amount or 0) <= 0:
        # Ligne inexploitable (jamais pour une ligne ouverte par `demarrer`).
        return _refuser(s, payment, payment.kind, "anomalie",
                        "Ligne de paiement sans référence ou sans montant : impossible à vérifier")
    # Confirmé sur le sandbox (27/10/2026, MTN puis carte) : le client paie le prix PLUS
    # des frais (brut, `montant_brut`) ; lomi retient ensuite ses frais sur ce brut, et le
    # net (ce que Wapy reçoit) peut être sous le prix (carte internationale : 2 932.74
    # pour 3 000, brut 3 404). On vérifie donc que le client a payé AU MOINS le prix :
    # prix <= brut <= 1,5 x prix + 1000 (au-delà : anomalie, décision humaine). Sans brut,
    # le net à 1 XOF près en tient lieu (ancienne règle).
    net = _montant_lu(lecture["montant_net"] if "montant_net" in lecture else lecture.get("montant"))
    brut = _montant_lu(lecture.get("montant_brut"))
    montants = [m for m in (net, brut) if m is not None]
    # Rattachement de la transaction à la ligne : notre référence (métadonnée de la
    # transaction) ou notre session (portée par la transaction : confirmé sur le
    # sandbox, c'est elle qui lie). Une session n'est comparée que si la ligne en a une.
    ref_lue = isinstance(ref, str) and ref != ""
    sess_lue = isinstance(sess, str) and sess != "" and bool(payment.provider_session_id)
    # Environnement de la TRANSACTION (absent : seule la règle de la ligne vaut).
    env_tx = lecture.get("environnement")
    env_tx = env_tx.strip().lower() if isinstance(env_tx, str) else ""
    # Montant déjà remboursé (`refunded_amount`) : absent = 0 ; illisible = rien de conclu.
    rembourse = lecture.get("montant_rembourse", 0)
    rembourse_lu = (not isinstance(rembourse, bool) and isinstance(rembourse, (int, float))
                    and rembourse == rembourse and 0 <= rembourse < float("inf"))
    absents = [nom for nom, present in (
        ("référence ou session", ref_lue or sess_lue),
        ("montant", bool(montants)),
        ("devise", isinstance(devise, str) and devise != ""),
        (f"environnement reconnu (lu « {telegram._echapper(env_tx[:20])} »)", not env_tx or env_tx in _ENV_CONNUS),
    ) if not present]
    if absents:
        return _indetermine(s, payment, absents, now)
    if not rembourse_lu:
        # Alerte propre (une autre relecture incomplète ne la masque pas) : décision manuelle.
        return _indetermine(s, payment, ["montant remboursé lisible"], now, motif="rembourse_illisible",
                            constat="montant remboursé illisible chez lomi : décision manuelle")

    ecarts = []
    if devise != "XOF":
        ecarts.append(f"devise lue {telegram._echapper(devise)}")
    if brut is not None:
        montant_ok = payment.amount <= brut <= payment.amount * 1.5 + 1000
    else:
        montant_ok = net is not None and abs(net - payment.amount) <= 1
    if not montant_ok:
        lus = " / ".join(_lisible(m) for m in montants)
        ecarts.append(f"montant lu {lus} au lieu de {_lisible(payment.amount)}"
                      + (" (payé : brut, frais compris)" if brut is not None else ""))
    if ref_lue and ref != payment.wapy_ref:
        ecarts.append("référence différente")
    if sess_lue and sess != payment.provider_session_id:
        ecarts.append("session différente")
    ref_session = lecture.get("ref_session")
    if isinstance(ref_session, str) and ref_session and ref_session != payment.wapy_ref:
        ecarts.append("référence de la session différente")
    attendus = _ENV_TRANSACTION.get(lomi.environnement(), ())
    if env_tx and env_tx not in attendus:
        # Une transaction de test n'active jamais en live, ni l'inverse.
        ecarts.append(f"environnement de la transaction « {telegram._echapper(env_tx)} » "
                      f"au lieu de « {telegram._echapper(lomi.environnement())} »")
    if ecarts:
        return _refuser(s, payment, payment.kind, "anomalie",
                        "Paiement lu chez lomi non conforme : " + ", ".join(ecarts))
    if net is not None and net < payment.amount - 1:
        # Conforme (le client a payé au moins le prix) : les frais lomi dépassent le
        # surcoût payé, c'est un coût pour Wapy, pas un manque de paiement. Journal seul.
        logger.info("Paiement %s : frais lomi supérieurs au surcoût payé : Wapy reçoit %s pour un prix %s",
                    payment.id, net, payment.amount)
    if rembourse > 0:
        # Transaction `completed` déjà remboursée (en partie ou en totalité) : jamais
        # d'activation automatique, l'opérateur décide (échec fermé, ligne relue).
        return _indetermine(s, payment, ["remboursement partiel"], now, motif="rembourse",
                            constat=f"transaction remboursée en partie ({_lisible(rembourse)} XOF déjà "
                                    "remboursés chez lomi) : décision manuelle")

    # Contrôles passés : la transaction relue prime ; à défaut celle du webhook
    # signé, sans jamais remplacer une transaction déjà connue.
    payment.provider_tx_id = (_tx_sur(payment, lecture.get("tx_id"), now) or payment.provider_tx_id
                              or _tx_sur(payment, tx_signale, now) or None)
    if brut is not None:
        payment.montant_paye = int(round(brut))
    return appliquer(s, payment, now)


def _tx_sur(payment, v, now) -> str:
    """Identifiant de transaction enregistrable, sinon "" (l'activation continue).

    Même règle que `lomi.identifiant_sur` : 120 caractères au plus (taille de la
    colonne : au-delà, le commit échouerait et la relecture serait rejouée sans
    fin), jeu de caractères sûr. La valeur refusée n'est jamais journalisée.
    """
    v = _texte(v)
    if not v or lomi.identifiant_sur(v):
        return v
    _avertir(payment, "tx_hors_format", now,
             "Paiement %s : identifiant de transaction lomi hors format (%d caractères), non enregistré",
             payment.id, len(v))
    return ""


def demarrer(s, tenant, kind: str, plan: str, addons: list, amount: int, titre: str,
             public_url: str) -> dict:
    """Ouvre un paiement lomi. `amount` est calculé côté serveur par l'appelant.

    La ligne est validée AVANT l'appel : un webhook ou le rattrapage la retrouvent
    même si la réponse de lomi se perd. Échec du client : ligne `failed`, LomiError.
    """
    # Au plus PAIEMENTS_EN_COURS_MAX paiements lomi en attente de moins de 24 h par
    # établissement (M5) : vérifié avant toute écriture et tout appel à lomi.
    en_cours = (s.query(models.Payment.id)
                .filter(models.Payment.tenant_id == tenant.id, models.Payment.provider == "lomi",
                        models.Payment.status == "pending",
                        models.Payment.created_at > datetime.utcnow() - RATTRAPAGE_EXPIRATION)
                .count())
    if en_cours >= PAIEMENTS_EN_COURS_MAX:
        raise HTTPException(status_code=429, detail="Un paiement est déjà en cours")
    ref = uuid.uuid4().hex
    p = models.Payment(
        tenant_id=tenant.id, provider="lomi", kind=kind, plan=plan or "",
        addons=list(addons or []), amount=amount, currency="XOF", status="pending",
        description=titre, wapy_ref=ref, environnement=lomi.environnement(),
    )
    s.add(p)
    s.commit()
    ident = p.id
    try:
        res = lomi.create_checkout(amount, titre, ref,
                                   success_url=f"{public_url}/dashboard?paid=1",
                                   cancel_url=f"{public_url}/dashboard")
        # Réponse contrôlée avant d'être enregistrée ou rendue au client : un
        # identifiant hors format ne serait jamais relu, un lien non https jamais ouvert.
        if not lomi.identifiant_sur(res.get("session_id")):
            raise lomi.LomiError("identifiant de session lomi hors format")
        url = res.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise lomi.LomiError("lien de paiement lomi hors format")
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
RATTRAPAGE_BUDGET = 30.0                      # secondes : au-delà, plus de nouvelle ligne
RATTRAPAGE_SESSION_EXPIREE = timedelta(hours=2)  # session expirée sans transaction : close au-delà
RATTRAPAGE_SESSION_PAYEE = timedelta(minutes=30)  # session payée sans transaction : alerte au-delà
RATTRAPAGE_RECHERCHE_AGE = timedelta(minutes=60)  # recherche tronquée : récapitulée au-delà (ou session finie)
RATTRAPAGE_ERREURS_MAX = 3                    # erreurs de suite avant l'alerte (après 24 h)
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


def _garder_durables(s) -> None:
    """Après un échec, seules les alertes durables restent en file : filtrées ici
    explicitement, même si le rollback a échoué (son écouteur n'a alors rien vidé)."""
    try:
        durables = [a for a in s.info.pop(_FILE, None) or [] if a[1]]
        if durables:
            s.info[_FILE] = durables
    except Exception as e:
        logger.error("File d'alertes facturation illisible (%s)", type(e).__name__)


def _delai_entre_essais(age: timedelta) -> timedelta:
    """Moins d'une heure : à chaque cycle ; jusqu'à 24 h : 5 min ; au-delà : une heure."""
    if age < timedelta(hours=1):
        return timedelta(0)
    if age < RATTRAPAGE_EXPIRATION:
        return timedelta(minutes=5)
    return timedelta(hours=1)


RATTRAPAGE_CANDIDATS_MAX = 2000  # lignes lues en base par cycle (identifiants seulement)


def _candidats(session_factory, now, limite: int = 0) -> tuple:
    """([(id, created_at, tenant_id)], total) des lignes lomi `pending` depuis 5 min au moins.

    Toutes, jusqu'à RATTRAPAGE_CANDIDATS_MAX (identifiant, date, établissement : une
    requête légère) : la rotation de `_choisir` les sert toutes, les jamais relues
    d'abord, et aucune ligne de 24 h ou plus n'est affamée par d'autres qui ne se
    ferment jamais. Au-delà du plafond : les plus récentes ET les plus anciennes
    (moitié chacune, sans doublon), et `total` (le nombre réel) permet de signaler
    la saturation. `limite` : sans effet (gardé pour compatibilité).
    """
    P = models.Payment
    s = session_factory()
    try:
        # Lignes de l'environnement courant seulement (C1) : les autres sont
        # signalées par `_autres_environnements`, jamais relues.
        base = (s.query(P.id, P.created_at, P.tenant_id)
                .filter(P.provider == "lomi", P.status == "pending",
                        P.environnement == lomi.environnement(),
                        P.created_at <= now - RATTRAPAGE_AGE_MIN))
        total = base.count()
        if total <= RATTRAPAGE_CANDIDATS_MAX:
            lignes = base.order_by(P.created_at, P.id).all()
        else:
            moitie = RATTRAPAGE_CANDIDATS_MAX // 2
            lignes = (base.order_by(P.created_at.desc(), P.id.desc()).limit(moitie).all()
                      + base.order_by(P.created_at, P.id).limit(moitie).all())
        uniques = {}
        for r in lignes:
            uniques.setdefault(r[0], tuple(r))
        return list(uniques.values()), total
    finally:
        _fermer(s)


def _autres_environnements(session_factory, limite: int = 200) -> None:
    """Signale (une fois par ligne) les lignes lomi `pending` d'un autre environnement
    que l'environnement courant, ou sans environnement. Aucune n'est relue ni changée."""
    P = models.Payment
    s = session_factory()
    try:
        lignes = (s.query(P.id, P.environnement)
                  .filter(P.provider == "lomi", P.status == "pending",
                          or_(P.environnement.is_(None), P.environnement != lomi.environnement()))
                  .order_by(P.id).limit(limite).all())
    finally:
        _fermer(s)
    _signaler_environnements([(r[0], r[1]) for r in lignes])


def _cles_absentes(session_factory, now) -> None:
    """lomi inutilisable : si des paiements lomi attendent, ERROR (au plus une fois par
    heure) et alerte (au plus une fois par jour). Ils ne sont pas relus. Ne lève jamais."""
    P = models.Payment
    try:
        s = session_factory()
        try:
            n = s.query(P.id).filter(P.provider == "lomi", P.status == "pending").count()
        finally:
            _fermer(s)
    except Exception as e:
        logger.error("Rattrapage lomi : lecture des paiements en attente impossible (%s)", type(e).__name__)
        return
    if not n:
        return
    dernier = _CLES_ABSENTES.get("journal")
    if dernier is None or now - dernier >= timedelta(hours=1):
        _CLES_ABSENTES["journal"] = now
        logger.error("Rattrapage lomi : clés lomi absentes ou incohérentes, %d paiement(s) lomi "
                     "en attente non relus", n)
    if _CLES_ABSENTES.get("alerte") != now.date():
        _CLES_ABSENTES["alerte"] = now.date()
        alerter("⚠️ <b>Facturation lomi : clés absentes ou incohérentes</b>\n"
                f"{n} paiement(s) lomi en attente non relus (ni webhook ni rattrapage). "
                "Remettre les clés lomi dans le .env (même en repli GeniusPay) tant qu'il en reste.")


def _oublier(vivants: set) -> None:
    """Les mémoires du rattrapage ne gardent que les lignes encore candidates."""
    for memoire in (_DERNIERS_ESSAIS, _ERREURS_CONSECUTIVES, _ERREURS_SIGNALEES,
                    _ERREURS_JOURNALISEES, _GARDES_SIGNALES):
        for ident in [i for i in memoire if i not in vivants]:
            del memoire[ident]
    for cle in [c for c in _SIGNALEMENTS_LIGNE if c[0] not in vivants]:
        del _SIGNALEMENTS_LIGNE[cle]
    for ident in [i for i in _SESSIONS_PAYEES_VUES if i not in vivants]:
        del _SESSIONS_PAYEES_VUES[ident]


def _eligible(c, now) -> bool:
    """Le délai de la ligne depuis sa dernière tentative est écoulé (ou jamais tentée)."""
    dernier = _DERNIERS_ESSAIS.get(c[0])
    delai = _delai_entre_essais(now - c[1])
    return dernier is None or not delai or now - dernier >= delai


def _choisir(candidats: list, now, limite: int) -> list:
    """Rotation. Une ligne n'est retenue que si son délai depuis la dernière tentative
    est écoulé ; ordre : jamais tentées, puis la plus anciennement tentée, puis la
    plus ancienne. `limite // 4` places sont réservées aux lignes de 24 h ou plus
    quand il y en a ; les places inutilisées reviennent aux autres."""
    def rang(c):
        dernier = _DERNIERS_ESSAIS.get(c[0])
        return (dernier is not None, dernier or datetime.min, c[1], c[0])

    limite = max(limite, 0)
    eligibles = sorted((c for c in candidats if _eligible(c, now)), key=rang)
    anciennes = [c for c in eligibles if now - c[1] >= RATTRAPAGE_EXPIRATION]
    recentes = [c for c in eligibles if now - c[1] < RATTRAPAGE_EXPIRATION]
    reservees = anciennes[:limite // 4]
    autres = recentes[:limite - len(reservees)]
    complement = anciennes[len(reservees):limite - len(autres)]
    return sorted(reservees + autres + complement, key=rang)


def _expirer(s, payment, now) -> "str | None":
    """Ferme la ligne en `expired` en passant par `traiter_lecture` : verrou de
    ligne et statut relu sous verrou, une issue concurrente n'est pas écrasée.
    Rend « expire » (journalisé par l'appelant après son commit) ou None."""
    issue = traiter_lecture(s, payment, {"statut": "expired"}, now, exiger_pending=True)
    if issue != "expired":
        return None
    _si_succes_annonce(s, payment, issue)
    return "expire"


def _si_succes_annonce(s, payment, issue: str) -> None:
    """Ligne fermée (failed, expired) alors qu'un webhook de succès SIGNÉ a été reçu
    pour elle : alerte après le commit (rien ne part si la fermeture est annulée)."""
    if payment.id not in _SUCCES_SIGNALES:
        return
    alerter_apres_commit(s, (
        "⚠️ <b>Paiement lomi : signaux contradictoires, client peut-être payé</b>\n"
        f"Paiement n°{payment.id} : lomi a annoncé un succès (webhook signé), le rattrapage "
        f"ferme la ligne « {issue} ».\n"
        "Rien n'a été appliqué : vérifier dans le tableau de bord lomi, puis activer ou "
        "rembourser à la main."))


def _garder(s, payment, cause: str, now) -> str:
    """Ligne de plus de 24 h payée peut-être mais illisible : jamais expirée.

    Elle reste en attente (relue chaque heure) ; l'opérateur est prévenu au plus
    une fois par jour. L'alerte décrit un fait observé chez lomi, pas une écriture :
    elle est durable (elle part même si la transaction est annulée). Le jour n'est
    noté qu'une fois l'alerte en file : un échec la fait repartir au cycle suivant.
    """
    jour = now.date()
    if _GARDES_SIGNALES.get(payment.id) != jour:
        _signaler(s, payment, payment.kind, "en attente depuis plus de 24 h",
                  f"Relecture lomi : {cause}. La ligne n'est pas expirée (le client a peut-être "
                  "payé) et reste relue chaque heure : vérifier dans le tableau de bord lomi, "
                  "puis activer ou rembourser à la main.", durable=True)
        _GARDES_SIGNALES[payment.id] = jour
        logger.warning("Paiement %s en attente depuis plus de 24 h (%s) : gardé, opérateur prévenu",
                       payment.id, cause)
    return "gardes"


def _signaler_ligne(s, payment, motif: str, now, issue: str, raison: str) -> bool:
    """Alerte durable (fait observé chez lomi) au plus une fois par ligne, par motif et
    par jour. Vrai si la ligne relève de ce motif (alerte en file maintenant ou déjà
    partie aujourd'hui). Le jour n'est noté qu'une fois l'alerte en file."""
    cle, jour = (payment.id, motif), now.date()
    if _SIGNALEMENTS_LIGNE.get(cle) != jour:
        _signaler(s, payment, payment.kind, issue, raison, durable=True)
        _SIGNALEMENTS_LIGNE[cle] = jour
        logger.warning("Paiement %s : %s, opérateur prévenu", payment.id, issue)
    return True


def _session_payee_introuvable(s, payment, lecture: dict, now, tronquee: bool, vieille: bool) -> bool:
    """Session `completed` chez lomi, transaction choisie non `completed` (ou aucune) :
    jamais d'activation ni de fermeture sur cette base ; alerte durable une fois par
    ligne et par jour. Contre le retard de la liste : constat fait sur DEUX lectures de
    suite, et 30 min au moins depuis la première comme depuis la création de la ligne.
    Vrai si l'alerte est partie (maintenant ou plus tôt dans la journée)."""
    premiere, vues = _SESSIONS_PAYEES_VUES.get(payment.id, (now, 0))
    vues += 1
    _SESSIONS_PAYEES_VUES[payment.id] = (premiere, vues)
    cree = payment.created_at or premiere
    if vues < 2 or now < max(premiere, cree) + RATTRAPAGE_SESSION_PAYEE:
        return False
    statut = lecture.get("statut")
    lue = (f"transaction lue : « {_lisible(statut)} »" if lecture.get("source") == "transaction"
           else "aucune transaction de paiement trouvée")
    return _signaler_ligne(
        s, payment, "session_payee", now, "session payée côté lomi mais transaction completed introuvable",
        f"lomi montre la session « completed » mais aucune transaction completed ({lue}"
        + (" ; liste lue en partie" if tronquee else "") + "). Rien n'a été activé ni fermé : "
        "vérifier dans le tableau de bord lomi, activer ou rembourser à la main, puis clore la ligne."
        + (" Ligne en attente depuis plus de 24 h." if vieille else ""))


def _rattraper_ligne(s, ident, now, lire) -> "str | None":
    """Relit une ligne et en tire l'issue : clé du bilan, « expire », ou None."""
    payment = s.get(models.Payment, ident)
    if payment is None or payment.provider != "lomi" or payment.status != "pending":
        return None  # traitée entre-temps (webhook, autre rattrapage)
    if not environnement_conforme(payment):
        return None  # autre environnement (C1) : jamais relue ni changée
    vieille = payment.created_at is not None and now - payment.created_at >= RATTRAPAGE_EXPIRATION
    # Relecture vérifiée (I2) : la transaction connue de la ligne, sinon la session
    # puis sa transaction, cherchée dans la liste des transactions (confirmé sur le
    # sandbox, 27/10/2026 : la session ne la donne pas) ; la décision vient de celle-ci.
    sess, tx = payment.provider_session_id or "", payment.provider_tx_id or ""
    if not sess and not tx:
        # Création jamais aboutie chez lomi : rien à relire. Elle attend 24 h, puis expire.
        return _expirer(s, payment, now) if vieille else None
    # Aucune transaction de base ouverte pendant l'appel réseau ; la ligne est relue après.
    s.rollback()
    if tx:
        lecture = lire(session_id=sess, tx_id=tx)
    else:
        # Recherche par la session : la date de la ligne borne la liste (startDate,
        # pagination) ; au-delà de 2 h (règle des 2 h, puis 24 h), les transactions non
        # completed comptent aussi (une held ou pending empêche la fermeture).
        avec_echecs = (payment.created_at is not None
                       and now - payment.created_at > RATTRAPAGE_SESSION_EXPIREE)
        # Notre référence aussi : un paiement par carte la porte, sans session (confirmé sur
        # le sandbox, 27/10/2026).
        lecture = lire(session_id=sess, tx_id=tx, depuis=payment.created_at, avec_echecs=avec_echecs,
                       wapy_ref=payment.wapy_ref or "")
    _CYCLE["lectures_ok"].add(ident)  # lomi a répondu pour cette ligne (pas de 429)
    lecture = lecture if isinstance(lecture, dict) else {}
    payment = s.get(models.Payment, ident)
    if payment is None or payment.status != "pending":
        return None  # changée pendant la relecture (webhook, remboursement) : rien à appliquer
    # Écritures différées jusqu'au commit de l'appelant, comme dans le webhook.
    with s.no_autoflush:
        issue = traiter_lecture(s, payment, lecture, now, exiger_pending=True)
        if issue == "completed":
            return "actives"
        if issue in _FERMEES:
            if issue in ("failed", "expired"):
                _si_succes_annonce(s, payment, issue)
            return "fermes"
        tronquee = lecture.get("tronquee") is True
        statut_session = lecture.get("statut_session")
        statut = lecture.get("statut")
        payee = _session_payee(lecture)  # session `completed` : jamais fermée ni expirée
        age = now - payment.created_at if payment.created_at is not None else timedelta(0)
        if (issue == "attente" and lecture.get("source") == "session" and not tx and not tronquee
                and statut_session == "expired" and payment.created_at is not None
                and age > RATTRAPAGE_SESSION_EXPIREE):
            # Session expirée, liste lue jusqu'au bout, seconde liste comprise (au-delà de
            # 2 h) : aucune transaction, ni completed ni held ni pending. Rien n'a pu être payé.
            return _expirer(s, payment, now)
        if (issue == "attente" and tronquee and not tx and vieille and statut_session in _SESSIONS_FINIES
                and statut in _STATUTS_REGLE_B and lecture.get("completed_sans_id") is not True):
            # Recherche tronquée, mais lomi dit lui-même la session terminée (expirée, échouée,
            # annulée : personne n'a payé) depuis plus de 24 h, et aucune transaction retenue
            # (held) n'a été vue : la ligne expire. Une alerte (regroupée par cycle) après le commit.
            return "expire_session_finie" if _expirer(s, payment, now) else None
        if issue not in ("attente", "indetermine"):
            return None  # ligne tenue ailleurs ou déjà traitée : rien de plus
        if vieille and issue == "attente" and statut == "pending" and not tronquee and not payee:
            # Rien de payé en vue chez lomi après 24 h. Session terminée (des alertes ont pu
            # dire « rien n'a été fermé ») : l'expiration figure dans l'alerte regroupée.
            expiree = _expirer(s, payment, now)
            return "expire_session_finie" if expiree and statut_session in _SESSIONS_FINIES else expiree
        signalee = en_recapitulatif = False
        if payee and statut != "completed" and lecture.get("ambigu") is not True:
            signalee = _session_payee_introuvable(s, payment, lecture, now, tronquee, vieille)
        else:
            _SESSIONS_PAYEES_VUES.pop(payment.id, None)  # deux lectures de suite : le compte repart
            if (issue == "attente" and lecture.get("par_liste") is True and statut in ("held", "pending")
                    and statut_session in _SESSIONS_FINIES and age > RATTRAPAGE_SESSION_EXPIREE):
                # Session terminée chez lomi, mais une transaction retenue ou en attente :
                # jamais fermée sur la foi de la session ; l'opérateur est prévenu chaque jour.
                signalee = _signaler_ligne(
                    s, payment, "session_finie_en_cours", now,
                    "session terminée chez lomi, transaction en cours",
                    f"lomi dit la session « {_lisible(statut_session)} » mais montre une transaction "
                    f"« {_lisible(statut)} ». Rien n'a été fermé ni activé : vérifier dans le tableau de "
                    "bord lomi, puis activer, rembourser ou clore la ligne à la main."
                    + (" Ligne en attente depuis plus de 24 h." if vieille else ""))
            elif tronquee and statut != "held" and (age >= RATTRAPAGE_RECHERCHE_AGE
                                                   or statut_session in _SESSIONS_FINIES):
                # Liste lue en partie : « rien trouvé » n'est pas « rien chez lomi ». Ni fermée ni
                # expirée ; un récapitulatif par jour (jamais par ligne). Le récapitulatif du jour
                # déjà parti sans elle : elle suit le chemin ordinaire (« plus de 24 h »).
                jour = now.date()
                deja = _RECAPITULATIFS.get("recherche_lignes")
                if _RECAPITULATIFS.get("recherche") != jour:
                    _CYCLE["tronquees"].append(payment.id)
                    en_recapitulatif = True
                elif deja and deja[0] == jour and payment.id in deja[1]:
                    en_recapitulatif = True  # déjà dans le récapitulatif du jour
        if not vieille:
            return None  # en attente : rien de plus
        if signalee or en_recapitulatif:
            return "gardes"  # déjà signalée (ou récapitulée) : pas de seconde alerte du jour
        if issue == "indetermine":
            cause = "incomplète"
        elif lecture.get("source") in ("session", "liste_tronquee"):
            cause = f"session « {_lisible(lecture.get('statut_session') or '?')} » sans transaction trouvée"
        else:
            cause = f"statut « {_lisible(statut)} »"
        return _garder(s, payment, cause, now)


def _erreur(candidat, e, now) -> None:
    """Compte, journalise (ERROR une fois par jour, WARNING ensuite) et escalade.

    Alerte directe, une fois par ligne et par jour : conflit d'unicité en base
    (immédiatement), ou `RATTRAPAGE_ERREURS_MAX` erreurs de suite sur une ligne de
    24 h ou plus. Elle ne dépend pas de la transaction annulée : numéros seulement.
    """
    ident, cree, tenant_id = candidat
    jour = now.date()
    n = _ERREURS_CONSECUTIVES.get(ident, 0) + 1
    _ERREURS_CONSECUTIVES[ident] = n
    # LomiError : message sans clé par construction ; ailleurs, le type seul.
    cause = str(e) if isinstance(e, lomi.LomiError) else type(e).__name__
    if _ERREURS_JOURNALISEES.get(ident) != jour:
        _ERREURS_JOURNALISEES[ident] = jour
        logger.error("Rattrapage lomi : paiement %s non traité (%s)", ident, cause)
    else:
        logger.warning("Rattrapage lomi : paiement %s non traité (%s), erreur n°%s de suite",
                       ident, cause, n)
    conflit = isinstance(e, IntegrityError)
    # Quel que soit l'âge de la ligne (I1) : un client qui a payé ne reste pas 24 h sans signal.
    persistante = n >= RATTRAPAGE_ERREURS_MAX
    if not (conflit or persistante) or _ERREURS_SIGNALEES.get(ident) == jour:
        return
    motif = "conflit d'unicité en base" if conflit else f"{n} échecs de suite"
    try:
        alerter(
            "⚠️ <b>Paiement à vérifier : rattrapage lomi impossible</b>\n"
            f"Paiement n°{ident} (établissement n°{tenant_id})\n"
            f"{motif} ({telegram._echapper(cause)}).\n"
            "La ligne reste en attente, rien n'a été appliqué : vérifier dans le tableau de bord lomi.")
    except Exception:
        return  # `alerter` ne lève pas ; par prudence, le jour n'est alors pas noté
    _ERREURS_SIGNALEES[ident] = jour


def _rattraper_un(session_factory, candidat, now, lire) -> "str | None":
    """Une ligne, une session, une transaction. Ne lève jamais."""
    ident = candidat[0]
    s = None
    try:
        s = session_factory()
        cle = _rattraper_ligne(s, ident, now, lire)
        s.commit()
        # Remis à zéro seulement ici : toute erreur après une relecture réussie
        # (traitement, alerte, commit) compte comme les autres et peut escalader.
        _ERREURS_CONSECUTIVES.pop(ident, None)
        if cle == "expire":
            logger.info("Paiement %s expiré par le rattrapage : plus de 24 h sans paiement chez lomi", ident)
            cle = "fermes"
        elif cle == "expire_session_finie":
            logger.info("Paiement %s expiré par le rattrapage : session lomi terminée, ligne de plus de "
                        "24 h sans transaction completed (recherche tronquée ou transaction restée en "
                        "attente)", ident)
            _CYCLE["expirees"].append(ident)  # alerte regroupée, après ce commit
            cle = "fermes"
    except lomi.LomiLimiteError as e:
        # Limite de débit lomi (429) : ni erreur de ligne ni escalade ; l'appelant arrête
        # le cycle et attend le délai demandé par lomi (Retry-After).
        cle = "limite"
        if s is not None:
            _annuler(s)
            _garder_durables(s)
        _LIMITE_DEBIT["jusqu_a"] = now + timedelta(seconds=e.retry_after)
        logger.warning("Rattrapage lomi : %s ; cycle interrompu", e)
    except Exception as e:
        cle = "erreurs"
        if s is not None:
            _annuler(s)
            _garder_durables(s)
        _erreur(candidat, e, now)
    if s is not None:
        # Après le commit ; après un échec, seules les alertes durables restent.
        envoyer_alertes(s)
        _fermer(s)
    return cle


def rattraper(session_factory, now: "datetime | None" = None, limite: int = 20,
              lecteur=None, horloge=None) -> dict:
    """Relit chez lomi les paiements restés `pending` (webhook perdu). Ne lève jamais.

    Lignes lomi en attente depuis au moins 5 minutes, choisies par rotation
    (`_choisir`), `limite` au plus, sans en commencer de nouvelle après
    `RATTRAPAGE_BUDGET` secondes (les autres passent au cycle suivant). Chaque ligne
    a sa propre session et sa propre transaction : une erreur est comptée,
    journalisée, escaladée au besoin, et le cycle continue.
    Issues : `completed` active ; `failed`, `expired`, `refunded`, `anomalie`,
    `deja_inclus` ferment ; le reste laisse la ligne en attente. Au-delà de 24 h,
    une relecture `pending` (ou une ligne sans identifiant lomi) expire ; une
    relecture incomplète ou d'un statut inconnu garde la ligne et prévient
    l'opérateur une fois par jour. Une session expirée sans transaction (ni completed,
    ni held, ni pending : seconde liste lue, liste lue jusqu'au bout) ferme la ligne
    au-delà de 2 h ; une session payée ne la laisse jamais fermer. Une limite de débit
    (429) interrompt le cycle ; persistante, elle prévient l'opérateur une fois par
    jour. `lecteur` remplace `lomi.lire_paiement_verifie` et `horloge` remplace
    `time.monotonic` (tests).
    """
    bilan = {"actives": 0, "fermes": 0, "gardes": 0, "erreurs": 0}
    now = now or datetime.utcnow()
    if not lomi.configure():
        _cles_absentes(session_factory, now)  # échec fermé : jamais de relecture
        return bilan
    lire = lecteur or lomi.lire_paiement_verifie
    pause = _LIMITE_DEBIT.get("jusqu_a")
    if pause is not None and now < pause:
        # Confirmé par le support lomi : au-delà des limites, 429 et Retry-After ; rien
        # n'est relu avant la fin du délai demandé.
        logger.info("Rattrapage lomi : limite de débit, reprise après %s", pause.isoformat(timespec="seconds"))
        # Cycle sauté : l'épisode continue, sauf si aucune de ses lignes n'attend plus.
        en_attente = (_lignes_en_attente(session_factory, _LIMITE_DEBIT["lignes"])
                      if _LIMITE_DEBIT.get("lignes") else None)
        if en_attente is not None and not en_attente:  # base injoignable (None) : rien ne change
            _fin_limite()
        else:
            _cycle_limite(session_factory, now)
        return bilan
    horloge = horloge or time.monotonic
    debut = horloge()
    choix, eligibles, total = [], 0, 0
    _CYCLE["tronquees"], _CYCLE["expirees"], _CYCLE["lectures_ok"], _CYCLE["ligne_429"] = [], [], set(), None
    candidats = None
    try:
        _autres_environnements(session_factory)
    except Exception as e:
        logger.error("Rattrapage lomi : lecture des paiements d'un autre environnement impossible (%s)",
                     type(e).__name__)
    try:
        candidats, total = _candidats(session_factory, now, limite)
        _oublier({c[0] for c in candidats})
        eligibles = sum(1 for c in candidats if _eligible(c, now))
        choix = _choisir(candidats, now, limite)
    except Exception as e:
        bilan["erreurs"] += 1
        logger.error("Rattrapage lomi : lecture des paiements en attente impossible (%s)",
                     type(e).__name__)
    budget_atteint = limite_atteinte = False
    for rang, candidat in enumerate(choix):
        if horloge() - debut >= RATTRAPAGE_BUDGET:
            logger.warning("Rattrapage lomi : budget de %d s atteint, %d paiement(s) reporté(s) "
                           "au cycle suivant", RATTRAPAGE_BUDGET, len(choix) - rang)
            budget_atteint = True
            break
        cle = _rattraper_un(session_factory, candidat, now, lire)
        _DERNIERS_ESSAIS[candidat[0]] = now
        if cle == "limite":
            bilan["erreurs"] += 1
            limite_atteinte = True
            _CYCLE["ligne_429"] = candidat[0]
            logger.warning("Rattrapage lomi : limite de débit atteinte, %d paiement(s) reporté(s) "
                           "après le délai demandé par lomi", len(choix) - rang - 1)
            break
        if cle:
            bilan[cle] += 1
    _suivre_limite(session_factory, now, candidats if candidats is not None else None)
    _recapituler(now, max(limite, 0), eligibles, total, budget_atteint)
    if bilan["actives"] or bilan["fermes"]:
        logger.info("Rattrapage lomi : %s", bilan)
    return bilan


RATTRAPAGE_LIMITE_DUREE = timedelta(hours=1)  # suspension par 429 : alerte au-delà
RATTRAPAGE_LIMITE_CYCLES = 15                 # ... ou après tant de cycles interrompus de suite


def _fin_limite() -> None:
    """Fin de l'épisode de 429 : date du premier, cycles, lignes. Le jour de la dernière
    alerte est gardé (une alerte par jour au plus, épisodes compris) ; la pause demandée
    par lomi (`jusqu_a`) aussi."""
    for cle in ("depuis", "cycles", "lignes"):
        _LIMITE_DEBIT.pop(cle, None)


def _lignes_en_attente(session_factory, ids) -> "set | None":
    """Parmi `ids`, les lignes lomi encore `pending` ; None si la base ne répond pas."""
    if not ids:
        return set()
    P = models.Payment
    try:
        s = session_factory()
        try:
            return {r[0] for r in s.query(P.id).filter(P.id.in_(list(ids)), P.provider == "lomi",
                                                         P.status == "pending").all()}
        finally:
            _fermer(s)
    except Exception as e:
        logger.error("Rattrapage lomi : lecture des lignes du 429 impossible (%s)", type(e).__name__)
        return None


def _suivre_limite(session_factory, now, candidats) -> None:
    """Épisode de 429, en fin de cycle. Il est lié aux lignes qui ont reçu un 429
    (`_LIMITE_DEBIT["lignes"]`) et finit quand l'une d'elles se relit sans 429, ou quand
    aucune n'est plus une ligne lomi en attente (close par le webhook, expirée...). Une
    lecture réussie d'une AUTRE ligne n'y met pas fin (les limites de lomi valent par
    point d'accès). Un nouveau 429 ajoute sa ligne. Une erreur autre qu'un 429 ne
    compte pas. Ne lève jamais."""
    try:
        lignes = set(_LIMITE_DEBIT.get("lignes", ()))
        if lignes and lignes & _CYCLE["lectures_ok"]:
            _fin_limite()  # une ligne du 429 répond de nouveau
            lignes = set()
        nouvelle = _CYCLE["ligne_429"]
        if nouvelle is not None:
            lignes.add(nouvelle)
            _LIMITE_DEBIT["lignes"] = lignes
        if not lignes:
            _fin_limite()
            return
        if candidats is not None and not lignes & {c[0] for c in candidats}:
            _fin_limite()  # plus aucune ligne de l'épisode en attente : rien n'est suspendu
            return
        # Interrompu par un 429 : un cycle de plus ; sinon (rien de dû, ou seulement
        # d'autres lignes relues) : la durée seule est réévaluée.
        _cycle_limite(session_factory, now, compter=nouvelle is not None)
    except Exception as e:
        logger.error("Rattrapage lomi : suivi de la limite de débit impossible (%s)", type(e).__name__)


def _cycle_limite(session_factory, now, compter: bool = True) -> None:
    """Un cycle de plus interrompu (ou sauté) par la limite de débit lomi (`compter`),
    ou un cycle sans 429 pendant l'épisode (durée seulement réévaluée). Les 429 ne
    comptent jamais par ligne ; une suspension longue (1 h d'horloge depuis le premier
    429, ou 15 cycles interrompus de suite) prévient l'opérateur, une fois par jour.
    La fin de l'épisode est décidée par `_suivre_limite`. Ne lève jamais."""
    try:
        depuis = _LIMITE_DEBIT.setdefault("depuis", now)
        if compter:
            _LIMITE_DEBIT["cycles"] = _LIMITE_DEBIT.get("cycles", 0) + 1
        longue = (now - depuis >= RATTRAPAGE_LIMITE_DUREE
                  or _LIMITE_DEBIT.get("cycles", 0) >= RATTRAPAGE_LIMITE_CYCLES)
        if not longue or _LIMITE_DEBIT.get("alerte") == now.date():
            return
        _LIMITE_DEBIT["alerte"] = now.date()
        P = models.Payment
        touchees = _lignes_en_attente(session_factory, _LIMITE_DEBIT.get("lignes", ()))
        n_touchees = "?" if touchees is None else len(touchees)
        n = "?"
        try:
            s = session_factory()
            try:
                n = s.query(P.id).filter(P.provider == "lomi", P.status == "pending",
                                         P.environnement == lomi.environnement()).count()
            finally:
                _fermer(s)
        except Exception as e:
            logger.error("Rattrapage lomi : comptage des paiements en attente impossible (%s)", type(e).__name__)
        # Suspension commencée un autre jour : la date aussi.
        quand = (depuis.strftime("%H:%M") if depuis.date() == now.date()
                 else depuis.strftime("le %d/%m à %H:%M"))
        logger.error("Rattrapage lomi : limite de débit lomi persistante depuis %s (%d cycle(s))",
                     quand, _LIMITE_DEBIT.get("cycles", 0))
        alerter("⚠️ <b>Facturation lomi : limite de débit lomi persistante</b>\n"
                f"Lectures suspendues depuis {quand} (UTC) : {n_touchees} paiement(s) en attente "
                f"reçoivent un 429 à chaque relecture ({n} paiement(s) lomi en attente au total). "
                "Les webhooks répondent 500 et seront rejoués. "
                "Chercher qui consomme la clé lomi (autre script, boucle) ; voir « Dépannage ».")
    except Exception as e:
        logger.error("Rattrapage lomi : suivi de la limite de débit impossible (%s)", type(e).__name__)


def _numeros(idents: list, n: int = 10) -> str:
    """« n°1, n°2… (et N autre(s)) » : 10 numéros au plus."""
    texte = ", ".join(f"n°{i}" for i in idents[:n])
    return texte + (f" (et {len(idents) - n} autre(s))" if len(idents) > n else "")


def _recapituler(now, limite: int, eligibles: int, total: int, budget_atteint: bool) -> None:
    """Alertes regroupées d'un cycle, envoyées après tous ses commits. Ne lève jamais.

    - lignes de session lomi terminée expirées à 24 h ou plus (recherche tronquée, ou
      transaction restée en attente) :
      une alerte par cycle qui en a expiré (chaque ligne n'expire qu'une fois) ;
    - recherches incomplètes : un récapitulatif par jour au plus (nombre + 10 numéros) ;
    - saturation (plus de lignes à relire qu'un cycle n'en sert) : une alerte par jour au plus.
    """
    try:
        jour = now.date()
        expirees = list(_CYCLE["expirees"])
        if expirees:
            alerter("⚠️ <b>Paiement lomi : ligne(s) expirée(s), session lomi terminée</b>\n"
                    f"{len(expirees)} paiement(s) : {_numeros(expirees)}.\n"
                    "lomi dit la session expirée, échouée ou annulée, la ligne a plus de 24 h et aucune "
                    "transaction completed n'a été vue (liste lue en partie, ou transaction restée en "
                    "attente). Rien n'a été activé. Si un client a malgré tout payé : vérifier dans le "
                    "tableau de bord lomi, puis activer à la main.")
        tronquees = list(dict.fromkeys(_CYCLE["tronquees"]))
        if tronquees and _RECAPITULATIFS.get("recherche") != jour:
            _RECAPITULATIFS["recherche"] = jour
            # Lignes de ce récapitulatif : pas de seconde alerte du jour pour elles ; une
            # ligne tronquée plus tard dans la journée suit le chemin ordinaire.
            _RECAPITULATIFS["recherche_lignes"] = (jour, set(tronquees))
            alerter("⚠️ <b>Paiement lomi : recherche incomplète</b>\n"
                    f"{len(tronquees)} ligne(s) relue(s) sans transaction concluante, la liste des "
                    f"transactions lomi n'ayant été lue qu'en partie ({lomi.LISTE_PAGES_MAX} pages) : "
                    f"{_numeros(tronquees)}.\n"
                    "Rien n'a été fermé ni activé ; ces lignes restent relues. Un récapitulatif par "
                    "jour. Voir « Recherche tronquée » (section « Formats confirmés sur le sandbox ») "
                    "dans le runbook.")
        if ((eligibles > limite or budget_atteint or total > RATTRAPAGE_CANDIDATS_MAX)
                and _RECAPITULATIFS.get("sature") != jour):
            _RECAPITULATIFS["sature"] = jour
            alerter("⚠️ <b>Rattrapage lomi saturé</b>\n"
                    f"{eligibles} ligne(s) à relire ce cycle-ci, {limite} au plus par cycle"
                    + (" (budget de temps atteint)" if budget_atteint else "")
                    + (f" ; {total} paiement(s) lomi en attente, plus que les {RATTRAPAGE_CANDIDATS_MAX} "
                       "lus par cycle" if total > RATTRAPAGE_CANDIDATS_MAX else "")
                    + ".\nLes lignes jamais relues passent d'abord, puis les plus anciennement relues : "
                    "toutes le sont, plus lentement. Une alerte par jour : vérifier pourquoi tant de "
                    "paiements restent en attente.")
    except Exception as e:
        logger.error("Rattrapage lomi : récapitulatif impossible (%s)", type(e).__name__)
