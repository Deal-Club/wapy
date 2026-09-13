"""Limitation de débit des routes d'authentification.

Fenêtre glissante en mémoire, par clé (`login:ip:1.2.3.4`, `login:email:…`).
L'API tourne sur un seul worker uvicorn (cf. `Regroupeur` dans app.py) : un
dictionnaire suffit et reste cohérent. Un redémarrage remet les compteurs à
zéro, ce qui n'est pas un problème : la borne existe pour rendre un essai de
mots de passe en boucle ou un envoi de mails en rafale trop lent pour valoir
la peine, pas pour tenir un registre.
"""
import time
from collections import deque


class Limiteur:
    def __init__(self, horloge=time.monotonic, max_cles: int = 50_000):
        self._horloge = horloge
        self._coups: dict[str, deque] = {}
        self._max_cles = max_cles

    def verifier(self, cle: str, maximum: int, fenetre: float) -> float:
        """0 si le coup passe (et il est compté) ; sinon les secondes à attendre.

        Un coup refusé n'est pas compté : sinon quelqu'un qui insiste
        repousserait lui-même la fin de son blocage.
        """
        maintenant = self._horloge()
        file = self._coups.get(cle)
        if file is None:
            if len(self._coups) >= self._max_cles:
                self._purger(maintenant)
            file = self._coups[cle] = deque()
        while file and file[0] <= maintenant - fenetre:
            file.popleft()
        if len(file) >= maximum:
            return max(0.0, file[0] + fenetre - maintenant)
        file.append(maintenant)
        return 0.0

    def _purger(self, maintenant: float) -> None:
        """Mémoire bornée : on jette les clés dont tous les coups sont anciens."""
        for cle, file in list(self._coups.items()):
            if not file or file[-1] <= maintenant - 3600:
                del self._coups[cle]


def ip_client(request) -> str:
    """Adresse du client derrière nginx et Caddy.

    nginx (Plesk) pose `X-Forwarded-For` avec l'adresse réelle en premier ;
    Caddy y ajoute la sienne. Le premier saut est donc le client. Sans en-tête
    (appel direct au conteneur), l'adresse de la connexion fait foi.
    """
    transmis = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if transmis:
        return transmis
    return request.client.host if request.client else ""
