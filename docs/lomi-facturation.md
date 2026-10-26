# Facturation lomi : mise en service

Runbook opérateur. Les abonnements, changements de formule et options Wapy
se paient via lomi ; GeniusPay reste en repli. Code : `saas/lomi.py` (client),
`saas/paiement.py` (logique et rattrapage), `saas/billing.py` (choix du
fournisseur), `saas/app.py` (routes `/api/billing/*` et `POST /webhook/lomi`).

Aucune clé ne va dans le dépôt ni dans une conversation : seulement dans le
`.env` du serveur.

## Variables d'environnement

| Variable | Rôle |
|---|---|
| `LOMI_SECRET_KEY` | Clé secrète lomi (`lomi_sk_test_...` en sandbox). |
| `LOMI_WEBHOOK_SECRET` | Secret de signature des webhooks (`whsec_...`). |
| `LOMI_ENV` | `sandbox` (défaut) ou `live`. |
| `LOMI_API_BASE` | Adresse de l'API live (`https://...`). Obligatoire en live, ignorée en sandbox. |
| `BILLING_PROVIDER` | `lomi` ou `geniuspay`. Vide : lomi si `configure()` est vrai, sinon GeniusPay. |

Règles de cohérence (sinon lomi est considéré non configuré, et la facturation
retombe sur GeniusPay avec un avertissement dans les logs) :

- clé et secret de webhook tous deux présents ;
- sandbox : la clé doit commencer par `lomi_sk_test_` ;
- live : la clé ne doit pas commencer par `lomi_sk_test_`, et `LOMI_API_BASE`
  doit commencer par `https://`.

Attention : `BILLING_PROVIDER` vide + clés sandbox posées = lomi devient actif
tout de suite. D'où l'étape 1 de la procédure.

Les variables GeniusPay (`GENIUSPAY_API_KEY`, `GENIUSPAY_API_SECRET`,
`GENIUSPAY_WEBHOOK_SECRET`, `GENIUSPAY_BASE_URL`) restent en place : c'est le repli.
Les variables `RELANCE_*` et `SUPPORT_WHATSAPP` du compose ne changent pas.

## Webhook

