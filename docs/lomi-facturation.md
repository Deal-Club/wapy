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
  attente ; non rapproché, il n'est que journalisé). `REFUND_*` et `DISPUTE_*` :
  alerte Telegram seulement, aucun changement automatique.
- Toute erreur de relecture (lomi injoignable, réponse inattendue, autre
  transaction que celle demandée, erreur interne) : 500, événement non noté
  (lomi rejoue), alerte « succès signé non conclu ».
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

## Formats confirmés sur le sandbox, 27/10/2026

Vus sur le premier paiement réel (MTN, 9 900 XOF, établissement de test). Ils
priment sur la documentation de lomi ; les réponses complètes (sans données
personnelles) servent de fixtures dans `tests/saas/lomi_reel.py`. Le code les
marque `# Confirmé sur le sandbox (27/10/2026)`.

- **Création** `POST /checkout-sessions` (201) : l'identifiant est
  `checkout_session_id` (et non `id`), avec `checkout_url`, `amount`,
  `currency_code`, `expires_at`, `environment` (« test »).
- **Session** `GET /checkout-sessions/{checkout_session_id}` (200) : `status`
  (« completed »), `amount`, `currency_code`, notre `metadata.wapy_ref`. **Aucun
  identifiant de transaction.** La session reste une simple vérification
  (existence, référence) : elle ne prouve jamais un paiement.
- **Transaction** `GET /transactions/{transaction_id}` (200) : `transaction_id`,
  `status` (« completed »), `currency_code`, `environment` (« test » en sandbox),
  `gross_amount`, `net_amount`, `fee_amount`. **Ni `amount` ni `wapy_ref`.** Le
  lien vers notre ligne est `metadata.checkoutSessionId`, égal à
  `payments.provider_session_id`.
- **Frais à la charge du client** : `gross_amount` = prix + frais lomi (10 359
  pour 9 900) ; `net_amount` = ce que Wapy reçoit, notre prix à l'arrondi près
  (9 900.02). Wapy accepte le net à 1 XOF près, ou un brut égal au prix (lomi sans
  frais). Tout autre montant : `anomalie`.
- **Liste** `GET /transactions?limit=N` (200) : `{"object": "list", "data": [...],
  "has_more": ..., "next_cursor": ..., "limit": N}`. Les filtres de session
  (`checkout_session_id`, `checkoutSessionId`, `session_id`) sont ignorés par
  lomi : Wapy filtre lui-même sur `metadata.checkoutSessionId` (et sur
  `transaction_type` = « payment »). Relecture par session (rattrapage, ou webhook
  sans transaction) : la session, puis au plus 3 pages de 50 transactions,
  dédoublonnées par `transaction_id` (une page rendue deux fois n'est jamais un
  double paiement) ; priorité completed > held > pending > autres ; deux
  transactions `completed` DISTINCTES pour une session : rien n'est activé, alerte
  « relecture incomplète » ; aucune : la ligne reste en attente.
- **Recherche tronquée** : 3 pages lues et `has_more` encore vrai (ou curseur
  absent ou répété) : « rien trouvé » n'y vaut jamais « rien chez lomi ». La ligne
  n'est ni fermée ni expirée sur cette base ; alerte « recherche incomplète », une
  fois par ligne et par jour.
- **Nouvel essai dans la même session** : un échec (`failed`, `expired`) lu sur une
  transaction trouvée par la session ne ferme la ligne que si la session est
  terminée (échouée, annulée, expirée) ou si la ligne a plus de 24 h ; tant que la
  session est ouverte, le client peut réessayer. Le webhook `PAYMENT_FAILED`
  n'écrit toujours rien.
- **Session payée sans transaction** : session `completed` mais aucune transaction
  trouvée (recherche complète ou tronquée) : jamais d'activation ; après 30 min,
  alerte « session payée, transaction introuvable », une fois par ligne et par jour.
- **Remboursements** : `refunded_amount` (0 sur le paiement réel). Une transaction
  `completed` avec un montant remboursé > 0, ou illisible, n'active jamais :
  alerte « transaction remboursée en partie : décision manuelle », la ligne reste
  en attente.
- **Lecture par identifiant** : la transaction rendue doit être celle demandée
  (sinon erreur, rien n'est noté) et de type « payment » (type absent toléré).
- **Webhook** `PAYMENT_SUCCEEDED` : un `id` d'enveloppe et l'identifiant de
  transaction, mais ni notre `wapy_ref` ni de session lisibles. Wapy relit alors
  la transaction et retrouve la ligne par `metadata.checkoutSessionId` (une seule
  relecture, qui sert aussi à décider).
- **Environnement** : `lomi_environment` de l'enveloppe vaut « production » pour
  une transaction de test. Ce champ n'est **pas fiable** : seulement journalisé.
  La vérité est `environment` de la transaction relue : « test » ou « sandbox »
  attendu avec `LOMI_ENV=sandbox`, « live » ou « production » avec
  `LOMI_ENV=live` ; l'autre famille donne `anomalie` (une transaction de test
  n'active jamais en live, ni l'inverse) ; une valeur inconnue, `relecture
  incomplète`.

