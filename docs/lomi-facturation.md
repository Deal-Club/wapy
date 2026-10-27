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
| `LOMI_SANDBOX_TENANTS` | Numéros d'établissements (séparés par des virgules) qui paient via lomi en sandbox. Vide par défaut. |
| `BILLING_PROVIDER` | `geniuspay` (exemple) ou `lomi`. Vide : lomi seulement si `LOMI_ENV=live` et la configuration est cohérente ; GeniusPay sinon, donc toujours en sandbox. |

La sandbox n'encaisse rien. Elle ne sert donc jamais un client réel :

- `BILLING_PROVIDER` vide + clés sandbox : GeniusPay pour tout le monde ;
- `BILLING_PROVIDER=lomi` en sandbox : lomi seulement pour les établissements
  de `LOMI_SANDBOX_TENANTS`, GeniusPay pour tous les autres ;
- en live : lomi pour tout le monde.

Règles de cohérence (sinon lomi est considéré non configuré) :

- clé et secret de webhook tous deux présents ;
- sandbox : la clé doit commencer par `lomi_sk_test_` ;
- live : la clé ne doit pas commencer par `lomi_sk_test_`, et `LOMI_API_BASE`
  doit commencer par `https://`.

Si lomi est non configuré : avec `BILLING_PROVIDER` vide, la facturation
retombe sur GeniusPay avec un avertissement dans les logs ; avec
`BILLING_PROVIDER=lomi`, les paiements lomi sont refusés (« Paiement non
configuré ») et un avertissement est journalisé une fois.

Chaque paiement lomi note son environnement (`payments.environnement`). Seul ce
même environnement peut le conclure : une ligne sandbox n'est jamais conclue en
live, ni l'inverse (alerte une fois par ligne, rien n'est relu ni changé).

Les variables GeniusPay (`GENIUSPAY_API_KEY`, `GENIUSPAY_API_SECRET`,
`GENIUSPAY_WEBHOOK_SECRET`, `GENIUSPAY_BASE_URL`) restent en place : c'est le repli.
Les variables `RELANCE_*` et `SUPPORT_WHATSAPP` du compose ne changent pas.

## Webhook

- Adresse : `https://wapy.pro/webhook/lomi`. Caddy la laisse déjà passer
  (`/webhook/*` est publié dans `deploy/Caddyfile` ; `/webhook` nu ne l'est pas).
- Signature : en-tête `X-Lomi-Signature` = HMAC-SHA256 hexadécimal du corps brut,
  avec `LOMI_WEBHOOK_SECRET`.
- Fraîcheur : en-tête `X-Lomi-Timestamp`, au plus 24 h d'écart (lomi rejoue
  longtemps ; l'identifiant d'événement empêche tout second effet).
- Événements traités : `PAYMENT_SUCCEEDED` (la TRANSACTION est relue chez lomi
  avant toute activation), `PAYMENT_FAILED` (rien d'écrit, la ligne reste en
  attente). `REFUND_*` et `DISPUTE_*` : alerte Telegram seulement, aucun
  changement automatique.
- Corps limité à 1 Mio.
- Journaux bornés : « non configuré » une fois par heure, « signature invalide »
  une fois par minute.

Réponses, et ce que lomi en fait :

| Code | Sens | Rejeu lomi |
|---|---|---|
| 200 | Traité, ignoré, déjà vu, ou ligne d'un autre environnement. | Non. |
| 400 | Signature invalide, horodatage absent ou de plus de 24 h, JSON illisible. | Inutile : corriger le secret ou l'horloge. |
| 413 | Corps trop gros. | Inutile. |
| 500 | Relecture impossible ; relecture non concluante (transaction pas encore `completed`, `held`, statut inconnu, relecture incomplète) ; ligne tenue ailleurs ; enregistrement en conflit. | Oui : rien n'a été noté. Le rattrapage relit aussi la ligne. Sauf pour `pending`, l'opérateur est alerté tout de suite. |
| 503 | lomi non configuré côté Wapy (clé, secret ou mode). | Oui, jusqu'à correction du `.env`. |

## Points non confirmés par la documentation de lomi

