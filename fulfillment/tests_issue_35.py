"""Issue 35: finishing a claim says commission is paid after delivery, not wallet updated."""

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from fulfillment.models import OrderClaim
from payments.models import LedgerEntry
from payments.services import wallet_balance

from .tests import (
    make_claim,
    make_membership,
    make_order,
    make_store,
    make_store_order,
    make_user,
)


class FinishClaimMessageTests(TestCase):
    def test_finish_claim_message_and_wallet_behaviour(self):
        helper = make_user("finisher")
        store = make_store(name="Finisher Store")
        membership = make_membership(
            helper, store, role="helper", wage_type="percentage", wage=10
        )
        order = make_order()
        store_order = make_store_order(order, store, status="Processing")
        claim = make_claim(store_order, membership, claimant=helper)
        self.assertIsInstance(claim, OrderClaim)

        balance_before = wallet_balance(helper)
        ledger_before = LedgerEntry.objects.count()

        self.client.force_login(helper)
        response = self.client.post(
            reverse("fulfillment:finish_claim", args=[claim.id]), follow=True
        )

        self.assertEqual(response.status_code, 200)
        flash_texts = [
            m.message for m in get_messages(response.wsgi_request)
        ]
        joined = "\n".join(flash_texts)
        self.assertIn("commission is paid after delivery", joined.lower())
        self.assertNotIn("wallet updated", joined.lower())

        claim.refresh_from_db()
        store_order.refresh_from_db()
        self.assertEqual(claim.status, "finished")
        self.assertEqual(store_order.status, "Shipped")

        # Nothing is credited to the staff wallet at claim finish; commission
        # is settled only after the order is delivered (payments.settle_order).
        self.assertEqual(wallet_balance(helper), balance_before)
        self.assertEqual(LedgerEntry.objects.count(), ledger_before)
