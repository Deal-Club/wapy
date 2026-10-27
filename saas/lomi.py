"""Client lomi (paiements mobiles et carte, XOF).

Module purement HTTP / crypto : aucun accès base de données.

- create_checkout : crée une session de paiement et renvoie l'URL à ouvrir.
- lire_paiement_verifie : relecture qui fait foi (la TRANSACTION décide), utilisée
  par le webhook et le rattrapage.
- lire_paiement : relecture brute d'une transaction ou d'une session (tests, diagnostic).
- verifier_signature / recent : validation des webhooks (HMAC-SHA256 du corps brut).
- extraire_identifiants : lecture tolérante de l'enveloppe d'un webhook.

Les clés viennent uniquement de l'environnement et ne sont jamais journalisées
ni placées dans un message d'exception.
"""
import hashlib
import hmac
import math
import os
import re
from datetime import datetime, timedelta, timezone

import requests

SANDBOX_BASE = "https://sandbox.api.lomi.africa"
# Confirmé par le support lomi (27/10/2026) : adresse live, et préfixes des clés
# secrètes (`lomi_sk_` en live, `lomi_sk_test_` en test). La CLÉ choisit
# l'environnement : la même adresse avec une clé de test, c'est le test.
LIVE_BASE = "https://api.lomi.africa"
PREFIXE_CLE = "lomi_sk_"
PREFIXE_CLE_TEST = "lomi_sk_test_"
TIMEOUT_CREATION = (3, 10)
TIMEOUT_LECTURE = (1, 2)
# Confirmé par le support lomi : au-delà des limites (6000 requêtes / 15 min par clé et
# par point d'accès ; 120 créations de paiement / min), HTTP 429 et `Retry-After`.
RETRY_AFTER_DEFAUT = 60
RETRY_AFTER_MAX = 300


class LomiError(Exception):
    """Erreur lomi (réseau, HTTP ou forme inattendue). Jamais de clé dans le message."""


class LomiLimiteError(LomiError):
    """HTTP 429 : limite de débit lomi atteinte. `retry_after` : secondes à attendre
    (en-tête `Retry-After`, lu prudemment : 1 à RETRY_AFTER_MAX, défaut RETRY_AFTER_DEFAUT)."""

    def __init__(self, retry_after: int = RETRY_AFTER_DEFAUT):
        self.retry_after = retry_after
        super().__init__(f"limite de débit lomi (429), réessayer dans {retry_after} s")


def _retry_after(reponse) -> int:
    """Secondes de l'en-tête `Retry-After` (entier seulement ; une date ou une valeur
    illisible donnent le défaut), bornées à [1, RETRY_AFTER_MAX]. Ne lève jamais."""
    try:
        en_tetes = getattr(reponse, "headers", None) or {}
        brut = None
        for cle, valeur in dict(en_tetes).items():
            if isinstance(cle, str) and cle.lower() == "retry-after":
                brut = valeur
        brut = brut.strip() if isinstance(brut, str) else ""
        if not brut.isascii() or not brut.isdigit():
            return RETRY_AFTER_DEFAUT
        return min(max(int(brut), 1), RETRY_AFTER_MAX)
    except Exception:
        return RETRY_AFTER_DEFAUT


def _verifier_statut(reponse) -> None:
    """LomiLimiteError sur 429, LomiError sur tout autre statut hors 2xx."""
    if reponse.status_code == 429:
        raise LomiLimiteError(_retry_after(reponse))
    if not (200 <= reponse.status_code < 300):
        raise LomiError(f"lomi a répondu HTTP {reponse.status_code}")


_ID_SUR = re.compile(r"^[A-Za-z0-9_-]+$")


def _env(nom: str) -> str:
    """Variable d'environnement sans espaces ; vide ou blanche = absente."""
    return (os.environ.get(nom) or "").strip()


def _mode() -> str:
    return _env("LOMI_ENV").lower() or "sandbox"


def environnement() -> str:
    """Environnement lomi courant (`LOMI_ENV`, « sandbox » par défaut), en minuscules.
    Noté sur chaque paiement lomi : seul ce même environnement peut le conclure."""
    return _mode()


_ENVIRONNEMENTS = {"sandbox": "sandbox", "test": "sandbox", "production": "live", "live": "live"}


