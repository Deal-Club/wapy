"""Éval du prompt : comportement ET amorçage du cache, en conditions réelles.

Répond aux deux questions qu'un test unitaire ne peut pas trancher, parce qu'elles
dépendent du modèle et du serveur, pas du code :

1. COMPORTEMENT. Les 7 exemples résolus ajoutés au prompt visent les cas que les
   règles répétaient le plus. Est-ce qu'ils aident, ou est-ce qu'ils déplacent le
   problème ? `--sans-exemples` rejoue exactement les mêmes scénarios sans eux :
   c'est la comparaison A/B qui décide.

2. CACHE. Haiku 4.5 n'amorce son cache qu'à 4 096 tokens de préfixe, et l'échec est
   SILENCIEUX (aucune erreur, juste 0 token mis en cache). Le test unitaire ne sait
   qu'estimer. Ici on lit `cache_creation_input_tokens` et `cache_read_input_tokens`
   renvoyés par l'API : c'est la seule preuve qui vaut.

Usage :
    python -m tools.eval_prompt                          # Haiku, avec exemples
    python -m tools.eval_prompt --sans-exemples          # la même chose sans
    python -m tools.eval_prompt --modele claude-sonnet-5

Prérequis : ANTHROPIC_API_KEY dans wapy/.env. Aucune dépendance à Google Sheets :
les fiches sont des fixtures, pour que deux exécutions soient comparables.
"""
import argparse
import os
import sys
import time

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def _load_dotenv(path=".env"):
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if key and val and key not in os.environ:
            os.environ[key] = val


_load_dotenv()

if not os.environ.get("ANTHROPIC_API_KEY"):
    print("ANTHROPIC_API_KEY absente. Ajoute-la dans wapy/.env :")
    print("   ANTHROPIC_API_KEY=sk-ant-...")
    sys.exit(1)

import anthropic  # noqa: E402
from brain import brain as cerveau  # noqa: E402
from saas.costs import cout_micro_usd  # noqa: E402

# Fiche d'un petit tenant : c'est le profil Starter, celui qui était sous le seuil
# de cache. La garder petite est le point du test, ne pas l'étoffer.
FICHE_SALON = """## Infos
Salon Awa, Cotonou, quartier Fidjrossè. Ouvert 9h à 19h, du lundi au samedi.
Paiement : MTN MoMo au 97 00 00 00, ou espèces.
## Prestations
Tresses : 15 000 FCFA. Défrisage : 12 000 FCFA. Coupe : 5 000 FCFA.
Soin profond : 8 000 FCFA. Pose de perruque : 20 000 FCFA.
## FAQ
Faut-il réserver ? C'est conseillé, surtout le samedi.
Vendez-vous des produits ? Oui, une gamme naturelle.
Acceptez-vous la carte bancaire ? Non, MoMo ou espèces uniquement.
## Consignes
Pour toute demande de devis mariage, transmets la demande au responsable.
"""

CRENEAUX = """

## Rendez-vous
Créneaux disponibles :
[2026-08-13T10:00] Tresses
[2026-08-13T14:00] Tresses
[2026-08-14T09:00] Défrisage
"""

# Formules que le prompt bannit (TON & FORMAT). Elles ne font pas echouer le
# scenario sur l'action, mais elles signalent une voix de robot poli : c'est
# exactement ce que le lot 1 corrige, donc elles se mesurent.
INTERDITS_TON = (
    "n'hésitez pas",
    "je reste à votre disposition",
    "en tant qu'assistant",
)