- Adresse : `https://wapy.pro/webhook/lomi`. Caddy la laisse déjà passer
  (`/webhook/*` est publié dans `deploy/Caddyfile` ; `/webhook` nu ne l'est pas).
- Signature : en-tête `X-Lomi-Signature` = HMAC-SHA256 hexadécimal du corps brut,
  avec `LOMI_WEBHOOK_SECRET`.
- Fraîcheur : en-tête `X-Lomi-Timestamp`, au plus 300 s d'écart.
- Événements traités : `PAYMENT_SUCCEEDED` (relu chez lomi avant toute activation),
  `PAYMENT_FAILED` (rien d'écrit, la ligne reste en attente).
  `REFUND_*` et `DISPUTE_*` : alerte Telegram seulement, aucun changement automatique.
- Corps limité à 1 Mio.

Réponses, et ce que lomi en fait :

| Code | Sens | Rejeu lomi |
|---|---|---|
| 200 | Traité, ignoré ou déjà vu. | Non. |
| 400 | Signature invalide, horodatage absent ou périmé, JSON illisible. | Inutile : corriger le secret ou l'horloge. |
| 413 | Corps trop gros. | Inutile. |
| 500 | Relecture impossible, paiement pas encore visible `completed`, ligne tenue ailleurs, enregistrement en conflit. | Oui : rien n'a été noté. Le rattrapage relit aussi la ligne. |
| 503 | lomi non configuré côté Wapy (clé, secret ou mode). | Oui, jusqu'à correction du `.env`. |

## Trois points non confirmés par la documentation de lomi

Chacun porte un commentaire `# À confirmer sur le sandbox` dans le code. À
vérifier sur le sandbox avant tout usage live :

1. **Relecture d'une session et d'une transaction** : chemins `/checkout-sessions/{id}`
   et `/transactions/{id}`, noms des champs, correspondance des statuts.
   Où ajuster : `lire_paiement` (et la table des statuts au-dessus) dans `saas/lomi.py`.
2. **Emplacement des identifiants dans l'événement `PAYMENT_SUCCEEDED`** : id de
   session, id de transaction, et métadonnée `wapy_ref`. Où ajuster :
   `extraire_identifiants` dans `saas/lomi.py`.
3. **Adresse live et préfixe de clé** : `LOMI_API_BASE`, et le préfixe des clés live.
   Où ajuster : la variable `LOMI_API_BASE` du `.env` (aucun code), et
   `PREFIXE_CLE_TEST` dans `saas/lomi.py` si le préfixe des clés de test diffère.

Une fois les vraies réponses vues, consigner les chemins et champs constatés
dans `lire_paiement` / `extraire_identifiants`, ajouter un test avec la réponse
réelle (sans clé), et retirer le commentaire « À confirmer » du point vérifié.

## Mise en service, étape par étape

1. Déployer le code avec `BILLING_PROVIDER=geniuspay` dans le `.env` du serveur.
   Rien ne change pour les clients.
2. Poser dans le `.env` du serveur `LOMI_SECRET_KEY` (clé de test),
   `LOMI_WEBHOOK_SECRET` et `LOMI_ENV=sandbox`. `docker compose up -d api`.
3. Dans le tableau de bord lomi : enregistrer le webhook
   `https://wapy.pro/webhook/lomi`, copier le secret `whsec_...` dans
   `LOMI_WEBHOOK_SECRET`. Activer MTN.
4. Pour essayer, passer `BILLING_PROVIDER=lomi` (sandbox) le temps du test, puis
   faire un paiement sandbox complet :
   - paiement normal : checkout, webhook, abonnement activé ;
   - webhook rejoué (depuis le tableau de bord lomi) : aucun second effet ;
   - paiement dont le webhook est bloqué : le rattrapage doit le clore en
     environ 5 minutes.
5. Vérifier les trois points non confirmés ci-dessus et ajuster le code si besoin.
   Relancer la suite de tests.
6. Seulement ensuite : clés live, `LOMI_ENV=live`, `LOMI_API_BASE=https://...`,
   nouveau `whsec_...` si lomi en fournit un pour le live, puis
   `BILLING_PROVIDER=lomi` et `docker compose up -d api`.
7. Repli à tout moment : `BILLING_PROVIDER=geniuspay` puis
   `docker compose up -d api`. Les paiements lomi déjà ouverts restent relus par
   le rattrapage et le webhook, même en repli.

## Alertes Telegram

| Alerte | Quoi faire |
|---|---|
| Paiement lomi non rapproché | Le webhook ne correspond à aucune ligne Wapy. Chercher le paiement dans lomi ; si c'est un client, activer à la main. |
| Paiement à vérifier : anomalie | Montant, devise ou référence différents, plan périmé (par exemple un changement de formule devenu inutile), aucun abonnement actif. Rien n'est appliqué : rembourser ou créditer à la main. |
| Paiement à vérifier : deja_inclus | Option déjà incluse dans la formule du client. Rembourser, ou créditer. |
| Paiement à vérifier : relecture incomplète (indetermine) | lomi n'a pas donné référence, montant ou devise. La ligne reste en attente et est relue ; si l'alerte persiste, regarder le paiement chez lomi. Peut signaler un champ à corriger dans `lire_paiement`. |
| Paiement lomi : signaux contradictoires | Succès annoncé, échec à la relecture. Ligne fermée, rien d'appliqué : vérifier dans lomi. |
| Paiement lomi : double débit possible | Une ligne déjà traitée, une autre transaction signalée. Vérifier dans lomi et rembourser si besoin. |
| Paiement à vérifier : remboursé / `REFUND_*` / `DISPUTE_*` | Informatif. Décider à la main (couper l'accès ou non). |
| Paiement à vérifier : en attente depuis plus de 24 h | Le client a peut-être payé mais la relecture échoue. Vérifier dans lomi, activer ou rembourser à la main. Une alerte par jour au plus. |
| Paiement à vérifier : rattrapage lomi impossible | Erreurs de suite sur une ligne de plus de 24 h, ou conflit d'unicité en base. Vérifier dans lomi, regarder les logs de l'API. |
| Paiement lomi non enregistré / invérifiable | Conflit en base ou aucun identifiant à relire. Vérifier à la main dans lomi. |

## Notes d'exploitation

- Le rattrapage tourne avec la boucle de supervision, environ toutes les
  2 minutes. Il ne touche une ligne qu'après 5 minutes, pour laisser le webhook
  arriver d'abord.
- Cadence de relecture par ligne : à chaque cycle la première heure, puis toutes les
  5 minutes jusqu'à 24 h, puis toutes les heures.
- Une ligne n'est marquée expirée, après 24 h, que sur une relecture concluante.
  Un paiement peut-être réglé mais illisible n'est jamais expiré : il reste en attente
  et l'opérateur est alerté une fois par jour.
- Les journaux de l'API ne contiennent ni clé ni corps de webhook.
