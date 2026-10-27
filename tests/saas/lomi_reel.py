"""Réponses RÉELLES du sandbox lomi (premier paiement MTN de 9 900 XOF, 27/10/2026).

Copiées telles quelles, données personnelles remplacées. Elles priment sur la
documentation de lomi. `copie()` rend une copie profonde à modifier dans un test.
"""
import copy

SESSION_ID = "1ad2e6d3-8e2b-4a46-ad27-b7fbb6a0b375"
TX_ID = "0678c65e-5e55-4310-8d51-73f7bee39acf"
REF = "5bbccd372e2545bebf9536f777846e02"
PRIX = 9900  # plan « essentiel » (Starter)

# POST /checkout-sessions -> 201
CREATION = {"checkout_session_id": SESSION_ID, "checkout_url": "https://pay.lomi.africa/cs_ar7kvtaua6uqnq",
            "amount": 9900, "currency_code": "XOF", "expires_at": "2026-10-27T10:01:31.345188+00:00",
            "environment": "test"}

# GET /checkout-sessions/{checkout_session_id} -> 200 : AUCUN identifiant de transaction.
SESSION = {"checkout_session_id": SESSION_ID, "title": "Abonnement Wapy Starter", "amount": 9900,
           "currency_code": "XOF", "status": "completed", "metadata": {"wapy_ref": REF},
           "success_url": "https://wapy.pro/dashboard?paid=1", "cancel_url": "https://wapy.pro/dashboard",
           "customer_email": "client@example.invalid", "created_at": "2026-10-27T09:01:31.345188+00:00",
           "updated_at": "2026-10-27T09:03:22.074811+00:00", "expires_at": "2026-10-27T10:01:31.345188+00:00",
           "amount_xof": 9900}

# GET /transactions/{transaction_id} -> 200 : ni `amount` ni `wapy_ref` ; la session
# est dans metadata.checkoutSessionId ; net_amount = ce que Wapy reçoit.
TRANSACTION = {"transaction_id": TX_ID, "transaction_type": "payment", "description": "Abonnement Wapy Starter",
               "metadata": {"checkoutSessionId": SESSION_ID, "externalId": "4e4eccc8-f84b-4de5-b7e2-4832ba7e6d24",
                            "linkId": SESSION_ID, "customerEmail": "client@example.invalid",
                            "emails_skip_reason": "test_environment", "credited_gross_amount_xof": 10359,
                            "credited_net_amount_xof": 9900.02, "credited_fee_amount_xof": 458.98},
               "gross_amount": 10359, "fee_amount": 458.98, "net_amount": 9900.02, "currency_code": "XOF",
               "provider_code": "MTN", "payment_method_code": "MOBILE_MONEY",
               "status": "completed", "environment": "test", "refunded_amount": 0,
               "public_id": "txn_TZLEN2ARLE8Q58", "gross_amount_xof": 10359}


def copie(obj):
    return copy.deepcopy(obj)


def transaction(**k):
    """Transaction réelle modifiée : `session` change metadata.checkoutSessionId."""
    tx = copie(TRANSACTION)
    session = k.pop("session", None)
    if session is not None:
        tx["metadata"]["checkoutSessionId"] = session
        tx["metadata"]["linkId"] = session
    tx.update(k)
    return tx


def liste(transactions, has_more=False, next_cursor=None, limit=50):
    """GET /transactions?limit=N -> 200 (filtres de session ignorés par lomi)."""
    return {"object": "list", "data": [copie(t) for t in transactions], "has_more": has_more,
            "next_cursor": next_cursor, "limit": limit}


# --- Second paiement réel (27/10/2026) : une OPTION de 3 000 XOF payée par CARTE -----------
# Le client a payé 3 404 (prix + frais) ; lomi a retenu 471.26 (frais standard + 2 % de
# surcoût carte internationale à la charge du marchand) : net 2 932.74 < prix. La
# transaction porte NOTRE `wapy_ref` et AUCUN `checkoutSessionId` (l'inverse de MTN).

CARTE_TX_ID = "6dde04fe-0f7d-440e-8d75-8b25786138d3"
CARTE_REF = "6a55f6a2f48e4c809b2b1a7fb77ffdbf"
CARTE_PRIX = 3000  # option « suggestions »

# GET /transactions/{transaction_id} -> 200 (seule lecture qui porte `environment`).
CARTE = {"transaction_id": CARTE_TX_ID, "transaction_type": "payment", "description": "Option Wapy : Suggestions IA",
         "metadata": {"wapy_ref": CARTE_REF, "card_brand": "visa", "card_last4": "4242", "card_country": "US",
                      "is_international_card": True, "intl_fee_percentage": 2, "applied_intl_fee": 68.08,
                      "original_fee_amount": 403.18, "stripe_charge_id": "ch_x", "credited_gross_amount_xof": 3404,
                      "credited_net_amount_xof": 2932.74, "credited_fee_amount_xof": 471.26,
                      "balance_updated": True, "test_balance_ledger": True},
         "gross_amount": 3404, "fee_amount": 471.26, "net_amount": 2932.74, "fee_subcategory": "cards",
         "currency_code": "XOF", "provider_code": "STRIPE", "payment_method_code": "CARDS", "status": "completed",
         "environment": "test", "refunded_amount": 0, "public_id": "txn_x", "gross_amount_xof": 3404}


def en_liste(tx):
    """La même transaction vue dans GET /transactions : `environment` y vaut NULL."""
    entree = copie(tx)
    entree["environment"] = None
    return entree