def environnement_annonce(enveloppe) -> tuple:
    """(brut, normalisé) de `lomi_environment` dans une enveloppe de webhook.

    Normalisé : « sandbox », « live », ou « » (absent ou valeur inconnue : rien
    n'est deviné). Le brut est borné à 20 caractères. Ne lève jamais."""
    # Confirmé sur le sandbox (27/10/2026) : ce champ n'est PAS fiable (« production »
    # pour une transaction de test). Journal seulement : la vérité est `environment`
    # de la transaction relue (voir `_transaction`).
    brut = enveloppe.get("lomi_environment") if isinstance(enveloppe, dict) else None
    if not isinstance(brut, str) or not brut.strip():
        return "", ""
    brut = brut.strip()[:20]
    return brut, _ENVIRONNEMENTS.get(brut.lower(), "")


def _cle() -> str:
    return _env("LOMI_SECRET_KEY")


def webhook_secret() -> str:
    """Secret de signature des webhooks, lu comme `configure()` (sans espaces)."""
    return _env("LOMI_WEBHOOK_SECRET")


def configure() -> bool:
    """Vrai si les secrets sont présents et le mode cohérent avec la clé."""
    cle = _cle()
    if not cle or not webhook_secret():
        return False
    mode = _mode()
    est_test = cle.startswith(PREFIXE_CLE_TEST)
    if mode == "sandbox":
        return est_test
    if mode == "live":
        return cle.startswith(PREFIXE_CLE) and not est_test and base_url().startswith("https://")
    return False


def base_url() -> str:
    """Live : `LOMI_API_BASE` (https seulement, vérifié par `configure`), à défaut
    l'adresse live confirmée par le support. Sandbox : toujours SANDBOX_BASE."""
    if _mode() == "live":
        return (_env("LOMI_API_BASE") or LIVE_BASE).rstrip("/")
    return SANDBOX_BASE


def _en_tetes() -> dict:
    return {"X-API-KEY": _cle(), "Content-Type": "application/json"}


def create_checkout(amount: int, titre: str, ref: str, success_url: str,
                    cancel_url: str, email: str = "") -> dict:
    """Crée une session de paiement. Une seule tentative, pas de retry."""
    if not configure():
        raise LomiError("lomi non configuré")
    if type(amount) is not int or amount <= 0:
        raise LomiError("montant invalide")
    corps = {
        "amount": amount,
        "currency_code": "XOF",
        "success_url": success_url,
        "cancel_url": cancel_url,
        "title": titre,
        "metadata": {"wapy_ref": ref},
    }
    if email:
        corps["customer_email"] = email
    try:
        r = requests.post(f"{base_url()}/checkout-sessions", headers=_en_tetes(),
                          json=corps, timeout=TIMEOUT_CREATION,
                          allow_redirects=False)
    except requests.RequestException as e:
        raise LomiError(f"lomi injoignable ({type(e).__name__})") from None
    _verifier_statut(r)
    try:
        d = r.json()
    except ValueError:
        raise LomiError("réponse lomi illisible") from None
    # Confirmé sur le sandbox (27/10/2026) : l'identifiant est `checkout_session_id`
    # (la documentation dit `id`, gardé en repli).
    sid = d.get("checkout_session_id") or d.get("id") if isinstance(d, dict) else None
    if not sid or not d.get("checkout_url"):
        raise LomiError("réponse lomi inattendue")
    return {"session_id": str(sid), "url": str(d["checkout_url"]),
            "expires_at": d.get("expires_at") or ""}


# Confirmé sur le sandbox (27/10/2026) : « completed » (session et transaction).
# À confirmer : les autres valeurs. Fail closed : seul « completed » est un succès,
# tout le reste inconnu est « inconnu ».
_STATUTS = {
    "completed": "completed",
    "held": "held",
    "open": "pending", "pending": "pending", "processing": "pending",
    "failed": "failed", "cancelled": "failed", "canceled": "failed",
    "expired": "expired",
    "refunded": "refunded",
}


def _statut(brut) -> str:
    if not isinstance(brut, str):
        return "inconnu"
    return _STATUTS.get(brut.strip().lower(), "inconnu")


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _txt(v) -> str:
    return v if isinstance(v, str) else (str(v) if isinstance(v, int) and not isinstance(v, bool) else "")