## Points encore non confirmés

Chacun porte un commentaire `# À confirmer` dans le code. À vérifier avant tout
usage live :

1. **Adresse live et préfixe de clé** : `LOMI_API_BASE`, et le préfixe des clés live.
   Où ajuster : la variable `LOMI_API_BASE` du `.env` (aucun code), et
   `PREFIXE_CLE_TEST` dans `saas/lomi.py` si le préfixe des clés de test diffère.
2. **Valeurs d'environnement en live** : `environment` d'une transaction live
   (supposé « live » ou « production »). Où ajuster : `_ENV_TRANSACTION` dans
   `saas/paiement.py`.
3. **Sessions abandonnées** : statut d'une session jamais payée ou expirée, et
   statuts autres que « completed » (table `_STATUTS` de `saas/lomi.py`).
4. **Pagination de la liste** : nom du paramètre de page suivante (supposé
   `cursor`, valeur de `next_cursor`) et ordre de la liste (plus récentes
   d'abord, supposé). À vérifier avec `GET /transactions?limit=2`, puis
   `GET /transactions?limit=2&cursor=<next_cursor>` : la seconde page doit
   donner deux AUTRES transactions, plus anciennes. Où ajuster :
   `_transactions_de_session` dans `saas/lomi.py`. Si le paramètre est faux, la
   même page revient (dédoublonnée, sans faux double paiement) et la recherche est
   tronquée : la ligne reste en attente, alerte « recherche incomplète ».
   Sont aussi à observer : la reprise d'un paiement échoué dans la même session
   (nouvelle transaction ? même session ?) et l'effet d'un remboursement sur la
   transaction (`status`, `refunded_amount`).
5. **Emplacement exact des champs du webhook** dans `data` : où ajuster,
   `extraire_identifiants` dans `saas/lomi.py`.

Une fois la vraie réponse vue, consigner le format constaté, ajouter un test avec
la réponse réelle (sans clé ni donnée personnelle), et remplacer le commentaire
« À confirmer » par « Confirmé sur le sandbox ».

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
6. Vérifier les points encore non confirmés ci-dessus et ajuster le code si
   besoin. Relancer la suite de tests.
7. Seulement ensuite : clés live, `LOMI_ENV=live`, `LOMI_API_BASE=https://...`,
   nouveau `whsec_...` si lomi en fournit un pour le live, puis
   `BILLING_PROVIDER=lomi` (ou vide) et `docker compose up -d api`. Les lignes
   sandbox encore en attente ne sont plus jamais conclues (alerte « autre
   environnement ») : les clore à la main,
   `UPDATE payments SET status='expired' WHERE provider='lomi' AND environnement='sandbox' AND status='pending';`
   DÉSACTIVER le webhook du sandbox dans le tableau de bord lomi : si lomi garde le
   même `whsec_...`, un événement sandbox signé passe la signature sous
   `LOMI_ENV=live`, sa transaction est relue sur l'API live (404) : 500 et alerte
   « succès signé non conclu » à chaque rejeu, jusqu'à ce que ce webhook soit coupé.
8. Repli à tout moment : `BILLING_PROVIDER=geniuspay` puis
   `docker compose up -d api`. GARDER les clés lomi pendant le repli : les
   paiements lomi déjà ouverts restent relus par le rattrapage et le webhook.
   Avant de retirer les clés, vérifier que
   `SELECT count(*) FROM payments WHERE provider='lomi' AND status='pending';`
   vaut 0. Sinon : alerte quotidienne « clés absentes ou incohérentes ».

## Alertes Telegram

| Alerte | Quoi faire |
|---|---|
| Paiement lomi non rapproché | Un succès (`PAYMENT_SUCCEEDED`) ne correspond à aucune ligne Wapy, même après relecture de sa transaction (la session lue est alors indiquée). Un identifiant manquant s'affiche « absent ». Chercher le paiement dans lomi ; si c'est un client, activer à la main. Un `PAYMENT_FAILED` non rapproché n'est que journalisé (INFO). |
| Paiement à vérifier : session payée, transaction introuvable | lomi montre la session `completed` mais aucune transaction de paiement n'a été trouvée (après 30 min). Rien n'est activé. Une alerte par ligne et par jour. Vérifier dans lomi, activer ou rembourser à la main. |
| Paiement à vérifier : recherche incomplète | La liste des transactions n'a été lue qu'en partie (3 pages) sans transaction concluante pour la session. Ni fermée ni expirée. Une alerte par ligne et par jour. Vérifier dans lomi ; si cela dure, voir le point 4 des points non confirmés. |
| Paiement lomi : succès signé non conclu | lomi annonce un succès mais la relecture échoue ou ne conclut pas (`held`, statut inconnu, relecture incomplète, lomi injoignable, y compris la relecture de la transaction qui sert à retrouver la ligne). Le client a peut-être payé. Une alerte par paiement (ou par transaction) et par jour. Vérifier dans lomi. |
| Paiement à vérifier : anomalie | Montant (net à plus d'1 XOF du prix et brut différent), devise, référence, session, référence de la session ou environnement de la transaction différents ; plan actuel déjà égal ou supérieur ; aucun abonnement actif ; plan inconnu. Rien n'est appliqué : rembourser ou créditer à la main. |
| Paiement à vérifier : deja_inclus | Option déjà incluse dans la formule du client. Rembourser, ou créditer. |
| Paiement à vérifier : relecture incomplète (indetermine) | lomi n'a pas donné la référence ou la session, le montant ou la devise de la transaction, ou un environnement inconnu ; ou lomi montre plusieurs transactions `completed` distinctes pour la même session (double paiement possible : vérifier et rembourser) ; ou la transaction est remboursée en partie (« décision manuelle » : activer ou non à la main). La ligne reste en attente et est relue ; si l'alerte persiste, regarder le paiement chez lomi. Peut signaler un champ à corriger dans `lire_paiement_verifie`. |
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
- Seule la transaction décide. Une ligne sans transaction connue est relue par sa
  session (existence, référence) puis par la liste des transactions (jusqu'à
  4 appels à lomi par ligne et par cycle). Une session seule ne ferme jamais une
  ligne, sauf une session expirée sans aucune transaction trouvée (liste lue
  jusqu'au bout), au-delà de 2 h ; elle n'active jamais. Une recherche tronquée
  ne ferme ni n'expire jamais une ligne.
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

## Tests de concurrence PostgreSQL

`tests/saas/test_paiement_postgres.py` rejoue sur un vrai PostgreSQL ce que la suite
ordinaire (SQLite) ne fait qu'émuler : `FOR UPDATE SKIP LOCKED` dans
`paiement._verrouiller`, webhook et rattrapage en même temps sur la même ligne,
conflit d'unicité sur `webhook_events`, contraintes uniques de `payments`, et les
migrations Alembic depuis une base vide comme depuis l'ancienne production. Sans
`WAPY_TEST_PG_URL`, tous ces tests sont ignorés (la suite normale ne change pas).

Chaque test crée son propre schéma jetable dans la base indiquée (`search_path`
limité à lui), puis le supprime : il faut le droit `CREATE` sur la base, et rien
d'autre n'y est touché. Ne jamais viser la base de production : utiliser un
PostgreSQL jetable.

Sur le VPS, sans toucher aux conteneurs de production (PostgreSQL 16 jetable, sur un
réseau Docker interne, tests dans un conteneur jetable de l'image `deploy-api`, qui
contient déjà pytest) :

```bash
# Copie du dépôt (sans web, docs, secrets) dans /tmp/zz-pgtest-wapy.XXXX, puis :
PW=$(openssl rand -hex 18)
docker network create --internal zz-pgtest-wapy-net
docker run -d --name zz-pgtest-wapy --network zz-pgtest-wapy-net \
  -e POSTGRES_PASSWORD=$PW -e POSTGRES_DB=pgtest --tmpfs /var/lib/postgresql/data postgres:16
docker run --rm --network zz-pgtest-wapy-net -v /tmp/zz-pgtest-wapy.XXXX:/work:ro -w /work \
  -e WAPY_TEST_PG_URL=postgresql://postgres:$PW@zz-pgtest-wapy:5432/pgtest \
  -e JWT_SECRET=$(openssl rand -hex 24) -e MEDIA_DIR=/tmp/media -e PYTHONDONTWRITEBYTECODE=1 \
  --entrypoint python deploy-api -m pytest tests/saas/test_paiement_postgres.py \
  -q -s -p no:warnings -p no:cacheprovider
# Nettoyage, toujours :
docker rm -f zz-pgtest-wapy; docker network rm zz-pgtest-wapy-net; rm -rf /tmp/zz-pgtest-wapy.XXXX
docker ps -a | grep zz-pgtest   # doit être vide
```

Les lignes `[pg]` de la sortie (`-s`) résument chaque course (qui a activé, codes
du webhook, issues). Chaque course est rejouée 20 fois sur des lignes neuves ;
`-e WAPY_TEST_PG_TOURS=200` en rejoue davantage. Résultat du 27/10/2026 (PostgreSQL 16.15) : 13 tests passent,
2 sont `xfail` : deux paiements DIFFÉRENTS du même établissement activés en même
temps perdent une mise à jour de l'abonnement (option ou période), voir la raison
du `xfail` dans le fichier de test.
