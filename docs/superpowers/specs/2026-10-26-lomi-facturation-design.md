# Facturation des abonnements Wapy via lomi., GeniusPay en secours

## Intention

Wapy encaisse les abonnements des établissements (plans, passage à un plan
supérieur, options) avec GeniusPay. Le propriétaire a ouvert et validé un compte
lomi. (https://docs.lomi.africa) et veut l'utiliser comme agrégateur principal :
MTN s'y active depuis le tableau de bord, ce qui couvre le Bénin, cœur de la
clientèle (+229).

Le critère de réussite est la **fiabilité**, plus que la fonction : un
établissement qui paie doit être activé, une fois, quoi qu'il arrive (webhook
perdu, doublon, délai dépassé, redémarrage de l'API), et personne ne doit être
activé sans avoir payé. « Très sécurisé » et « qui n'échoue pas de façon
bizarre » sont les deux exigences explicites.

## Objectifs

- lomi devient l'agrégateur par défaut des trois flux existants : `subscribe`,
  `upgrade`, `addon` (`saas/app.py`, routes `/api/billing/*`).
- GeniusPay reste disponible comme **secours**, choisi par une variable
  d'environnement, sans redéploiement de code.
- Aucune activation sur la seule foi d'une notification : le paiement est relu
  chez lomi et comparé à ce que Wapy attend.
- Un webhook perdu ne laisse jamais un client payé sans accès (rattrapage
  automatique).
- Une transaction ne peut activer qu'une fois, garanti par la base.
- Les clés ne sont ni en base, ni dans les logs, ni dans le dépôt.

## Non-objectifs

- Les encaissements que les **établissements** font auprès de leurs propres
  clients (`PaymentConfig`, `saas/bot.py`, table `payment_configs`) ne changent
  pas : ils restent sur GeniusPay avec les clés de chaque établissement.
- Pas de abonnements récurrents côté lomi (`SUBSCRIPTION_*`) : Wapy continue de
  gérer ses périodes (30 jours) et de demander un nouveau paiement.
- Pas de remboursement ni de litige automatisés (les événements `REFUND_*` et
  `DISPUTE_*` sont journalisés et signalés à l'opérateur, pas traités).
- Pas de migration des paiements GeniusPay déjà enregistrés.

## Anti-objectifs (échecs même si « ça marche »)

- Activer un abonnement sur un webhook forgé, rejoué, ou dont le montant diffère.
- Activer deux fois (période prolongée deux fois, option ajoutée deux fois).
- Laisser un client qui a payé sans accès parce qu'une notification n'est jamais
  arrivée ou est arrivée avant l'enregistrement du paiement.
- Faire échouer le webhook par lenteur (lomi coupe à environ 4 s).
- Bloquer toute la facturation parce que lomi est injoignable : bascule possible
  sur GeniusPay.

## Ce que dit lomi (vérifié sur docs.lomi.africa le 2026-10-26)

- Création : `POST https://api.lomi.africa/checkout-sessions`, en-tête
  `X-API-KEY` = clé secrète, corps JSON `amount` (entier XOF), `currency_code`
  (`XOF`), `success_url`, `cancel_url`, `customer_email` (optionnel), `metadata`,
  `title`, `description`. Réponse : `id`, `checkout_url`, `status` (`open`),
  `expires_at`. Expiration par défaut : 60 minutes. Pas d'idempotence documentée.
- Sandbox : `https://sandbox.api.lomi.africa/checkout-sessions`, clés de test
  `lomi_sk_test_…`. L'adresse live et le préfixe des clés live ne sont **pas**
  documentés sur les pages lues.
- Webhook : en-têtes `X-Lomi-Signature` (HMAC-SHA256 hexadécimal du **corps
  brut**), `X-Lomi-Event`, `X-Lomi-Timestamp` (ISO-8601, hors signature). Secret
  `whsec_…` affiché dans le tableau de bord. Enveloppe :
  `{id, event, timestamp, data, lomi_environment}`. Événements utiles :
  `PAYMENT_SUCCEEDED`, `PAYMENT_FAILED`. Réponse attendue 200/204 en moins d'une
  seconde ; coupure à ~4 s ; 4xx non rejoués ; 5xx rejoués (4 à 5 tentatives,
  retard exponentiel de 3 à 5 s au départ). Livraison **au moins une fois**,
  ordre non garanti.
- Vérification : `GET /transactions/{id}` ; livrer uniquement si le statut est
  `completed`. Statuts : `pending`, `completed`, `held`, `failed`, `expired`,
  `refunded`. `held` : capturé mais bloqué par lomi, à ne pas activer.
- Bénin : cartes, Apple Pay, Google Pay, π-SPI ; MTN s'active depuis le tableau
  de bord (constat du propriétaire). Moov Bénin : non mentionné.

## Choix de conception (les miens, à corriger)

1. **Interrupteur de fournisseur** : `BILLING_PROVIDER=lomi|geniuspay`
   (défaut `lomi` une fois les clés posées, `geniuspay` sinon). Chaque `Payment`
   mémorise son `provider`, de sorte qu'un paiement lancé chez l'un reste traité
   par l'autre route même après un basculement. Les deux webhooks restent actifs.
2. **Enregistrement avant l'appel** : la ligne `Payment` est créée (`pending`,
   référence interne unique générée par Wapy, jamais le montant du client) avant
   d'appeler lomi, et reçoit ensuite l'identifiant de session. La référence
   interne part dans `metadata` (`wapy_ref`) et sert à retrouver le paiement.
3. **Pas de nouvelle tentative automatique à la création** (non idempotente). En
   cas de délai dépassé, la ligne reste `pending` sans `checkout_url` et expire ;
   le client peut relancer, ce qui crée une nouvelle ligne.
4. **Webhook `/webhook/lomi`** : lire le corps brut ; contrôler la signature en
   temps constant ; contrôler la fraîcheur (300 s, d'après `X-Lomi-Timestamp`) ;
   écarter un événement déjà vu (identifiant d'enveloppe stocké, unicité en
   base) ; **répondre vite** (200) puis traiter. Signature invalide : 400 ;
   événement inconnu : 200 et journalisé.
5. **Jamais de confiance à la notification** : sur `PAYMENT_SUCCEEDED`, relire la
   transaction (`GET /transactions/{id}`) et exiger statut `completed`, montant
   égal à celui du `Payment`, devise `XOF`, `wapy_ref` égal. Sinon : pas
   d'activation, état `anomalie`, alerte Telegram à l'opérateur.
6. **Rattrapage** : à chaque cycle de la boucle de supervision existante, les
   `Payment` lomi en `pending` de plus de 5 minutes sont relus par l'API ; un
   `completed` est traité comme un webhook, un `failed`/`expired` ferme la ligne.
   Au-delà de 24 h sans issue, la ligne passe `expired`.
7. **Activation unique** : contrainte d'unicité sur l'identifiant de transaction
   lomi ; le passage `pending → completed` se fait dans une seule transaction de
   base avec verrouillage de la ligne, de sorte que webhook et rattrapage
   concurrents n'activent qu'une fois.
8. **Mode** : `LOMI_ENV=sandbox|live` choisit l'adresse de l'API. Les clés de test
   ne fonctionnent qu'en sandbox. Au démarrage, une incohérence (clé de test avec
   `live`) désactive la facturation lomi et le journalise.
9. **Échec fermé** : clé ou secret de webhook absent ⇒ facturation lomi
   désactivée (le dashboard le montre déjà via `billing_enabled`), jamais
   d'activation sans signature vérifiée.
10. **Moteur de test** : tests sur signature valide/invalide/falsifiée, rejeu,
    doublon, montant ou devise faux, `held`, webhook perdu (rattrapage),
    activations concurrentes, basculement de fournisseur, lomi injoignable.

## Ce que doit fournir le propriétaire

- Dans le `.env` du serveur (pas dans le chat) : `LOMI_SECRET_KEY`,
  `LOMI_WEBHOOK_SECRET`, `LOMI_ENV`, et `BILLING_PROVIDER`.
- Dans le tableau de bord lomi : l'adresse du webhook
  (`https://wapy.pro/webhook/lomi`) et l'activation de MTN.
- Un paiement de test en sandbox, pour que je lise la forme réelle d'un événement
  `PAYMENT_SUCCEEDED` (la doc n'en donne pas d'exemple complet).

## Laissé au constructeur

- Noms des colonnes et des index, forme exacte de la migration Alembic.
- Réglage fin des intervalles du rattrapage et du format des alertes.
- Détails de présentation du retour de paiement dans le dashboard.

## Points à confirmer sur le sandbox avant de figer le code

- Chemin exact et réponse de `GET /transactions/{id}` (champs `transaction_status`,
  montant, devise, métadonnées) et lien entre l'identifiant de session de checkout
  et l'identifiant de transaction.
- Où apparaissent les `metadata` dans la charge de `PAYMENT_SUCCEEDED`.
- Adresse live et préfixe des clés live.

## Précisions après relecture (mes décisions, à corriger)

- **L'intention vit sur la ligne `Payment`.** On y stocke `provider`, `kind`,
  `plan`, `addons`, `wapy_ref` (unique) et, une fois connu, l'identifiant de
  transaction lomi (unique, nullable). Les métadonnées envoyées à lomi se limitent
  à `wapy_ref`. Conséquence : le rattrapage active sans dépendre de la forme des
  métadonnées renvoyées par lomi. Les anciennes lignes prennent `provider='geniuspay'`.
- **Clé d'unicité** : `wapy_ref` d'abord, identifiant de transaction lomi en plus
  dès qu'on peut le lire. Si le sandbox montre un lien session/transaction
  inattendu, `wapy_ref` suffit à garantir l'activation unique.
- **GeniusPay en secours : code existant conservé**, avec la seule colonne
  `provider` en plus. La création « ligne avant appel » et le verrouillage ne
  s'appliquent qu'à lomi ; le webhook GeniusPay n'est pas durci (il sert de
  secours, pas de voie principale).
