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
| `LOMI_SECRET_KEY` | Clé secrète lomi : `lomi_sk_test_...` en test (sandbox), `lomi_sk_...` en live. La clé choisit l'environnement chez lomi. |
| `LOMI_WEBHOOK_SECRET` | Secret de signature des webhooks (`whsec_...`). |
| `LOMI_ENV` | `sandbox` (défaut) ou `live`. |
| `LOMI_API_BASE` | Adresse de l'API live. Vide : `https://api.lomi.africa` (confirmé par le support lomi). Si posée, `https://` seulement. Ignorée en sandbox (`https://sandbox.api.lomi.africa`). |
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
- live : la clé doit commencer par `lomi_sk_` mais pas par `lomi_sk_test_`, et
  l'adresse (`LOMI_API_BASE`, à défaut `https://api.lomi.africa`) doit commencer
  par `https://`.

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
  `gross_amount`, `net_amount`, `fee_amount`, `refunded_amount`. **Pas
  d'`amount`.** Paiement MTN (`provider_code` « MTN ») : le lien vers notre ligne est
  `metadata.checkoutSessionId`, égal à `payments.provider_session_id`, sans
  `wapy_ref`.
- **Paiement par carte** (second paiement réel, 27/10/2026 : une option de 3 000 XOF,
  carte Visa de test internationale) : `provider_code` « STRIPE »,
  `payment_method_code` « CARDS », `fee_subcategory` « cards » ; `metadata` porte
  NOTRE `wapy_ref` et AUCUN `checkoutSessionId` (l'inverse de MTN), plus
  `is_international_card`, `intl_fee_percentage` (2), `applied_intl_fee` (68.08),
  `original_fee_amount` (403.18). Brut 3 404, frais 471.26, net 2 932.74. Les deux
  rattachements (référence OU session) valent partout.
- **Où se trouve quoi** : dans la liste (`GET /transactions?...`), les entrées portent
  `metadata` (référence pour la carte, session pour MTN) mais `environment` y vaut
  NULL ; seule la lecture par identifiant (`GET /transactions/{id}`) porte
  `environment`, toutes les métadonnées et `refunded_amount`. Wapy ne se sert donc de
  la liste que pour trouver l'identifiant, puis RELIT la transaction par identifiant :
  c'est cette relecture qui décide.

### Modèle de frais lomi et contrôle du montant

D'après le tableau de bord lomi du 27/10/2026, page « Frais », plan « Tarification
standard » (F CFA ; à revérifier si le plan change) :

| Catégorie | Opération | Frais |
|---|---|---|
| Transactions | Mobile Money | 2,5 % + 200 |
| Transactions | Cartes de crédit | 4,5 % + 250 |
| En personne | TPE (POS) | 2 % |
| En personne | Tap to Pay | 4,5 % + 250 |
| Retraits | Mobile Money | gratuit |
| Retraits | Banque bénéficiaire (UEMOA) | 2 % |
| Retraits | Mobile Money bénéficiaire | 2 % |
| Retraits | Banque internationale | 1 % + 3 500 |
| Retraits | Banque locale (UEMOA) | 1 500 |
| Retraits | Règlement instantané Nitro | 2 % |
| Autres | Remboursement total | gratuit |
| Autres | Remboursement partiel | 2 % |
| Autres | Caution carte | 1 000 |
| Autres | Conversion de devise | 3 % |
| Autres | Rétrofacturation (chargeback) | 10 000 |

Formule constatée sur les paiements réels : le client paie le brut
`(prix + fixe) / (1 − pourcentage)`, arrondi à l'entier supérieur.

- MTN : (9 900 + 200) / (1 − 0,025) = 10 358,97 -> 10 359 ; frais 458,98 ; net 9 900,02.
- Carte : (3 000 + 250) / (1 − 0,045) ≈ 3 403,1 -> 3 404 ; frais standard 403,18.

Pour MTN et une carte nationale, Wapy reçoit donc le prix (à quelques centimes près).
Une carte INTERNATIONALE ajoute un surcoût de 2 % à la charge du marchand
(`intl_fee_percentage` 2, `applied_intl_fee` 68,08 ; ce surcoût n'apparaît pas dans
le tableau ci-dessus) : d'où un net de 2 932,74 pour un prix de 3 000 (−2,2 %). C'est un coût pour
Wapy, pas un paiement insuffisant ; une rétrofacturation coûte 10 000 F CFA (risque
propre aux cartes).

**Règle du montant** (contrôle d'activation, sur le BRUT payé par le client) : une
transaction `completed` en XOF est conforme si `gross_amount` est présent et
`prix <= brut <= 1,5 × prix + 1000` (au-delà : `anomalie`, alerte, décision humaine ;
en deçà : `anomalie`, le client a payé moins que le prix). Sans brut, le net à 1 XOF
près du prix en tient lieu (ancienne règle) ; sans brut ni net : `relecture
incomplète`. Un net inférieur au prix (frais lomi supérieurs au surcoût payé) n'est
qu'un journal INFO « frais lomi supérieurs au surcoût payé », sans alerte.
- **Liste** `GET /transactions?limit=N` (200) : `{"object": "list", "data": [...],
  "has_more": ..., "next_cursor": ..., "limit": N}`. Les filtres de session
  (`checkout_session_id`, `checkoutSessionId`, `session_id`) sont ignorés par
  lomi (confirmé par le support : ils n'existent pas). Relecture par session
  (rattrapage, ou webhook sans transaction) : la session, puis
  `GET /transactions?status=completed&type=payment&startDate=<création de la ligne
  moins 5 min>&limit=50`, au plus 3 pages ; Wapy revérifie lui-même statut, type
  (« payment ») et le rattachement : une entrée est celle de la ligne si
  `metadata.checkoutSessionId` est sa session (MTN) OU si `metadata.wapy_ref` est sa
  référence (carte) ; une référence vide ne correspond jamais (un filtre ignoré ne
  change que le nombre d'entrées lues). La transaction trouvée est relue par
  identifiant, qui décide. Confirmé sur le sandbox (27/10/2026) : `startDate` au
  format `AAAA-MM-JJTHH:MM:SSZ` avec `status=completed&type=payment` rend 200 et la
  bonne transaction ; `cursor=<next_cursor>` pagine (pages distinctes, `has_more`
  faux à la dernière) ; la liste va des plus récentes aux plus anciennes
  (`created_at` décroissant). Une seconde liste, sans filtre de statut, seulement si
  aucun `completed` n'est trouvé, que la session n'est pas payée, et qu'elle est
  échouée/annulée ou que la ligne a plus de 2 h : c'est là qu'une transaction
  `held`, `pending` ou `failed` change la décision (une `held` ou `pending` empêche
  la règle des 2 h de fermer une session expirée). Entrées dédoublonnées par `transaction_id`
  (une page rendue deux fois n'est jamais un double paiement ; à rang égal, la copie
  la plus restrictive, par exemple le remboursement le plus élevé) ; priorité
  completed > held > pending > autres ; deux transactions `completed` DISTINCTES pour
  une session : rien n'est activé, alerte « relecture incomplète » ; aucune : la
  ligne reste en attente. Une entrée datée (`created_at`) de plus d'une heure avant
  la ligne arrête la pagination (recherche complète) ; une entrée `completed` sans
  identifiant n'est jamais choisie mais empêche toute fermeture sur un échec.
- **Recherche tronquée** : 3 pages lues et `has_more` encore vrai (ou curseur
  absent ou répété) : « rien trouvé » n'y vaut jamais « rien chez lomi ». La ligne
  n'est ni fermée ni expirée sur cette base, sauf si lomi dit lui-même la session
  terminée (expirée, échouée, annulée), que la ligne a plus de 24 h et qu'aucune
  transaction retenue (`held`) n'a été vue : elle expire alors, avec une alerte
  (regroupée par cycle). Les autres lignes tronquées (60 min ou plus, ou session
  terminée) sont regroupées dans un récapitulatif « recherche incomplète », un par
  jour au plus ; une ligne de 24 h ou plus tronquée APRÈS le récapitulatif du jour a
  l'alerte ordinaire « en attente depuis plus de 24 h » ; jamais d'alerte pour une
  session ouverte de moins de 60 min. Avec la liste des plus récentes d'abord et un
  `startDate` seul, une ligne plus ancienne qu'environ 150 paiements `completed` est
  toujours tronquée : une session payée garde son alerte propre et une session
  terminée expire avec une alerte. Un `endDate` (création + durée de vie de la
  session + marge) pourra être ajouté une fois cette durée vérifiée.
- **Session terminée, transaction en cours** : session expirée, échouée ou annulée
  mais une transaction `held` ou `pending` (vue dans la seconde liste) : la ligne
  n'est pas fermée par la règle des 2 h ; alerte « session terminée chez lomi,
  transaction en cours », une fois par ligne et par jour. À 24 h, une transaction
  encore `pending` expire la ligne (règle d'avant ; un webhook tardif peut encore
  l'activer, une ligne `expired` n'étant pas tranchée) ; une `held` la garde.
- **Nouvel essai dans la même session** : un échec (`failed`, `expired`) lu sur une
  transaction trouvée par la session ne ferme la ligne que si la session est
  terminée (échouée, annulée, expirée) ou si la ligne a plus de 24 h ; tant que la
  session est ouverte, le client peut réessayer. Le webhook `PAYMENT_FAILED`
  n'écrit toujours rien.
- **Session payée** : quand lomi dit la session `completed`, la ligne n'est JAMAIS
  fermée ni expirée, à tout âge et quel que soit l'état des transactions lues (un
  premier essai échoué, un second réussi mais invisible ou au webhook perdu). Si la
  transaction choisie n'est pas `completed` (ou s'il n'y en a aucune) : jamais
  d'activation ; alerte durable « session payée côté lomi mais transaction completed
  introuvable », une fois par ligne et par jour, quand le constat a été fait sur
  deux lectures de suite et 30 min au moins après la première comme après la
  création de la ligne (contre le retard de la liste).
- **Remboursements** : `refunded_amount` (0 sur le paiement réel). Une transaction
  `completed` avec un montant remboursé > 0 n'active jamais : alerte « transaction
  remboursée en partie : décision manuelle » ; montant remboursé illisible :
  alerte « montant remboursé illisible : décision manuelle » (alerte propre). La
  ligne reste en attente.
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

## Confirmé par le support lomi (27/10/2026)

1. `checkout_session_id` est le nom définitif de l'identifiant de session.
2. `GET /transactions` n'accepte QUE les filtres `provider`, `status`, `type`,
   `currency`, `paymentMethod`, `startDate`, `endDate` : pas de filtre de session.
   Conseil de lomi : garder le `transaction_id` du webhook et lire
   `GET /transactions/{transaction_id}` ; `GET /checkout-sessions/{checkout_session_id}`
   donne le statut de la session (et `subscription_id`). Wapy relit donc par la
   transaction dès qu'il la connaît, et sinon interroge la liste filtrée
   (`status=completed&type=payment&startDate=...`, voir « Liste » ci-dessus), en
   revérifiant tout lui-même.
3. Limites de débit : 6000 requêtes par 15 minutes, par clé et par point d'accès ;
   120 créations de paiement (`POST /checkout-sessions`) par minute. Au-delà :
   HTTP 429 avec `Retry-After`. Wapy lève alors une erreur « limite de débit lomi
   (429) » (délai lu prudemment, 300 s au plus) : le webhook répond 500 (lomi
   rejoue) avec l'alerte habituelle ; le rattrapage interrompt son cycle, ne relit
   rien avant la fin du délai et ne compte pas ce 429 comme une erreur de ligne
   (aucune escalade « rattrapage impossible »).
4. `environment` de la transaction (« test » ou « live ») fait référence ;
   `lomi_environment` de l'enveloppe décrit le processus émetteur et vaut
   « production » même pour un paiement de test (seulement journalisé).
5. Adresse live : `https://api.lomi.africa` (défaut de `LOMI_API_BASE` en live) ;
   clés live `lomi_sk_...`, clés de test `lomi_sk_test_...` ; la CLÉ choisit
   l'environnement (l'adresse live avec une clé de test, c'est le test). L'adresse
   sandbox `https://sandbox.api.lomi.africa` ne change pas.
6. Incident : l'API lomi a été injoignable le 27/10/2026 d'environ 10 h 30 à
   11 h 12 UTC (côté lomi, pas un blocage de compte ni d'adresse IP). Voir
   « Dépannage ».

## Points encore non confirmés

Chacun porte un commentaire `# À confirmer` dans le code. À vérifier avant tout
usage live :

1. **Sessions abandonnées** : statut d'une session jamais payée ou expirée, et
   statuts autres que « completed » (table `_STATUTS` de `saas/lomi.py`).
2. **Reprise et remboursement** : la reprise d'un paiement échoué dans la même
   session (nouvelle transaction ? même session ?) et l'effet d'un remboursement
   sur la transaction (`status`, `refunded_amount`) restent à observer.
3. **Emplacement exact des champs du webhook** dans `data` : où ajuster,
   `extraire_identifiants` dans `saas/lomi.py`.

Confirmés depuis (27/10/2026, API réelle) et retirés de cette liste : format de
`startDate`, paramètre `cursor`, ordre de la liste (voir « Liste » ci-dessus).

À faire (différé) : l'ordre des verrous de `health.enforce_subscriptions` et de
`relance` (établissement, puis paiement ?) n'est pas aligné sur celui des
activations (ligne de paiement, puis établissement) ; PostgreSQL détecterait un
interblocage et annulerait l'un des deux (aucun mauvais résultat), à aligner.

À faire (différé) : le webhook GeniusPay (`async`) fait son travail en base de façon
synchrone ; depuis les verrous (ligne de paiement, établissement), une livraison qui
en chevauche une autre attend son verrou dans la boucle d'événements. À passer dans
un pool de fils (`run_in_threadpool`, comme le webhook lomi), avec un `lock_timeout`.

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
7. Seulement ensuite : clé live (`lomi_sk_...`), `LOMI_ENV=live` (`LOMI_API_BASE`
   vide : `https://api.lomi.africa`), nouveau `whsec_...` si lomi en fournit un pour
   le live, puis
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
9. Après une décision manuelle (activation ou remboursement à la main), clore la
   ligne : `UPDATE payments SET status='completed' WHERE id=…;` (ou
   `status='refunded'`, ou `status='failed'`). Sinon le rattrapage peut activer
   en plus quand la transaction devient lisible (jusqu'à 60 jours pour un seul
   paiement : la période manuelle, puis celle du rattrapage).

## Alertes Telegram

| Alerte | Quoi faire |
|---|---|
| Paiement lomi non rapproché | Un succès (`PAYMENT_SUCCEEDED`) ne correspond à aucune ligne Wapy, même après relecture de sa transaction (la session lue est alors indiquée). Un identifiant manquant s'affiche « absent ». Chercher le paiement dans lomi ; si c'est un client, activer à la main. Un `PAYMENT_FAILED` non rapproché n'est que journalisé (INFO). |
| Paiement à vérifier : session payée côté lomi mais transaction completed introuvable | lomi montre la session `completed` mais la transaction lue n'est pas `completed` (premier essai échoué, second invisible ou au webhook perdu), ou aucune n'est trouvée ; constaté sur deux lectures de suite, 30 min au moins après la première. Rien n'est activé, la ligne n'est jamais fermée ni expirée. Une alerte par ligne et par jour. Vérifier dans lomi, activer ou rembourser à la main, puis clore la ligne (étape 9). |
| Paiement lomi : recherche incomplète (récapitulatif) | Des lignes (60 min ou plus, ou session terminée) ont été relues sans transaction concluante, la liste n'ayant été lue qu'en partie (3 pages). Nombre et 10 numéros au plus ; un récapitulatif par jour. Ni fermées ni expirées (sauf la règle ci-dessous). Une ligne de 24 h ou plus tronquée après le récapitulatif du jour a l'alerte « en attente depuis plus de 24 h ». Si cela dure : la ligne est plus ancienne qu'environ 150 paiements (voir « Recherche tronquée »). |
| Paiement à vérifier : session terminée chez lomi, transaction en cours | Session expirée, échouée ou annulée, mais transaction `held` ou `pending` : la ligne n'est pas fermée. Une alerte par ligne et par jour. Vérifier dans lomi : activer si le paiement aboutit, sinon rembourser ou clore la ligne (étape 9). |
| Facturation lomi : limite de débit lomi persistante | lomi répond 429 depuis 1 h au moins (horloge, depuis le premier 429 ; ou 15 cycles interrompus de suite) sans lecture réussie de l'une des lignes concernées entre-temps : lectures suspendues ; nombre de paiements en attente qui reçoivent le 429, et total en attente (date affichée si la suspension a commencé la veille). L'épisode finit dès qu'une de ses lignes se relit sans 429, ou qu'aucune n'est plus en attente (close par le webhook, expirée). Une alerte par jour. Chercher qui consomme la clé (voir « Dépannage »). |
| Paiement lomi : ligne(s) expirée(s), session lomi terminée | lomi dit la session expirée, échouée ou annulée et la ligne a plus de 24 h sans transaction completed : recherche tronquée (règle (b)), ou transaction restée `pending` (règle des 24 h, après les alertes « transaction en cours »). La ligne est expirée (une alerte par cycle qui en expire, numéros seulement). Rien n'a été activé. Si un client a malgré tout payé, vérifier dans lomi et activer à la main. |
| Rattrapage lomi saturé | Plus de lignes à relire qu'un cycle n'en sert (20 par cycle, budget de 30 s, ou plus de 2000 en attente). Toutes restent relues, les jamais relues d'abord, mais plus lentement. Une alerte par jour : chercher pourquoi tant de paiements restent en attente. |
| Paiement lomi : succès signé non conclu | lomi annonce un succès mais la relecture échoue ou ne conclut pas (`held`, statut inconnu, relecture incomplète, lomi injoignable, y compris la relecture de la transaction qui sert à retrouver la ligne). Le client a peut-être payé. Une alerte par paiement (ou par transaction) et par jour. Vérifier dans lomi. |
| Paiement à vérifier : anomalie | Montant (brut payé sous le prix ou au-delà de 1,5 × prix + 1000 ; sans brut, net à plus d'1 XOF du prix), devise, référence, session, référence de la session ou environnement de la transaction différents ; plan actuel déjà égal ou supérieur ; aucun abonnement actif ; plan inconnu. Rien n'est appliqué : rembourser ou créditer à la main. |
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
  session (existence, référence) puis par la liste filtrée des transactions
  (d'ordinaire 2 appels à lomi ; 7 au plus avec la seconde liste). Une session
  seule ne ferme jamais une ligne, sauf une session expirée sans transaction
  (ni `completed`, ni `held`, ni `pending` : seconde liste lue, liste lue jusqu'au
  bout), au-delà de 2 h ; elle n'active jamais. Une session payée (`completed`) ne laisse jamais fermer ni expirer la
  ligne. Une recherche tronquée ne ferme ni n'expire une ligne, sauf session
  terminée depuis plus de 24 h.
- Rotation : toutes les lignes en attente (jusqu'à 2000) sont candidates ; les
  jamais relues passent d'abord, puis les plus anciennement relues ; 20 par cycle,
  dont 5 réservées aux lignes de 24 h ou plus.
- Limite de débit lomi (429) : le cycle s'arrête et reprend après le délai donné
  par lomi (`Retry-After`, 300 s au plus) ; journal WARNING ; jamais compté par
  ligne. Suspension d'une heure ou plus, mesurée à l'horloge depuis le premier 429
  (ou 15 cycles interrompus de suite) : alerte « limite de débit lomi persistante », une
  par jour. L'épisode est lié aux lignes qui ont reçu un 429 : il finit quand l'une
  d'elles se relit sans 429, ou quand aucune n'est plus en attente ; la lecture réussie
  d'une autre ligne (autre point d'accès lomi) n'y met pas fin, un cycle où rien n'est à
  relire non plus.
- Deux paiements différents du même établissement activés en même temps : la
  ligne de l'établissement est verrouillée (`FOR NO KEY UPDATE`, après celle du
  paiement) et l'abonnement relu, aucun droit payé n'est perdu. Webhook GeniusPay :
  la ligne de paiement est verrouillée et relue avant d'appliquer (une livraison en
  double qui chevauche la première répond `already-processed`).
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

## Dépannage

- **lomi injoignable** (journaux « lomi injoignable », alertes « succès signé non
  conclu », webhook en 500) : regarder d'abord la page d'état de lomi,
  https://status.lomi.africa. Le 27/10/2026, l'API a été injoignable d'environ
  10 h 30 à 11 h 12 UTC, côté lomi (ni blocage de compte ni d'adresse IP). Rien à
  faire côté Wapy : lomi rejoue ses webhooks et le rattrapage relit les lignes en
  attente au retour du service.
- **429 « limite de débit lomi »** : 6000 requêtes par 15 min par clé et par point
  d'accès, 120 créations de paiement par minute. Le rattrapage attend le délai
  demandé ; au-delà d'une heure (horloge, depuis le premier 429) ou de 15 cycles
  interrompus de suite, alerte « limite de débit lomi persistante », une par jour.
  Chercher qui consomme la clé (autre script, boucle).
- **Recherches incomplètes répétées** : lignes plus anciennes qu'environ 150 paiements
  `completed` (voir « Recherche tronquée ») ; les clore à la main si lomi les montre
  sans paiement.
- **Ligne classée `anomalie` à tort** (par exemple l'option payée par carte du
  27/10/2026, jugée avant la règle du montant sur le brut) : après vérification dans
  le tableau de bord lomi, la remettre en attente,
  `UPDATE payments SET status='pending' WHERE id=<id>;`, puis attendre le rattrapage
  (5 à 7 minutes au plus) : il la relit et l'active si elle est conforme.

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
2 étaient `xfail` : deux paiements DIFFÉRENTS du même établissement activés en même
temps perdaient une mise à jour de l'abonnement (option ou période). Corrigé
depuis (verrou de l'établissement dans `paiement.appliquer`) : les deux tests sont
des tests ordinaires, à repasser sur PostgreSQL après chaque changement de
`paiement.py`.