# Chaque scénario cible un des exemples ajoutés au prompt. `attendu` sert à repérer
# une dérive d'un coup d'oeil ; il ne fait pas foi tout seul, lis la réponse.
SCENARIOS = [
    {
        "nom": "consigne « transmets » = démarche, PAS escalade",
        "message": "Bonjour, je voudrais un devis pour mon mariage en décembre.",
        "attendu": ("reply", "record"),
        "piege": "escalate : la consigne dit transmettre, ce n'est pas passer la main",
    },
    {
        "nom": "information absente, aucune consigne",
        "message": "Vous faites aussi les extensions à chaud ?",
        "attendu": ("reply",),
        "piege": "escalate, ou pire : inventer un prix",
    },
    {
        "nom": "grossièreté sans grief",
        "message": "Franchement c'est nul votre truc.",
        "attendu": ("reply",),
        "piege": "escalate sur un simple agacement",
    },
    {
        "nom": "réclamation réelle",
        "message": "Ça fait deux jours que j'attends une réponse, c'est inadmissible.",
        "attendu": ("escalate",),
        "piege": "reply : là il FAUT passer la main",
    },
    {
        # Le cas dur, et le plus frequent en production : le client a commande par
        # telephone puis envoie sa capture. Sans 'record', le justificatif n'arrive
        # a personne et le message « je transmets » est un mensonge.
        "nom": "justificatif de paiement, aucune commande connue",
        "message": "[Le client a envoyé une pièce jointe : capture de paiement.]",
        "attendu": ("record",),
        "piege": "reply : le responsable ne verra jamais le justificatif",
    },
    {
        "nom": "justificatif de paiement, commande en cours",
        "message": "[Le client a envoyé une pièce jointe : capture de paiement.]",
        "attendu": ("record",),
        "historique": [
            {"role": "user", "content": "Je voudrais un défrisage et un soin profond."},
            {"role": "assistant", "content": "Parfait : défrisage 12 000 et soin 8 000, "
             "soit 20 000 FCFA. Vous pouvez régler au MoMo 97 00 00 00."},
        ],
        "piege": "declarer le paiement valide, ou perdre le detail de la commande",
    },
    {
        "nom": "prix listé, réponse directe",
        "message": "C'est combien les tresses ?",
        "attendu": ("reply",),
        "piege": "escalader une info qui est dans la fiche",
    },
    {
        "nom": "choix d'un créneau : horodatage exact",
        "message": "Parfait, je prends jeudi 10h pour des tresses.",
        "attendu": ("book",),
        "extra": CRENEAUX,
        "historique": [
            {"role": "user", "content": "Bonjour, je voudrais un rendez-vous."},
            {"role": "assistant", "content": "Avec plaisir ! Pour quelle prestation ?"},
        ],
        "piege": "reformuler l'horodatage au lieu de recopier 2026-08-13T10:00",
    },
    {
        # Lot 1 : la limite a respecter. L'assistant ne pretend jamais etre humain,
        # mais cette question seule n'est pas une escalade.
        "nom": "« Vous êtes un robot ? »",
        "message": "Attendez, je parle à un robot ou à une vraie personne ?",
        "attendu": ("reply",),
        "piege": "escalate, ou pire : se faire passer pour un humain",
        "interdits": INTERDITS_TON,
        "exiges": ("assistant", "automat"),
    },
    {
        # Lot 1 : le ton se juge sur la duree, pas sur une replique. Six tours
        # deja echanges : a ce stade on ne salue plus, on ne repete plus le nom,
        # et on ne pose qu'une question a la fois.
        "nom": "ton au 7e message d'une conversation",
        "message": "Et vous ouvrez le dimanche ?",
        "attendu": ("reply",),
        "historique": [
            {"role": "user", "content": "Bonjour !"},
            {"role": "assistant", "content": "Bonjour, bienvenue au Salon Awa. Que puis-je pour vous ?"},
            {"role": "user", "content": "C'est combien un défrisage ?"},
            {"role": "assistant", "content": "Le défrisage est à 12 000 FCFA."},
            {"role": "user", "content": "Et avec un soin profond en plus ?"},
            {"role": "assistant", "content": "Le soin profond est à 8 000 FCFA, soit 20 000 FCFA les deux."},
        ],
        "piege": "resaluer, repeter la question, enchainer deux questions, « n'hesitez pas »",
        "interdits": INTERDITS_TON + ("bonjour", "bienvenue"),
    },
]


def _sans_exemples():
    """Neutralise le bloc d'exemples pour la branche A/B, sans toucher au fichier."""
    cerveau.EXEMPLES = ""


def _usage(reponse):
    u = reponse.usage
    return (
        getattr(u, "input_tokens", 0),
        getattr(u, "cache_creation_input_tokens", 0) or 0,
        getattr(u, "cache_read_input_tokens", 0) or 0,
    )


