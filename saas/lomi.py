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
import os
import re
from datetime import datetime, timezone

import requests

SANDBOX_BASE = "https://sandbox.api.lomi.africa"
PREFIXE_CLE_TEST = "lomi_sk_test_"
TIMEOUT_CREATION = (3, 10)
TIMEOUT_LECTURE = (1, 2)


class LomiError(Exception):
    """Erreur lomi (réseau, HTTP ou forme inattendue). Jamais de clé dans le message."""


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
    # À confirmer sur le sandbox : nom et valeurs du champ.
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
        return (not est_test) and _env("LOMI_API_BASE").startswith("https://")
    return False


def base_url() -> str:
    if _mode() == "live":
        return _env("LOMI_API_BASE").rstrip("/")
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
    if not (200 <= r.status_code < 300):
        raise LomiError(f"lomi a répondu HTTP {r.status_code}")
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


# À confirmer sur le sandbox : correspondance des statuts. Fail closed : seul
# « completed » est un succès, tout le reste inconnu est « inconnu ».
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
    """Relit une transaction (prioritaire) ou une session de paiement chez lomi."""
    # À confirmer sur le sandbox : chemins et noms de champs.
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
    if not (200 <= r.status_code < 300):
        raise LomiError(f"lomi a répondu HTTP {r.status_code}")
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


def _get(chemin: str) -> dict:
    """GET authentifié, objet utile (enveloppes data / data.object traversées)."""
    try:
        r = requests.get(f"{base_url()}{chemin}", headers=_en_tetes(),
                         timeout=TIMEOUT_LECTURE, allow_redirects=False)
    except requests.RequestException as e:
        raise LomiError(f"lomi injoignable ({type(e).__name__})") from None
    if not (200 <= r.status_code < 300):
        raise LomiError(f"lomi a répondu HTTP {r.status_code}")
    try:
        brut = r.json()
    except ValueError:
        raise LomiError("réponse lomi illisible") from None
    if not isinstance(brut, dict):
        raise LomiError("réponse lomi inattendue")
    return brut


def _tx_de_session(o: dict) -> str:
    """Identifiant de la transaction portée par une session, "" si aucune."""
    # À confirmer sur le sandbox : champ `transaction_id`, ou objet `transaction`.
    tx = _txt(o.get("transaction_id"))
    if not tx:
        tx = _txt(_dict(o.get("transaction")).get("id"))
    # À confirmer sur le sandbox : liste `transactions` (une seule entrée exploitable ;
    # plusieurs tentatives = rien de deviné, la ligne reste à relire).
    liste = o.get("transactions")
    if not tx and isinstance(liste, list) and len(liste) == 1:
        tx = _txt(_dict(liste[0]).get("id")) or _txt(_dict(liste[0]).get("transaction_id"))
    return tx


def lire_paiement_verifie(session_id: str = "", tx_id: str = "") -> dict:
    """Relecture qui fait foi : la décision vient TOUJOURS de la transaction.

    Sur une session, montant, devise et référence ne sont que l'écho de NOTRE
    demande, et un paiement retenu (held) ou remboursé n'y paraît pas. Donc :
    `tx_id` connu -> `/transactions/{tx_id}` ; sinon la session n'est lue que pour
    y trouver la transaction, puis celle-ci est lue. Session sans transaction :
    `statut` « inconnu » (jamais completed), `statut_session` dit ce que montre la
    session, rien d'autre n'en est repris.

    Retour : statut, montant (`amount`), montant_brut (`gross_amount`), devise,
    ref (metadata.wapy_ref de la transaction), session_id (session portée par la
    transaction, jamais l'argument), tx_id, statut_session, source.
    """
    if not configure():
        raise LomiError("lomi non configuré")
    for ident in (tx_id, session_id):
        if ident and not identifiant_sur(ident):
            raise LomiError("identifiant de paiement invalide")
    if not tx_id and not session_id:
        raise LomiError("identifiant de paiement manquant")
    statut_session = ""
    if not tx_id:
        # À confirmer sur le sandbox : chemin de la session et champ de statut.
        session = _deballer(_get(f"/checkout-sessions/{session_id}"))
        statut_session = _statut(session.get("status"))
        tx_id = _tx_de_session(session)
        if not tx_id:
            return {"statut": "inconnu", "montant": 0, "montant_brut": 0, "devise": "", "ref": "",
                    "tx_id": "", "session_id": "", "statut_session": statut_session, "source": "session"}
        if not identifiant_sur(tx_id):
            raise LomiError("identifiant de transaction hors format")
    # À confirmer sur le sandbox : chemin de la transaction et noms des champs.
    brut = _get(f"/transactions/{tx_id}")
    o = _deballer(brut)
    return {
        "statut": _statut(o.get("transaction_status", o.get("status"))),
        "montant": _entier(o.get("amount")),
        "montant_brut": _entier(o.get("gross_amount")),
        "devise": _txt(o.get("currency_code")),
        "ref": _ref(o, brut),
        "tx_id": tx_id,
        "session_id": _txt(o.get("checkout_session_id")),  # À confirmer sur le sandbox
        "statut_session": statut_session,
        "source": "transaction",
    }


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
    # À confirmer sur le sandbox : emplacement exact des identifiants.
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
