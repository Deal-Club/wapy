"""Limitation de débit : fenêtre glissante en mémoire, par clé."""
from saas.debit import Limiteur, ip_client


class _Horloge:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_autorise_jusqu_au_plafond_puis_refuse_avec_attente():
    h = _Horloge()
    lim = Limiteur(horloge=h)
    for _ in range(3):
        assert lim.verifier("login:ip:1.2.3.4", maximum=3, fenetre=60) == 0
    attente = lim.verifier("login:ip:1.2.3.4", maximum=3, fenetre=60)
    assert 0 < attente <= 60


def test_la_fenetre_glisse():
    h = _Horloge()
    lim = Limiteur(horloge=h)
    for _ in range(3):
        lim.verifier("k", maximum=3, fenetre=60)
    h.t += 61
    assert lim.verifier("k", maximum=3, fenetre=60) == 0


def test_un_refus_ne_compte_pas_comme_un_coup():
    """Sinon quelqu'un qui insiste repousserait sa propre fin de blocage."""
    h = _Horloge()
    lim = Limiteur(horloge=h)
    for _ in range(3):
        lim.verifier("k", maximum=3, fenetre=60)
    for _ in range(10):
        lim.verifier("k", maximum=3, fenetre=60)
    h.t += 61
    assert lim.verifier("k", maximum=3, fenetre=60) == 0


def test_les_cles_sont_independantes():
    lim = Limiteur(horloge=_Horloge())
    for _ in range(3):
        lim.verifier("a", maximum=3, fenetre=60)
    assert lim.verifier("b", maximum=3, fenetre=60) == 0


def test_ip_client_prefere_le_premier_saut_transmis():
    class R:
        def __init__(self, entetes, hote):
            self.headers = entetes
            self.client = type("C", (), {"host": hote})()

    assert ip_client(R({"x-forwarded-for": "203.0.113.9, 10.0.0.2"}, "172.18.0.2")) == "203.0.113.9"
    assert ip_client(R({}, "172.18.0.2")) == "172.18.0.2"
