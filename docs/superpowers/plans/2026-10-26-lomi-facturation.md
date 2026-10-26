# Facturation lomi. (GeniusPay en secours) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Encaisser les abonnements Wapy (abonnement, montée en gamme, option) via lomi., avec GeniusPay en secours choisi par variable d'environnement, sans jamais activer sans paiement vérifié ni activer deux fois.

**Architecture:** Un client `saas/lomi.py` isole tout ce qui dépend du format lomi. Un module neutre `saas/paiement.py` porte la logique métier (démarrer un paiement, l'appliquer, rattraper). Les routes `/api/billing/*` choisissent le fournisseur ; le webhook `/webhook/lomi` ne fait que vérifier la signature, relire le paiement chez lomi et appeler `paiement`. L'intention (plan, options, genre) vit sur la ligne `Payment`.

**Tech Stack:** Python 3.10+, FastAPI, SQLAlchemy 2.0 + Alembic, `requests`, pytest. Front inchangé (il suit déjà `checkout_url`).

**Spec:** `docs/superpowers/specs/2026-10-26-lomi-facturation-design.md`

## Global Constraints

- Montants en XOF, entiers, calculés côté serveur (`billing.price_for`, jamais le client).
- À lomi on envoie uniquement `wapy_ref` en `metadata` ; plan/options/genre restent sur `Payment`.
- En-tête d'API : `X-API-KEY`. Webhook : `X-Lomi-Signature` = HMAC-SHA256 hexadécimal du corps brut ; fraîcheur 300 s via `X-Lomi-Timestamp` (ISO-8601, hors signature).
- Activer uniquement si la relecture donne statut `completed` (jamais `held`, `pending`, `failed`, `expired`, `refunded`), montant == `Payment.amount`, devise `XOF`, référence == `wapy_ref`.
- Réponses webhook : 400 signature invalide ; 200 événement inconnu ou déjà vu ; 500 si la relecture chez lomi échoue (pour que lomi rejoue). Traitement synchrone, relecture avec délai de 2 s.
- L'identifiant d'événement est enregistré dans la même transaction de base que l'activation.
- Pas de nouvelle tentative automatique à la création du checkout.
- Clés uniquement en variables d'environnement ; jamais en base, jamais dans les logs.
- Échec fermé : clé ou secret absent, ou mode incohérent ⇒ facturation lomi désactivée.
- `LOMI_ENV=live` refusé tant que `LOMI_API_BASE` n'est pas défini ; sandbox : `https://sandbox.api.lomi.africa`.
- Bascule de fournisseur manuelle : `BILLING_PROVIDER=lomi|geniuspay`. Code GeniusPay existant conservé tel quel (une colonne `provider` en plus).
- Textes visibles et journaux en français. Tests : `python -m pytest`.
- Cas obsolètes à l'application (spec) : abonnement toujours appliqué ; montée en gamme sans plan strictement supérieur ⇒ `anomalie` + alerte, rien d'appliqué ; option déjà incluse ⇒ `deja_inclus` + alerte.

## Review Focus

- Webhook signé valide mais rejoué cinq fois : une seule activation, les quatre autres répondent 200.
- Signature valide sur un corps modifié d'un octet (re-sérialisation) : 400, rien d'activé.
- Montant ou devise différents de `Payment` au moment de la relecture : pas d'activation, `anomalie`, alerte.
- Webhook arrivé avant que la ligne `Payment` soit retrouvable (ou référence inconnue) : 200, aucune activation, alerte « non rapproché », rien d'écrit de faux.
- lomi injoignable ou lent pendant la relecture : 500 renvoyé et identifiant d'événement non enregistré, de sorte que le rejeu fonctionne.
- Webhook perdu : le rattrapage active le paiement `pending` de plus de 5 min qui est `completed` chez lomi, une fois, même si webhook et rattrapage se croisent.

---

### Task 1: Modèle de données et migration

**Files:**
- Modify: `saas/models.py` (classe `Payment`, nouvelle classe `WebhookEvent`)
- Create: `migrations/versions/0006_paiements_fournisseur.py`
- Test: `tests/saas/test_migrations.py`, `tests/saas/test_models.py`

**Interfaces:**
- Produces: `Payment.provider: str` (défaut `"geniuspay"`), `Payment.kind: str`, `Payment.plan: str`, `Payment.addons: JSON list`, `Payment.wapy_ref: str | None` (unique), `Payment.provider_tx_id: str | None` (unique), `Payment.updated_at: datetime`, statuts étendus `anomalie`, `deja_inclus`, `expired`. `WebhookEvent(id: str PK, provider: str, created_at: datetime)`.

- [ ] **Step 1: Write the failing tests** — `test_payment_porte_le_fournisseur_et_l_intention` (insère un `Payment` lomi avec `kind="upgrade"`, `plan="pro"`, `addons=["tiktok"]`, relit et vérifie les valeurs) ; `test_wapy_ref_est_unique` (deux `Payment` avec le même `wapy_ref` lèvent `IntegrityError`, deux `None` passent) ; `test_evenement_deja_vu_est_refuse` (deux `WebhookEvent` de même id lèvent `IntegrityError`) ; dans `test_migrations.py`, `test_base_ancienne_recoit_les_colonnes_de_paiement` (table `payments` d'avant, après `db.migrer`, elle a `provider`, `wapy_ref`, `provider_tx_id`, `kind`, `plan`, `addons` et ses anciennes lignes valent `provider="geniuspay"`).
- [ ] **Step 2: Run** `python -m pytest tests/saas/test_models.py tests/saas/test_migrations.py -q` — Expected: FAIL (colonnes absentes).
- [ ] **Step 3: Implement** les colonnes et la classe dans `saas/models.py` ; la migration `0006` vérifie l'existence de chaque colonne/table avant de l'ajouter (comme `0004`), remplit `provider='geniuspay'` sur l'existant, crée les index uniques `wapy_ref` et `provider_tx_id` (NULL multiples autorisés).
- [ ] **Step 4: Run** les mêmes tests — Expected: PASS.
- [ ] **Step 5: Commit** `feat(paiement): fournisseur, intention et evenements de webhook sur Payment`.

### Task 2: Client lomi

**Files:**
- Create: `saas/lomi.py`
- Test: `tests/saas/test_lomi.py`

**Interfaces:**
- Produces:
  - `class LomiError(Exception)`
  - `configure() -> bool` — vrai si `LOMI_SECRET_KEY` et `LOMI_WEBHOOK_SECRET` présents et mode cohérent (clé `lomi_sk_test_` ⇒ `sandbox` ; `live` exige `LOMI_API_BASE` et une clé non test).
  - `base_url() -> str`
  - `create_checkout(amount: int, titre: str, ref: str, success_url: str, cancel_url: str, email: str = "") -> dict` → `{"session_id", "url", "expires_at"}` ; lève `LomiError` sur toute erreur HTTP/réseau/forme inattendue ; timeout `(3, 10)` ; une seule tentative.
  - `lire_paiement(session_id: str = "", tx_id: str = "") -> dict` → `{"statut", "montant", "devise", "ref", "tx_id", "session_id"}` normalisé (`statut` ∈ `pending|completed|held|failed|expired|refunded|inconnu`) ; timeout `(1, 2)` ; lève `LomiError` si injoignable.
  - `verifier_signature(secret: str, corps: bytes, signature: str) -> bool` (temps constant ; faux si secret ou signature vide).
  - `recent(timestamp: str, maintenant: datetime | None = None, tolerance: int = 300) -> bool` (ISO-8601 ; illisible ⇒ faux).
  - `extraire_identifiants(enveloppe: dict) -> dict` → `{"event_id", "event", "tx_id", "session_id", "ref"}` (valeurs vides si absentes ; lit `data`, `data.object`, `metadata` sans lever).
- Toute hypothèse sur le format de lomi (chemins, noms de champs) est confinée à `lire_paiement` et `extraire_identifiants` ; les marquer `# À confirmer sur le sandbox`.

- [ ] **Step 1: Write the failing tests** — `test_signature_valide`, `test_signature_refuse_un_octet_modifie`, `test_signature_refuse_secret_vide`, `test_horodatage_trop_vieux_refuse` (301 s), `test_horodatage_illisible_refuse`, `test_creation_envoie_cle_et_reference` (monkeypatch de `requests.post` : en-tête `X-API-KEY`, corps `currency_code="XOF"`, `metadata={"wapy_ref": ref}`, URL sandbox ; renvoie `session_id`/`url`), `test_creation_ne_reessaie_pas` (un `Timeout` ⇒ `LomiError`, un seul appel), `test_cle_de_test_refusee_en_live`, `test_live_sans_base_refuse`, `test_lire_paiement_normalise_le_statut`, `test_extraire_identifiants_tolere_les_formes_inconnues` (payload vide ⇒ valeurs vides, sans exception).
- [ ] **Step 2: Run** `python -m pytest tests/saas/test_lomi.py -q` — Expected: FAIL (module absent).
- [ ] **Step 3: Implement** le module ; comparaison `hmac.compare_digest` ; aucune clé dans les messages d'erreur ni les logs.
- [ ] **Step 4: Run** — Expected: PASS.
- [ ] **Step 5: Commit** `feat(paiement): client lomi (creation, relecture, signature)`.

### Task 3: Logique métier neutre

**Files:**
- Create: `saas/paiement.py`
- Modify: `saas/billing.py` (ajout `provider_actif`, `billing_enabled` selon le fournisseur)
- Test: `tests/saas/test_paiement.py`, `tests/saas/test_billing_provider.py`

**Interfaces:**
- Consumes: `lomi.create_checkout`, `lomi.lire_paiement`, `models.Payment`, `billing.price_for`, `billing.PLANS`, `billing.ADDONS`.
- Produces:
  - `billing.provider_actif() -> str` (`"lomi"` ou `"geniuspay"` ; défaut `lomi` si lomi configuré sinon `geniuspay`).
  - `billing.billing_enabled() -> bool` (clés du fournisseur actif seulement).
  - `paiement.demarrer(s, tenant, kind: str, plan: str, addons: list[str], amount: int, titre: str, public_url: str) -> dict` → `{"checkout_url", "amount"}` : crée la ligne `pending` avec `wapy_ref` (uuid4 hex) **avant** l'appel, appelle lomi, enregistre `provider_tx_id`/`checkout_url`, `commit` ; sur `LomiError` la ligne passe `failed` et l'exception remonte.
  - `paiement.appliquer(s, payment, now: datetime | None = None) -> str` → issue ∈ `completed|anomalie|deja_inclus` ; applique l'intention selon la table de la spec, met à jour `Subscription`/`Tenant`, ne `commit` pas.
  - `paiement.traiter_lecture(s, payment, lecture: dict, now=None) -> str` → vérifie statut/montant/devise/réf, verrouille la ligne (`with_for_update(skip_locked=True)` sur PostgreSQL), est idempotent (déjà `completed` ⇒ `"deja_traite"`), appelle `appliquer`, renvoie l'issue ; en cas de mismatch pose `anomalie` et appelle `alerter`.
  - `paiement.alerter(texte: str) -> None` → Telegram à l'opérateur (échec avalé et journalisé).

- [ ] **Step 1: Write the failing tests** — `test_demarrer_cree_la_ligne_avant_l_appel` (le faux client lit la ligne en base pendant `create_checkout`) ; `test_demarrer_echec_lomi_marque_failed_et_remonte` ; `test_abonnement_active_et_prolonge`, `test_montee_en_gamme_applique_le_plan`, `test_montee_en_gamme_obsolete_est_anomalie_et_n_applique_rien`, `test_option_deja_incluse_est_deja_inclus` ; `test_lecture_montant_different_est_anomalie`, `test_lecture_devise_differente_est_anomalie`, `test_lecture_held_n_active_pas`, `test_deuxieme_traitement_n_active_pas_deux_fois` (période inchangée, option non dupliquée) ; `test_provider_actif_defaut_et_bascule` (variables d'env ; `BILLING_PROVIDER=geniuspay` force GeniusPay même si lomi configuré) ; `test_billing_enabled_suit_le_fournisseur_actif`.
- [ ] **Step 2: Run** `python -m pytest tests/saas/test_paiement.py tests/saas/test_billing_provider.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement.** Réutiliser la logique d'activation du webhook GeniusPay existant (`saas/app.py`, bloc `payment.success`) en la déplaçant dans `appliquer` sans la dupliquer ; le webhook GeniusPay l'appelle ensuite (tests `test_geniuspay.py` et `test_webhook_interne.py` doivent rester verts).
- [ ] **Step 4: Run** ces tests + `tests/saas/test_geniuspay.py tests/saas/test_webhook_interne.py` — Expected: PASS.
- [ ] **Step 5: Commit** `feat(paiement): logique neutre (demarrer, appliquer, traiter) et choix du fournisseur`.

### Task 4: Routes de paiement et webhook lomi

**Files:**
- Modify: `saas/app.py` (`/api/billing/subscribe|upgrade|addon`, `_start_payment`, nouveau `POST /webhook/lomi`)
- Test: `tests/saas/test_webhook_lomi.py`, `tests/saas/test_app_saas.py`

**Interfaces:**
- Consumes: `paiement.demarrer`, `paiement.traiter_lecture`, `paiement.alerter`, `lomi.verifier_signature`, `lomi.recent`, `lomi.extraire_identifiants`, `lomi.lire_paiement`, `models.WebhookEvent`, `billing.provider_actif`.
- Produces: routes conservant leurs réponses `{"checkout_url", "amount"}` ; `POST /webhook/lomi` → `{"received": true}`.

- [ ] **Step 1: Write the failing tests** — `test_subscribe_passe_par_lomi_quand_il_est_actif` ; `test_subscribe_passe_par_geniuspay_quand_force` ; `test_webhook_signature_invalide_400` ; `test_webhook_horodatage_perime_400` ; `test_webhook_succes_active_une_fois_et_repond_200` ; `test_webhook_rejoue_cinq_fois_une_seule_activation` ; `test_webhook_corps_modifie_400` ; `test_webhook_reference_inconnue_200_sans_activation_et_alerte` ; `test_webhook_lecture_impossible_500_et_evenement_non_enregistre` (puis un second envoi réussit) ; `test_webhook_evenement_inconnu_200` ; `test_webhook_sans_secret_configure_refuse` (échec fermé).
- [ ] **Step 2: Run** `python -m pytest tests/saas/test_webhook_lomi.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement.** Dans le webhook : lire le corps brut ; vérifier signature puis fraîcheur ; extraire les identifiants ; si l'événement est déjà dans `webhook_events` ⇒ 200 ; retrouver `Payment` (par `wapy_ref`, sinon `provider_tx_id`) ; relire via `lomi.lire_paiement` (échec ⇒ 500) ; `paiement.traiter_lecture` ; insérer `WebhookEvent` et `commit` dans la même transaction. Événements `PAYMENT_FAILED` : fermer la ligne `failed`. Autres événements : 200 + journal.
- [ ] **Step 4: Run** ces tests + `tests/saas/test_app_saas.py` — Expected: PASS.
- [ ] **Step 5: Commit** `feat(paiement): routes lomi et webhook signe, relu et idempotent`.

### Task 5: Rattrapage des paiements en attente

**Files:**
- Modify: `saas/paiement.py` (ajout `rattraper`), `saas/health.py` (appel dans `run_health_loop`)
- Test: `tests/saas/test_paiement_rattrapage.py`

**Interfaces:**
- Consumes: `lomi.lire_paiement`, `paiement.traiter_lecture`.
- Produces: `paiement.rattraper(session_factory, now: datetime | None = None, limite: int = 20, lecteur=None) -> dict` → `{"actives": int, "fermes": int, "erreurs": int}` ; ne traite que `provider="lomi"`, `status="pending"`, âge ≥ 5 min ; au-delà de 24 h sans issue ⇒ `expired` ; une erreur de lecture est comptée et n'interrompt pas le cycle.

- [ ] **Step 1: Write the failing tests** — `test_rattrapage_active_un_paiement_perdu` (webhook jamais reçu, lecture `completed`) ; `test_rattrapage_ignore_les_paiements_recents` (4 min) ; `test_rattrapage_ferme_un_expire` ; `test_rattrapage_apres_24h_expire_la_ligne` ; `test_rattrapage_et_webhook_croises_activent_une_fois` (webhook traité d'abord, puis rattrapage : période inchangée) ; `test_rattrapage_survit_a_une_lecture_en_erreur` ; `test_rattrapage_respecte_la_limite`.
- [ ] **Step 2: Run** `python -m pytest tests/saas/test_paiement_rattrapage.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** `rattraper` et l'appeler depuis `run_health_loop` (même style que `enforce_subscriptions`, via `asyncio.to_thread`).
- [ ] **Step 4: Run** ces tests + `tests/saas/test_health.py` — Expected: PASS.
- [ ] **Step 5: Commit** `feat(paiement): rattrapage automatique des paiements lomi en attente`.

### Task 6: Configuration, documentation, vérification finale

**Files:**
- Modify: `deploy/docker-compose.yml` (variables `LOMI_SECRET_KEY`, `LOMI_WEBHOOK_SECRET`, `LOMI_ENV`, `LOMI_API_BASE`, `BILLING_PROVIDER` pour le service `api`), `.env.example`, `README.md`
- Create: `docs/lomi-facturation.md` (mise en service : clés, adresse du webhook `https://wapy.pro/webhook/lomi`, activation MTN, essai en sandbox, bascule vers GeniusPay)
- Test: suite complète

**Interfaces:** aucune nouvelle.

- [ ] **Step 1:** ajouter les variables au compose avec défauts vides (`LOMI_ENV` défaut `sandbox`, `BILLING_PROVIDER` défaut vide) et au `.env.example` sans valeur.
- [ ] **Step 2:** écrire `docs/lomi-facturation.md`, y compris la liste des trois points à confirmer sur le sandbox (chemin et réponse de la relecture d'une transaction, emplacement de la référence dans l'événement `PAYMENT_SUCCEEDED`, adresse et préfixe live) et la procédure pour les consigner dans `saas/lomi.py` (`lire_paiement`, `extraire_identifiants`).
- [ ] **Step 3: Run** `python -m pytest -q` — Expected: tout vert (361+ tests, aucun échec).
- [ ] **Step 4: Run** `python tools/scan-secrets.sh` (ou `bash tools/scan-secrets.sh`) — Expected: aucun secret détecté.
- [ ] **Step 5: Commit** `docs(paiement): mise en service de lomi et bascule de secours`.

## Hors plan (à faire avec le propriétaire, après le code)

- Poser les clés dans le `.env` du serveur, enregistrer l'adresse du webhook, activer MTN dans le tableau de bord lomi.
- Un paiement de test en sandbox, puis ajuster `lire_paiement` et `extraire_identifiants` d'après les vraies réponses.
- Déploiement sur le serveur avec `BILLING_PROVIDER=geniuspay` d'abord, puis bascule sur `lomi` quand le test sandbox passe.