def _deballer(obj) -> dict:
    """Retourne l'objet utile, en traversant d'éventuels enveloppes data / data.object."""
    obj = _dict(obj)
    data = obj.get("data")
    if isinstance(data, dict):
        interne = data.get("object")
        return _dict(interne) if isinstance(interne, dict) else data
    return obj


def _ref(*objets) -> str:
    for o in objets:
        meta = _dict(_dict(o).get("metadata"))
        ref = meta.get("wapy_ref")
        if isinstance(ref, str) and ref:
            return ref
    return ""


_MONTANT_TEXTE = re.compile(r"^([0-9]+)(?:\.0+)?$")


def _entier(v) -> int:
    """Montant entier strictement positif, 0 (absent) pour tout le reste.

    Accepte 28900, "28900", "28900.00", 28900.0. Refuse les booléens, les
    décimales non entières, les négatifs et le reste : la relecture est alors
    « indéterminée », jamais conforme."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return v if v > 0 else 0
    if isinstance(v, float):
        return int(v) if v.is_integer() and v > 0 else 0  # nan, inf : is_integer() faux
    if isinstance(v, str):
        m = _MONTANT_TEXTE.match(v.strip())
        if m:
            n = int(m.group(1))
            return n if n > 0 else 0
    return 0


def identifiant_sur(v) -> bool:
    """Identifiant lomi utilisable tel quel (chemin d'URL, colonne de 120 caractères)."""
    return isinstance(v, str) and 0 < len(v) <= 120 and bool(_ID_SUR.fullmatch(v))  # « $ » tolère un \n final


def lire_paiement(session_id: str = "", tx_id: str = "") -> dict:
    """Relit une transaction (prioritaire) ou une session de paiement chez lomi.

    Lecture BRUTE de diagnostic, sur les formats supposés avant le sandbox : aucun
    chemin de décision ne s'en sert (le webhook et le rattrapage passent par
    `lire_paiement_verifie`)."""
    if not configure():
        raise LomiError("lomi non configuré")
    for ident in (tx_id, session_id):
        if ident and not (isinstance(ident, str) and _ID_SUR.match(ident)):
            raise LomiError("identifiant de paiement invalide")
    if tx_id:
        chemin = f"/transactions/{tx_id}"
    elif session_id:
        chemin = f"/checkout-sessions/{session_id}"
    else:
        raise LomiError("identifiant de paiement manquant")
    try:
        r = requests.get(f"{base_url()}{chemin}", headers=_en_tetes(),
                         timeout=TIMEOUT_LECTURE, allow_redirects=False)
    except requests.RequestException as e:
        raise LomiError(f"lomi injoignable ({type(e).__name__})") from None
    _verifier_statut(r)
    try:
        brut = r.json()
    except ValueError:
        raise LomiError("réponse lomi illisible") from None
    if not isinstance(brut, dict):
        raise LomiError("réponse lomi inattendue")
    o = _deballer(brut)
    id_objet = _txt(o.get("id"))
    tx = _txt(o.get("transaction_id")) or (id_objet if tx_id else "") or tx_id
    sess = _txt(o.get("checkout_session_id")) or (id_objet if not tx_id else "") or session_id
    statut = o.get("transaction_status", o.get("status"))
    montant = o.get("gross_amount", o.get("amount"))
    return {
        "statut": _statut(statut),
        "montant": _entier(montant),
        "devise": _txt(o.get("currency_code")),
        "ref": _ref(o, brut),
        "tx_id": tx,
        "session_id": sess,
    }


def _get(chemin: str, params: "dict | None" = None) -> dict:
    """GET authentifié, réponse JSON brute (un objet, sinon LomiError)."""
    try:
        r = requests.get(f"{base_url()}{chemin}", headers=_en_tetes(), params=params,
                         timeout=TIMEOUT_LECTURE, allow_redirects=False)
    except requests.RequestException as e:
        raise LomiError(f"lomi injoignable ({type(e).__name__})") from None
    _verifier_statut(r)
    try:
        brut = r.json()
    except ValueError:
        raise LomiError("réponse lomi illisible") from None
    if not isinstance(brut, dict):
        raise LomiError("réponse lomi inattendue")
    return brut


_NOMBRE_TEXTE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")


def _nombre(v) -> float:
    """Montant strictement positif et fini (flottant), 0 (absent) pour tout le reste.

    Accepte 9900.02, 9900, "9900.02". Refuse les booléens, les négatifs, nan, inf,
    la notation exponentielle et le reste : la relecture est alors « indéterminée »."""
    if isinstance(v, bool):
        return 0
    try:
        if isinstance(v, (int, float)):
            x = float(v)  # un entier JSON géant lève OverflowError : absent
        elif isinstance(v, str) and _NOMBRE_TEXTE.match(v.strip()):
            x = float(v.strip())
        else:
            return 0
    except (ValueError, OverflowError, TypeError):
        return 0
    return x if math.isfinite(x) and x > 0 else 0


def _rembourse(v):
    """Montant remboursé d'une transaction : 0 si absent, nul ou vide ; le nombre s'il
    est lisible et positif ; None (illisible : rien n'est conclu) pour tout le reste."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return 0
    if isinstance(v, bool):
        return None
    try:
        if isinstance(v, (int, float)):
            x = float(v)
        elif isinstance(v, str) and _NOMBRE_TEXTE.match(v.strip()):
            x = float(v.strip())
        else:
            return None
    except (ValueError, OverflowError, TypeError):
        return None
    if not math.isfinite(x) or x < 0:
        return None
    return int(x) if x.is_integer() else x


def _est_paiement(o: dict) -> bool:
    """Confirmé sur le sandbox (27/10/2026) : notre encaissement est de type « payment ».
    Type absent : toléré ; tout autre type (remboursement, versement...) : pas un paiement."""
    genre = o.get("transaction_type")
    return genre is None or (isinstance(genre, str) and genre.strip().lower() == "payment")


def _arrondi(x: float) -> int:
    """Entier le plus proche (0,5 vers le haut), 0 si absent."""
    return int(math.floor(x + 0.5)) if x else 0


def _transaction(o: dict, tx_demande: str = "") -> dict:
    """Normalise une transaction lomi (GET /transactions/{id} ou entrée de la liste).

    Confirmé sur le sandbox (27/10/2026) : `status`, `currency_code`, `transaction_id`,
    `environment` (« test » en sandbox) ; la session est `metadata.checkoutSessionId` ;
    la transaction ne porte PAS `wapy_ref` ni `amount` ; `net_amount` (9 900.02) est
    ce que Wapy reçoit, notre prix à l'arrondi près ; `gross_amount` (10 359) ce que
    le client a payé, frais lomi inclus.
    """
    meta = _dict(o.get("metadata"))
    # `amount` en repli seulement, si `net_amount` est absent (jamais vu sur le sandbox).
    net = _nombre(o["net_amount"] if "net_amount" in o else o.get("amount"))
    brut = _nombre(o.get("gross_amount"))
    env = o.get("environment")
    ref = meta.get("wapy_ref")
    return {
        # `transaction_status` : nom de la documentation, gardé en repli.
        "statut": _statut(o["status"] if "status" in o else o.get("transaction_status")),
        "montant": _arrondi(net),
        "montant_net": net,
        "montant_brut": int(brut) if brut and brut.is_integer() else brut,
        "devise": _txt(o.get("currency_code")),
        "ref": ref if isinstance(ref, str) else "",
        "tx_id": _txt(o.get("transaction_id")) or tx_demande,
        # Session portée par la transaction, jamais l'argument de l'appelant.
        "session_id": _txt(meta.get("checkoutSessionId")) or _txt(o.get("checkout_session_id")),
        "environnement": env.strip().lower() if isinstance(env, str) else "",
        # Confirmé sur le sandbox : `refunded_amount` (0). > 0 : décision manuelle.
        "montant_rembourse": _rembourse(o.get("refunded_amount")),
    }


LISTE_LIMITE = 50     # transactions par page de GET /transactions
# Pages lues au plus pour retrouver la transaction d'une session ; au-delà, la recherche
# est tronquée. Confirmé sur le sandbox (27/10/2026) : liste des plus récentes aux plus
# anciennes (created_at décroissant). Avec un `startDate` seul, une ligne plus ancienne
# qu'environ 150 paiements completed est donc toujours tronquée (un `endDate` pourra
# être ajouté une fois la durée de vie des sessions vérifiée).
LISTE_PAGES_MAX = 3
# Priorité quand une session a plusieurs transactions : la plus avancée l'emporte.
_PRIORITE = {"completed": 0, "held": 1, "pending": 2}


def _rang(tx: dict) -> int:
    return _PRIORITE.get(tx["statut"], len(_PRIORITE))


def _plus_restrictive(a: dict, b: dict) -> dict:
    """Deux copies d'une même transaction au même rang : la plus restrictive (échec
    fermé). Remboursement illisible > remboursement plus élevé > l'autre."""
    def poids(tx):
        r = tx.get("montant_rembourse")
        return float("inf") if r is None else r
    return b if poids(b) > poids(a) else a