Chacun porte un commentaire `# À confirmer sur le sandbox` dans le code. À
vérifier sur le sandbox avant tout usage live :

1. **Relecture** (`lire_paiement_verifie` dans `saas/lomi.py`) : chemins
   `/checkout-sessions/{id}` et `/transactions/{id}` ; champ de la session qui
   donne sa transaction (`transaction_id`, `transaction.id` ou `transactions`) ;
   champs de la transaction (`status` ou `transaction_status`, `amount`,
   `gross_amount`, `currency_code`, `checkout_session_id`, `metadata.wapy_ref`) ;
   correspondance des statuts (table `_STATUTS`).
2. **Emplacement des identifiants dans l'événement `PAYMENT_SUCCEEDED`** : id de
   session, id de transaction, et métadonnée `wapy_ref`. Où ajuster :
   `extraire_identifiants` dans `saas/lomi.py`.
3. **Adresse live et préfixe de clé** : `LOMI_API_BASE`, et le préfixe des clés live.
   Où ajuster : la variable `LOMI_API_BASE` du `.env` (aucun code), et
   `PREFIXE_CLE_TEST` dans `saas/lomi.py` si le préfixe des clés de test diffère.
4. **`lomi_environment` de l'enveloppe** : valeurs lues `sandbox`/`test` et
   `production`/`live`. Une contradiction avec `LOMI_ENV` est seulement
   journalisée. Où ajuster : `environnement_annonce` dans `saas/lomi.py`.

Une fois les vraies réponses vues, consigner les chemins et champs constatés,
ajouter un test avec la réponse réelle (sans clé), et retirer le commentaire
« À confirmer » du point vérifié.

## Mise en service, étape par étape

1. Déployer le code avec `BILLING_PROVIDER=geniuspay` dans le `.env` du serveur.
   Rien ne change pour les clients.
2. Poser dans le `.env` du serveur `LOMI_SECRET_KEY` (clé de test),
   `LOMI_WEBHOOK_SECRET` et `LOMI_ENV=sandbox`. `docker compose up -d api`.
3. Dans le tableau de bord lomi : enregistrer le webhook
   `https://wapy.pro/webhook/lomi`, copier le secret `whsec_...` dans
   `LOMI_WEBHOOK_SECRET`. Activer MTN.
4. Test sandbox : `BILLING_PROVIDER=lomi` et `LOMI_SANDBOX_TENANTS=<numéro de
   l'établissement de test>`, puis `docker compose up -d api`. Pendant le test,
   les clients réels continuent de payer via GeniusPay (ils ne sont pas dans la
   liste). Faire avec l'établissement de test :
   - paiement normal : checkout, webhook, abonnement activé ;
   - webhook rejoué (depuis le tableau de bord lomi) : aucun second effet ;
   - paiement dont le webhook est bloqué : le rattrapage doit l'ACTIVER en
     5 à 7 minutes.
5. Retour après le test : `BILLING_PROVIDER=geniuspay`, `LOMI_SANDBOX_TENANTS=`
   vide, `docker compose up -d api`. Garder les clés sandbox tant que des lignes
   sandbox sont en attente (voir étape 7).
6. Vérifier les quatre points non confirmés ci-dessus et ajuster le code si
   besoin. Relancer la suite de tests.
7. Seulement ensuite : clés live, `LOMI_ENV=live`, `LOMI_API_BASE=https://...`,
   nouveau `whsec_...` si lomi en fournit un pour le live, puis
   `BILLING_PROVIDER=lomi` (ou vide) et `docker compose up -d api`. Les lignes
   sandbox encore en attente ne sont plus jamais conclues (alerte « autre
   environnement ») : les clore à la main,
   `UPDATE payments SET status='expired' WHERE provider='lomi' AND environnement='sandbox' AND status='pending';`
8. Repli à tout moment : `BILLING_PROVIDER=geniuspay` puis
   `docker compose up -d api`. GARDER les clés lomi pendant le repli : les
   paiements lomi déjà ouverts restent relus par le rattrapage et le webhook.
   Avant de retirer les clés, vérifier que
   `SELECT count(*) FROM payments WHERE provider='lomi' AND status='pending';`
   vaut 0. Sinon : alerte quotidienne « clés absentes ou incohérentes ».