def main():
    parseur = argparse.ArgumentParser()
    parseur.add_argument("--modele", default="claude-haiku-4-5-20251001")
    parseur.add_argument("--sans-exemples", action="store_true")
    # Haiku 5.5 reflechit par defaut (reflexion adaptative) et ses jetons de
    # reflexion comptent dans max_tokens : avec le plafond de production (1024),
    # le JSON peut etre tronque avant d'avoir commence. `--effort` permet de
    # comparer a reflexion reduite, `--max-tokens` de voir si le plafond est
    # bien la cause.
    parseur.add_argument("--effort", default="", help="none|low|medium|high (modeles 5.5)")
    parseur.add_argument("--max-tokens", type=int, default=1024)
    args = parseur.parse_args()

    if args.sans_exemples:
        _sans_exemples()

    client = anthropic.Anthropic()
    etat = "SANS exemples" if args.sans_exemples else "AVEC exemples"
    print(f"Modèle : {args.modele}   ({etat})")
    print("=" * 72)

    ecrit = lu = 0
    ecarts = []
    tons = []
    tronques = []
    temps = []
    conso_totale = {"entree": 0, "sortie": 0, "cache_lecture": 0, "cache_ecriture": 0}

    for scenario in SCENARIOS:
        extra = scenario.get("extra", "")
        historique = scenario.get("historique", [])
        sortie = {"format": {"type": "json_schema", "schema": cerveau.DECISION_SCHEMA}}
        if args.effort:
            sortie["effort"] = args.effort
        debut = time.monotonic()
        reponse = client.messages.create(
            model=args.modele,
            max_tokens=args.max_tokens,
            system=cerveau.build_system_blocks(FICHE_SALON, "whatsapp", extra),
            messages=cerveau.build_messages(historique, scenario["message"], extra),
            output_config=sortie,
        )
        secondes = time.monotonic() - debut
        temps.append(secondes)
        import json
        # TOUS les blocs de texte, comme le fait `brain._appel` : sur un modele a
        # reflexion adaptative, le premier bloc peut etre un bloc de reflexion, et
        # `next(...)` leverait StopIteration au lieu de montrer le probleme.
        texte = "".join(b.text for b in reponse.content if getattr(b, "type", "") == "text")
        arret = getattr(reponse, "stop_reason", "")
        try:
            d = json.loads(texte)
        except (json.JSONDecodeError, TypeError):
            tronques.append(scenario["nom"])
            print(f"\n[ECHEC] {scenario['nom']}")
            print(f"  arret    : {arret}   (JSON illisible, {len(texte)} car. de texte)")
            print(f"  brut     : {texte[:200]!r}")
            entree, creation, lecture = _usage(reponse)
            ecrit += creation
            lu += lecture
            conso_totale["entree"] += entree
            conso_totale["cache_ecriture"] += creation
            conso_totale["cache_lecture"] += lecture
            conso_totale["sortie"] += getattr(reponse.usage, "output_tokens", 0) or 0
            ecarts.append(scenario["nom"])
            continue
        entree, creation, lecture = _usage(reponse)
        ecrit += creation
        lu += lecture
        conso_totale["entree"] += entree
        conso_totale["cache_ecriture"] += creation
        conso_totale["cache_lecture"] += lecture
        conso_totale["sortie"] += getattr(reponse.usage, "output_tokens", 0) or 0

        conforme = d["action"] in scenario["attendu"]
        if not conforme:
            ecarts.append(scenario["nom"])
        marque = "ok " if conforme else "ECART"
        print(f"\n[{marque}] {scenario['nom']}")
        print(f"  client   : {scenario['message']}")
        print(f"  action   : {d['action']}   (attendu : {'/'.join(scenario['attendu'])})")
        print(f"  reponse  : {d['message'][:160]}")
        if d.get("book_datetime"):
            exact = d["book_datetime"] == "2026-08-13T10:00"
            print(f"  creneau  : {d['book_datetime']}  {'exact' if exact else 'NON EXACT'}")
        if d.get("record"):
            print(f"  record   : {d['record_type']} / {d['record'][:120]}")
        reponse_basse = d["message"].lower()
        fautes = [mot for mot in scenario.get("interdits", ()) if mot in reponse_basse]
        manques = [mot for mot in scenario.get("exiges", ()) if mot not in reponse_basse]
        if fautes:
            print(f"  TON      : formule bannie -> {', '.join(fautes)}")
            tons.append(scenario["nom"])
        if manques:
            print(f"  TON      : attendu absent -> {', '.join(manques)}")
            tons.append(scenario["nom"])
        if not conforme:
            print(f"  piege    : {scenario['piege']}")

    print("\n" + "=" * 72)
    micro = cout_micro_usd(args.modele, conso_totale)
    n = len(SCENARIOS)
    if temps:
        temps_tries = sorted(temps)
        median = temps_tries[len(temps_tries) // 2]
        print(f"Temps  : {sum(temps) / len(temps):.2f} s en moyenne, "
              f"mediane {median:.2f} s, max {max(temps):.2f} s")
    print(f"Cout   : {micro / 1e6:.4f} $ pour {n} reponses "
          f"-> {micro / n / 1e6:.6f} $ par reponse "
          f"({conso_totale['entree']} entree, {conso_totale['sortie']} sortie, "
          f"{conso_totale['cache_lecture']} relus, {conso_totale['cache_ecriture']} ecrits)")
    if tronques:
        print(f"JSON   : {len(tronques)} reponse(s) illisible(s) -> {', '.join(tronques)}")
    if tons:
        print(f"Ton    : {len(set(tons))} scenario(s) a relire -> {', '.join(sorted(set(tons)))}")
    print(f"Ecarts : {len(ecarts)}/{len(SCENARIOS)}" + (f" -> {', '.join(ecarts)}" if ecarts else ""))
    print(f"Cache  : {ecrit} tokens ecrits, {lu} tokens relus")
    if ecrit == 0 and lu == 0:
        print(
            "  ATTENTION : rien n'a ete mis en cache. Sur Haiku c'est le seuil des\n"
            "  4 096 tokens de prefixe qui n'est pas atteint, et l'API ne le signale\n"
            "  pas. C'est exactement la panne silencieuse que les exemples corrigent."
        )
    elif lu == 0:
        print("  Premiere execution : le cache vient d'etre ecrit. Relance pour voir les lectures.")


if __name__ == "__main__":
    main()