# Marge sur les horloges (Wapy, lomi) pour arrêter la pagination : une entrée n'est
# « avant la ligne » que si elle la précède de plus d'une heure.
MARGE_HORLOGE = timedelta(hours=1)


def _utc_naif(d) -> "datetime | None":
    """Date en UTC sans fuseau (comme en base) : sans fuseau, elle est supposée UTC ;
    avec, convertie en UTC. None pour tout ce qui n'est pas une date. Ne lève jamais."""
    if not isinstance(d, datetime):
        return None
    try:
        return d.astimezone(timezone.utc).replace(tzinfo=None) if d.tzinfo is not None else d
    except (ValueError, OverflowError):
        return None


def _date_utc(v) -> "datetime | None":
    """Date ISO-8601 d'une entrée lomi, en UTC sans fuseau (comme en base) ; None si illisible."""
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        d = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _utc_naif(d)


def _avant(brute: dict, seuil: "datetime | None") -> bool:
    """L'entrée est datée d'avant `seuil`. Isolé : un doute (date absente, illisible,
    comparaison impossible) répond faux, c'est-à-dire « on continue de paginer » ;
    il ne fait jamais perdre l'entrée elle-même."""
    if seuil is None:
        return False
    try:
        cree = _date_utc(brute.get("created_at"))
        return cree is not None and cree < seuil
    except Exception:
        return False