- **Le webhook traite de façon synchrone**, pas en tâche de fond : relecture de la
  transaction (délai de 2 s) puis écriture en base tiennent dans les 4 s de lomi.
  Si la relecture échoue ou expire, réponse 500 pour que lomi rejoue. L'identifiant
  d'événement n'est enregistré que dans la même transaction de base que
  l'activation, donc un échec n'empêche pas le rejeu.
- **Bascule de fournisseur manuelle uniquement** (variable d'environnement), pas
  de bascule automatique. `billing_enabled` reflète le fournisseur actif.
- **Rattrapage** dans le processus de l'API (boucle de supervision existante),
  20 paiements par cycle au plus. Verrou de ligne (`FOR UPDATE SKIP LOCKED`) sur
  PostgreSQL ; l'unicité en base garantit la même chose sous SQLite en test.
- **Première version : live refusé tant que `LOMI_API_BASE` n'est pas fourni.** Le
  sandbox fonctionne seul ; passer en live exige l'adresse et les clés live.

## Question qui revient au propriétaire

Quand un paiement abouti arrive alors que la situation a changé depuis le
démarrage du paiement, que doit-il se passer ? Ma proposition, à confirmer :

| Paiement | Si c'est encore cohérent | Si ça ne l'est plus |
|---|---|---|
| Abonnement | on active ou on prolonge | (toujours cohérent : on active) |
| Passage à un plan supérieur | on passe au plan | le plan actuel est déjà égal ou supérieur : rien n'est appliqué, état `anomalie`, alerte à l'opérateur |
| Option | on ajoute l'option | déjà incluse : rien à faire, état `deja_inclus`, alerte |

Dans les cas d'anomalie, l'argent est pris : l'opérateur décide à la main (rembourser
ou créditer). L'alerte part sur Telegram avec le client et le montant.