## Alertes Telegram

| Alerte | Quoi faire |
|---|---|
| Paiement lomi non rapproché | Le webhook ne correspond à aucune ligne Wapy. Chercher le paiement dans lomi ; si c'est un client, activer à la main. |
| Paiement lomi : succès signé non conclu | lomi annonce un succès mais la relecture échoue ou ne conclut pas (`held`, statut inconnu, relecture incomplète, lomi injoignable). Le client a peut-être payé. Une alerte par paiement et par jour. Vérifier dans lomi. |
| Paiement à vérifier : anomalie | Montant, devise, référence ou session différents ; plan actuel déjà égal ou supérieur ; aucun abonnement actif ; plan inconnu. Rien n'est appliqué : rembourser ou créditer à la main. |
| Paiement à vérifier : deja_inclus | Option déjà incluse dans la formule du client. Rembourser, ou créditer. |
| Paiement à vérifier : relecture incomplète (indetermine) | lomi n'a pas donné la référence ou la session, le montant ou la devise de la transaction. La ligne reste en attente et est relue ; si l'alerte persiste, regarder le paiement chez lomi. Peut signaler un champ à corriger dans `lire_paiement_verifie`. |
| Paiement lomi : signaux contradictoires | Succès annoncé, échec relu sur la transaction (webhook), ou ligne fermée par le rattrapage après un succès signé (« client peut-être payé »). Rien d'appliqué : vérifier dans lomi. |
| Paiement lomi : double débit possible | Une ligne déjà traitée, une autre transaction (certaine) signalée. Vérifier dans lomi et rembourser si besoin. |
| Paiement lomi d'un autre environnement | Ligne ouverte en sandbox lue en live (ou l'inverse, ou sans environnement). Une alerte par ligne. Vérifier dans le tableau de bord de l'environnement de la ligne, puis activer, rembourser ou clore à la main. |
| Facturation lomi : clés absentes ou incohérentes | Des paiements lomi attendent mais lomi n'est plus configuré : remettre les clés. Une alerte par jour. |
| Paiement à vérifier : remboursé / `REFUND_*` / `DISPUTE_*` | Informatif. Décider à la main (couper l'accès ou non). |
| Paiement à vérifier : en attente depuis plus de 24 h | Le client a peut-être payé mais la relecture échoue. Vérifier dans lomi, activer ou rembourser à la main. Une alerte par jour au plus. |
| Paiement à vérifier : rattrapage lomi impossible | 3 erreurs de suite sur une ligne (quel que soit son âge), ou conflit d'unicité en base. Une alerte par ligne et par jour. Vérifier dans lomi, regarder les logs de l'API. |
| Paiement lomi non enregistré / invérifiable | Conflit en base ou aucun identifiant à relire. Vérifier à la main dans lomi. |

## Notes d'exploitation

- Le rattrapage tourne avec la boucle de supervision, environ toutes les
  2 minutes. Il ne touche une ligne qu'après 5 minutes, pour laisser le webhook
  arriver d'abord. Une erreur du rattrapage n'empêche pas le reste de la boucle.
- Cadence de relecture par ligne : à chaque cycle la première heure, puis toutes les
  5 minutes jusqu'à 24 h, puis toutes les heures.
- Seule la transaction décide. Une session seule ne ferme jamais une ligne, sauf
  une session expirée sans aucune transaction connue, au-delà de 2 h.
- Une ligne sans identifiant lomi (création jamais aboutie) expire à 24 h, sans
  relecture.
- Au-delà de 24 h, une transaction encore `pending` expire la ligne. Un paiement
  peut-être réglé mais illisible n'est jamais expiré : il reste en attente et
  l'opérateur est alerté une fois par jour.
- Au plus 5 paiements lomi en attente de moins de 24 h par établissement ; au-delà,
  « Un paiement est déjà en cours » (429).
- Re-juger une ligne `anomalie` après correction d'un format dans le code :
  `UPDATE payments SET status='pending' WHERE id=...;` puis le rattrapage la relit.
- Les journaux de l'API ne contiennent ni clé ni corps de webhook.