def _transactions_de_session(session_id: str, depuis: "datetime | None" = None,
                             filtres: "dict | None" = None, par_id: "dict | None" = None,
                             wapy_ref: str = "") -> tuple:
    """(transactions normalisées de la session, recherche tronquée, completed sans
    identifiant), lues dans GET /transactions.

    Confirmé sur le sandbox (27/10/2026) : la session ne donne pas sa transaction et
    la liste ignore les filtres de session (`checkout_session_id`, `checkoutSessionId`,
    `session_id`) : elle est filtrée ICI. Une entrée est celle de la ligne si
    `metadata.checkoutSessionId` est notre session (paiement MTN) OU si
    `metadata.wapy_ref` est notre référence (paiement par carte, confirmé sur le
    sandbox : notre référence et aucune session) ; une référence vide ne correspond
    jamais. Un identifiant de transaction hors format n'est jamais gardé (il servirait
    de chemin d'URL à la relecture) : l'entrée compte comme « sans identifiant ».
    Dédoublonnées par `transaction_id` (une page rendue deux fois, un curseur ignoré
    ou tournant ne font jamais un « double paiement ») ; une même transaction vue deux
    fois garde son état le plus avancé, et à rang égal la copie la plus restrictive.
    Une entrée sans identifiant n'est jamais choisie ; si elle se dit `completed`, le
    troisième élément le signale (un échec lu ne fermera alors rien).
    Tronquée : la liste annonçait une suite (`has_more`) qui n'a pas été lue (pages
    épuisées, curseur absent ou répété) ; « rien trouvé » n'y vaut pas « rien chez lomi ».
    `depuis` (création de la ligne) : une entrée datée (`created_at`) de plus d'une
    heure avant elle arrête la pagination après sa page, la recherche est alors
    complète (les pages suivantes sont plus anciennes encore : ordre confirmé sur le
    sandbox) ; sans date lisible, la pagination continue (bornée à LISTE_PAGES_MAX).
    Liste illisible : LomiError. Une entrée étrange est ignorée, jamais fatale.

    Confirmé par le support lomi (27/10/2026) : seuls les filtres `provider`, `status`,
    `type`, `currency`, `paymentMethod`, `startDate`, `endDate` existent. `filtres` est
    envoyé tel quel, mais rien n'en dépend : type, statut et session sont revérifiés
    ici (un filtre ignoré ne change que le nombre d'entrées lues). `par_id` : résultats
    déjà réunis (une seconde requête s'y ajoute, dédoublonnée).
    """
    par_id = {} if par_id is None else par_id
    curseur, vus, completed_sans_id = None, set(), False
    depuis = _utc_naif(depuis)
    seuil = depuis - MARGE_HORLOGE if depuis is not None else None
    for _page in range(LISTE_PAGES_MAX):
        params = {"limit": LISTE_LIMITE, **(filtres or {})}
        if curseur is not None:
            # Confirmé sur le sandbox (27/10/2026) : `cursor=<next_cursor>` (pages
            # distinctes, `has_more` faux à la dernière). Une page rendue deux fois
            # resterait dédoublonnée, 3 pages au plus.
            params["cursor"] = curseur
        page = _get("/transactions", params)
        donnees = page.get("data")
        if not isinstance(donnees, list):
            raise LomiError("liste de transactions lomi inattendue")
        avant_la_ligne = False
        for brute in donnees:
            brute = _dict(brute)
            avant_la_ligne = avant_la_ligne or _avant(brute, seuil)
            try:
                # Une autre écriture de la même session (un remboursement, par exemple)
                # n'est jamais prise pour le paiement.
                if not _est_paiement(brute):
                    continue
                tx = _transaction(brute)
                par_session = bool(session_id) and tx["session_id"] == session_id
                par_ref = bool(wapy_ref) and tx["ref"] == wapy_ref
                if not (par_session or par_ref):
                    continue
                if not identifiant_sur(tx["tx_id"]):
                    completed_sans_id = completed_sans_id or tx["statut"] == "completed"
                    continue
                deja = par_id.get(tx["tx_id"])
                if deja is None or _rang(tx) < _rang(deja):
                    par_id[tx["tx_id"]] = tx
                elif _rang(tx) == _rang(deja):
                    par_id[tx["tx_id"]] = _plus_restrictive(deja, tx)
            except Exception:
                continue  # une entrée étrange ne casse jamais la lecture de la liste
        if page.get("has_more") is not True or avant_la_ligne:
            return list(par_id.values()), False, completed_sans_id
        suivant = _txt(page.get("next_cursor"))
        if not suivant or suivant in vus:
            return list(par_id.values()), True, completed_sans_id
        vus.add(suivant)
        curseur = suivant
    return list(par_id.values()), True, completed_sans_id


