"""La page /confidentialite annonce des durées et des traitements : ils doivent
être ceux du code. Une durée de conservation publiée est un engagement, pas un
texte d'ambiance — et c'est le genre d'écart que personne ne relit.
"""
import io
import pathlib
import re

from saas import health

RACINE = pathlib.Path(__file__).resolve().parents[1]
PAGE = RACINE / "web" / "app" / "confidentialite" / "page.tsx"
CONSTANTE = RACINE / "web" / "lib" / "retention.ts"


def _texte():
    return io.open(PAGE, encoding="utf-8").read()


def test_la_duree_publiee_est_celle_de_la_purge():
    source = io.open(CONSTANTE, encoding="utf-8").read()
    m = re.search(r"export const RETENTION_CONVERSATIONS_JOURS = (\d+);", source)
    assert m, "web/lib/retention.ts ne publie plus la durée"
    assert int(m.group(1)) == health.RETENTION_CONVERSATIONS_JOURS_DEFAUT
    # Et la page affiche bien cette constante, pas un chiffre recopié.
    assert "{RETENTION_CONVERSATIONS_JOURS}" in _texte()


def test_la_page_decrit_le_traitement_des_notes_vocales():
    """Deux modes existent dans saas/transcribe.py. En production, c'est le mode
    auto-hébergé qui tourne (TRANSCRIBE_API_KEY vide) : la page doit dire ça, et
    pas l'inverse."""
    texte = _texte()
    assert "notes vocales" in texte.lower()
    assert "notre" in texte and "serveur" in texte
    assert "aucun service de transcription tiers" in texte


def test_la_page_annonce_ce_que_la_purge_ne_touche_pas():
    bas = _texte().lower()
    for attendu in ("réservations", "ne plus être contacté"):
        assert attendu in bas, attendu
