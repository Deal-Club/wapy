"""Connexion par compte Google (OpenID Connect), pour les deux espaces.

Réutilise le client OAuth déjà déclaré pour l'Agenda (`saas/gcal.py`) : même
identifiant, même secret, mais une adresse de retour distincte et des scopes
réduits à l'identité. Aucun jeton Google n'est conservé : on ne demande que
l'adresse e-mail vérifiée, on ouvre ou retrouve le compte, et on oublie.

Prérequis côté Google Cloud : `PUBLIC_URL + /auth/google/callback` doit être
inscrite dans les URI de redirection du client OAuth, sinon Google répond
`redirect_uri_mismatch` avant même d'afficher l'écran de choix du compte.
"""
import os
from urllib.parse import urlencode

import requests

from saas import gcal

SCOPE = "openid email profile"

ESPACES = ("etablissement", "pont")


def enabled() -> bool:
    return gcal.enabled()


def redirect_uri() -> str:
    base = os.environ.get("PUBLIC_URL", "").rstrip("/")
    return f"{base}/auth/google/callback"


def auth_url(state: str) -> str:
    params = {
        "client_id": gcal.client_id(),
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        # Toujours proposer le choix du compte : sans cela, une personne qui a
        # plusieurs comptes Google se retrouverait connectée avec le dernier
        # utilisé, sans avoir pu choisir.
        "prompt": "select_account",
    }
    return f"{gcal.AUTH_URI}?{urlencode(params)}"


def exchange_code(code: str) -> dict:
    r = requests.post(gcal.TOKEN_URI, data={
        "code": code,
        "client_id": gcal.client_id(),
        "client_secret": gcal.client_secret(),
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
    }, timeout=30)
    r.raise_for_status()
    return r.json() or {}


def profil(access_tok: str) -> dict:
    """Identité du compte : `email`, `verified_email`, `name`."""
    r = requests.get(
        gcal.USERINFO_URI,
        headers={"Authorization": f"Bearer {access_tok}"},
        timeout=30,
    )
    r.raise_for_status()
    return r.json() or {}


def purpose(espace: str) -> str:
    """Finalité du `state` signé. L'espace y est inscrit : le retour de Google
    ne peut pas ouvrir un autre espace que celui demandé au départ."""
    if espace not in ESPACES:
        espace = "etablissement"
    return f"login-google-{espace}"