def _transaction_par_id(tx_id: str) -> "dict | None":
    """GET /transactions/{tx_id}, normalisée. La transaction rendue doit être celle
    demandée (sinon LomiError) ; pas un paiement (`transaction_type`) : None.
    Confirmé sur le sandbox (27/10/2026) : seule cette lecture porte `environment`
    (NULL dans la liste), toutes les métadonnées et `refunded_amount`."""
    o = _deballer(_get(f"/transactions/{tx_id}"))
    lu = _txt(o.get("transaction_id"))
    if lu and lu != tx_id:
        # Jamais une autre transaction que celle demandée (ni décidée ni notée).
        raise LomiError("lomi a rendu une autre transaction que celle demandée")
    if not _est_paiement(o):
        return None  # pas un paiement : rien à conclure ni à noter
    return _transaction(o, tx_id)


def lire_paiement_verifie(session_id: str = "", tx_id: str = "", depuis: "datetime | None" = None,
                          avec_echecs: bool = False, wapy_ref: str = "") -> dict:
    """Relecture qui fait foi : la décision vient TOUJOURS de la transaction.

    Sur une session, montant, devise et référence ne sont que l'écho de NOTRE
    demande, et un paiement retenu (held) ou remboursé n'y paraît pas. Donc :
    `tx_id` connu -> `/transactions/{tx_id}` ; sinon la session est lue (elle doit
    exister ; sa `metadata.wapy_ref` est rendue dans `ref_session`), puis sa
    transaction est cherchée dans la liste des transactions (priorité completed >
    held > pending > autres). Aucune transaction : `statut` « inconnu » (jamais
    completed sur la foi de la session), `source` « session », ou « liste_tronquee »
    si la liste n'a pas pu être lue jusqu'au bout. Deux transactions `completed`
    DISTINCTES : `statut` « inconnu », `ambigu` vrai, aucune n'est choisie.

    Retour : statut, montant (net arrondi), montant_net (exact), montant_brut,
    montant_rembourse (None : illisible), devise, ref (metadata.wapy_ref de la
    transaction, "" : lomi ne l'y met pas), session_id (portée par la transaction,
    jamais l'argument), tx_id, environnement (de la transaction), statut_session,
    ref_session, source, ambigu, par_liste (transaction trouvée dans la liste),
    tronquee (recherche incomplète), completed_sans_id (une entrée `completed` sans
    identifiant pour la session). `depuis` : création de la ligne (`startDate` de la
    liste et arrêt anticipé de la pagination, voir `_transactions_de_session`).
    `avec_echecs` (ligne de plus de 2 h) : sans transaction completed, la liste est
    relue sans filtre de statut (held, pending, failed). `wapy_ref` (notre référence) :
    une entrée de la liste qui la porte est aussi celle de la ligne (paiement par
    carte). La transaction trouvée dans la liste est RELUE par identifiant : c'est
    cette relecture qui est normalisée et qui décide (la liste ne sert qu'à trouver
    l'identifiant). Une limite de débit (429) lève LomiLimiteError, toute autre erreur
    de lecture LomiError.
    """
    if not configure():
        raise LomiError("lomi non configuré")
    for ident in (tx_id, session_id):
        if ident and not identifiant_sur(ident):
            raise LomiError("identifiant de paiement invalide")
    if not tx_id and not session_id:
        raise LomiError("identifiant de paiement manquant")
    vide = {"statut": "inconnu", "montant": 0, "montant_net": 0, "montant_brut": 0, "montant_rembourse": 0,
            "devise": "", "ref": "", "tx_id": "", "session_id": "", "environnement": "", "statut_session": "",
            "ref_session": "", "source": "session", "ambigu": False, "par_liste": False, "tronquee": False,
            "completed_sans_id": False}
    if tx_id:
        # Confirmé sur le sandbox (27/10/2026) : GET /transactions/{transaction_id}.
        relue = _transaction_par_id(tx_id)
        return dict(vide, source="transaction") if relue is None else dict(vide, **relue, source="transaction")
    # Confirmé sur le sandbox (27/10/2026) : GET /checkout-sessions/{checkout_session_id},
    # `status` et notre `metadata.wapy_ref` ; aucun identifiant de transaction.
    session = _deballer(_get(f"/checkout-sessions/{session_id}"))
    statut_session = _statut(session.get("status"))
    vide.update(statut_session=statut_session, ref_session=_ref(session))
    # Confirmé par le support lomi : pas de filtre de session ; d'abord les paiements
    # `completed` créés depuis la ligne (5 min de marge), filtrés ensuite ici.
    # Confirmé sur le sandbox (27/10/2026) : `startDate` au format AAAA-MM-JJTHH:MM:SSZ
    # avec `status=completed&type=payment` rend 200 et la bonne transaction.
    depuis = _utc_naif(depuis)  # sans fuseau : UTC ; avec : converti
    filtres = {"status": "completed", "type": "payment"}
    if depuis is not None:
        try:
            filtres["startDate"] = (depuis - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (ValueError, OverflowError):
            pass  # date hors bornes : sans `startDate`, la liste reste lue (bornée à 3 pages)
    par_id = {}
    wapy_ref = wapy_ref if isinstance(wapy_ref, str) else ""
    _trouvees, tronquee, completed_sans_id = _transactions_de_session(session_id, depuis, filtres, par_id,
                                                                      wapy_ref)
    if (not any(tx["statut"] == "completed" for tx in par_id.values()) and statut_session != "completed"
            and (statut_session == "failed" or avec_echecs)):
        # Seconde requête, sans filtre de statut, seulement quand un échec ou une attente
        # change la décision : session échouée ou annulée (l'échec ferme la ligne), ou
        # ligne de plus de 2 h (`avec_echecs`) : une session expirée n'est fermée par la
        # règle des 2 h que si aucune transaction held ou pending n'existe (invisibles
        # au filtre `completed`) ; à 24 h, pending expire la ligne, failed la ferme.
        # Session payée : jamais fermée, inutile.
        sans_statut = {k: v for k, v in filtres.items() if k != "status"}
        _t, tronquee_2, sans_id_2 = _transactions_de_session(session_id, depuis, sans_statut, par_id, wapy_ref)
        tronquee, completed_sans_id = tronquee or tronquee_2, completed_sans_id or sans_id_2
    trouvees = list(par_id.values())
    vide.update(tronquee=tronquee, completed_sans_id=completed_sans_id)
    if not trouvees:
        return dict(vide, source="liste_tronquee" if tronquee else "session")
    if sum(1 for tx in trouvees if tx["statut"] == "completed") > 1:
        # Deux encaissements distincts pour la ligne (par l'une ou l'autre clé) : rien
        # n'est deviné, l'opérateur décide.
        return dict(vide, source="transactions", ambigu=True)
    # La liste a trouvé l'identifiant ; la transaction RELUE par identifiant décide.
    relue = _transaction_par_id(min(trouvees, key=_rang)["tx_id"])
    if relue is None:
        return dict(vide, source="transactions")  # la liste disait un paiement, la relecture non
    return dict(vide, **relue, source="transaction", par_liste=True)


def verifier_signature(secret: str, corps: bytes, signature: str) -> bool:
    """HMAC-SHA256 hex du corps brut, comparaison en temps constant."""
    if (not isinstance(secret, str) or not secret or not isinstance(signature, str)
            or not isinstance(corps, (bytes, bytearray))):
        return False
    try:
        recu = signature.strip().lower().encode("ascii")
        attendu = hmac.new(secret.encode(), bytes(corps), hashlib.sha256).hexdigest().encode("ascii")
    except (UnicodeError, ValueError):
        return False
    return hmac.compare_digest(attendu, recu)


def recent(timestamp: str, maintenant: "datetime | None" = None, tolerance: int = 300) -> bool:
    """Vrai si l'horodatage ISO-8601 est à moins de `tolerance` secondes. Illisible => faux."""
    if not isinstance(timestamp, str) or not timestamp.strip():
        return False
    try:
        ts = datetime.fromisoformat(timestamp.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now = maintenant or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return abs((now - ts).total_seconds()) <= tolerance


def _genre(src: dict) -> str:
    """Type d'objet d'après son marqueur (`object` ou `type`) : session, transaction ou ''."""
    for cle in ("object", "type"):
        v = src.get(cle)
        if isinstance(v, str):
            v = v.lower()
            if "checkout" in v or "session" in v:
                return "session"
            if "transaction" in v:
                return "transaction"
            return "autre"
    return ""


def extraire_identifiants(enveloppe) -> dict:
    """Lit l'enveloppe d'un webhook sans jamais lever. Valeurs vides si absentes.

    `tx_certain` : l'identifiant de transaction vient d'un champ `transaction_id` ou
    d'un objet marqué « transaction » (et non deviné d'un objet sans marqueur)."""
    # Confirmé sur le sandbox (27/10/2026) : PAYMENT_SUCCEEDED porte un `id` d'enveloppe
    # et l'identifiant de TRANSACTION (lu ici), mais ni notre `wapy_ref` ni de session
    # lisible : le webhook retrouve alors la ligne en relisant la transaction.
    # À confirmer : emplacement exact de ces champs dans `data`.
    res = {"event_id": "", "event": "", "tx_id": "", "session_id": "", "ref": "", "tx_certain": False}
    try:
        env = _dict(enveloppe)
        res["event_id"] = _txt(env.get("id"))
        res["event"] = _txt(env.get("event"))
        data = _dict(env.get("data"))
        obj = _dict(data.get("object"))
        famille_paiement = res["event"].upper().startswith("PAYMENT_")
        for src in (obj, data):
            genre = _genre(src)
            if not res["tx_id"]:
                res["tx_id"] = _txt(src.get("transaction_id"))
                res["tx_certain"] = bool(res["tx_id"])
            if not res["session_id"]:
                res["session_id"] = _txt(src.get("checkout_session_id"))
            ident = _txt(src.get("id"))
            if ident and genre == "session":
                res["session_id"] = res["session_id"] or ident
            elif ident and not res["tx_id"] and (genre == "transaction" or (genre == "" and famille_paiement)):
                res["tx_id"], res["tx_certain"] = ident, genre == "transaction"
        res["ref"] = _ref(obj, data, env)
    except Exception:
        pass
    return res
