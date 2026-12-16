# Passer de Haiku 4.5 à Haiku 5.5 : ce que ça change

État : **évaluation, aucun changement de modèle en production.** Le cerveau tourne
toujours sur `claude-haiku-4-5-20251001` (`saas/billing.py`, `MODELE_STANDARD`).

Sources : la page de prix et le guide de migration Haiku 5.5 d'Anthropic, relevés
le 16 décembre 2026.

- https://platform.claude.com/docs/en/about-claude/pricing
- https://platform.claude.com/docs/en/models/haiku-5-5/migration-guide
- https://platform.claude.com/docs/en/build-with-claude/prompt-caching

## Pourquoi la question se pose

Haiku 4.5 répond toujours, mais Anthropic n'en garantissait le maintien que
jusqu'au 15 octobre 2026. Un modèle retiré sans remplaçant préparé, c'est un
produit à l'arrêt : la migration se prépare avant d'être urgente.

## Le tarif

| | entrée | sortie | lecture de cache | écriture (TTL 1 h) |
|---|---|---|---|---|
| Haiku 4.5 | 1,00 $ | 5,00 $ | 0,10 $ (0,1x) | 2,00 $ (2x) |
| Haiku 5.5 (prompt < 100 000 jetons) | 0,10 $ | 0,50 $ | 0,01 $ (0,1x) | 0,20 $ (2x) |
| Haiku 5.5 (prompt > 100 000 jetons) | 0,50 $ | 2,50 $ | 0,05 $ | 1,00 $ |

Par million de jetons. Nos prompts tournent autour de 5 000 jetons (fiche +
exemples + historique borné à 20 messages) : premier palier.

Dix fois moins cher au jeton, mais le même texte produit **environ 30 % de jetons
en plus** (nouveau tokenizer, commun à Claude 4.7 et suivants). Net : environ
**sept à huit fois moins cher** à volume égal, auxquels s'ajoutent les jetons de
réflexion (ci-dessous). Estimation, pas mesure : l'ordre de grandeur reste très
favorable.

## Les quatre points à vérifier

1. **La réflexion est active par défaut et consomme `max_tokens`.** C'est le
   risque sérieux. `Brain._appel` envoie `max_tokens=1024` ; sur Haiku 5.5, les
   jetons de réflexion comptent dans ce plafond et la réponse peut s'arrêter
   (`stop_reason: "max_tokens"`) **avant le moindre caractère de JSON**. Le code
   survit (relance une fois, puis `SECOURS`), mais le client reçoit « je n'ai pas
   bien saisi » et l'appel est payé deux fois. Parades : `output_config.effort`
   bas, ou relever `max_tokens`. À trancher sur mesure, pas au jugé.
2. **+30 % de jetons.** Toute estimation de coût ou de plafond faite sur les
   comptes de Haiku 4.5 est à refaire. Concrètement : `plafond_xof` et
   `modele_effectif` (`saas/costs.py`) raisonnent en dollars, donc ils suivent
   tout seuls — mais le coût réel par message change, à la baisse.
3. **Le seuil de cache passe de 4 096 à 512 jetons.** Conséquence directe sur le
   bloc `EXEMPLES` de `brain/brain.py` : sa deuxième raison d'être (faire franchir
   aux petites fiches le seuil des 4 096 jetons de Haiku 4.5) **disparaît** sur
   Haiku 5.5, où n'importe quelle fiche est déjà au-dessus de 512. Sa première
   raison, pédagogique, reste entière. Ne pas le raccourcir pour autant : tant que
   la production est sur Haiku 4.5, le seuil des 4 096 s'applique toujours.
4. **Les sorties structurées `json_schema`.** Le guide de migration oriente
   explicitement vers les sorties structurées en remplacement du prefill, ce qui
   suppose qu'elles sont prises en charge — **mais ce n'est pas vérifié par un
   appel réel**, et c'est de loin le point le plus structurant : tout
   `brain.decide` en dépend.

Autres points relevés dans le guide, qui ne nous concernent pas : nous n'envoyons
ni `temperature`, ni `top_p`, ni `top_k`, aucun prefill assistant, aucun outil
computer use, et nous ne rejouons pas de conversation stockée entre comptes. Un
point à prévoir si l'on migre : `stop_reason: "refusal"`, que `Brain.decide` ne
distingue pas aujourd'hui (il tomberait dans le secours, ce qui est acceptable
mais muet dans les journaux).

## Comment mesurer

`tools/eval_prompt.py` compare les deux modèles sur les mêmes scénarios, et
affiche réussite, coût par réponse et temps de réponse :

```bash
python -m tools.eval_prompt --modele claude-haiku-4-5-20251001
python -m tools.eval_prompt --modele claude-haiku-5-5
python -m tools.eval_prompt --modele claude-haiku-5-5 --effort low
python -m tools.eval_prompt --modele claude-haiku-5-5 --max-tokens 4096
```

Les deux dernières lignes servent à isoler la troncature : si l'écart disparaît
avec un plafond relevé, c'est bien la réflexion qui mangeait `max_tokens`.

**Non exécuté à ce jour** : la clé `ANTHROPIC_API_KEY` du `.env` local est refusée
par l'API (`401 invalid x-api-key`). Tant qu'elle n'est pas renouvelée, les
chiffres ci-dessus restent des estimations tirées de la documentation, et le
point 4 (json_schema) n'est pas confirmé.
