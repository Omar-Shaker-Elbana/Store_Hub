"""Issue 20: 'wrong item' returns record and adjust what actually came back."""

from decimal import Decimal as D

from django.urls import reverse

from delivery.tests import make_product, make_store

from . import services
from .models import ReturnRequest
from .tests import ReturnsTestCase


class WrongItemInspectionTests(ReturnsTestCase):
    def test_wrong_item_does_not_restock_ordered_product_and_adjusts_received_one(self):
        ret, item, so = self.received(qty=2, ret_qty=1)
        ReturnRequest.objects.filter(pk=ret.pk).update(reason_code="wrong_item")
        ret.refresh_from_db()
        ordered_before = item.product.current_stock
        ordered_sold_before = item.product.sold

        other = make_product(so.store, name="Wrongly Sent Lamp", price=D("40.00"))
        other.current_stock = 3
        other.sold = 2
        other.save()

        claim = self.claim_inspection(ret)
        _, error = services.finish_inspection(
            claim_id=claim.pk,
            user=claim.claimant,
            accepted=True,
            note="They sent a lamp instead",
            received_product_id=other.pk,
            received_quantity=1,
        )
        self.assertIsNone(error)
        ret.refresh_from_db()
        item.product.refresh_from_db()
        other.refresh_from_db()

        self.assertEqual(ret.decision, "accepted")
        self.assertEqual(ret.received_product_id, other.pk)
        self.assertEqual(ret.received_product_name, "Wrongly Sent Lamp")
        self.assertEqual(ret.received_quantity, 1)
        # Ordered product untouched; the wrong item's stock goes up by 1.
        self.assertEqual(item.product.current_stock, ordered_before)
        self.assertEqual(item.product.sold, ordered_sold_before)
        self.assertEqual(other.current_stock, 4)
        self.assertEqual(other.sold, 1)

    def test_wrong_item_without_a_store_product_records_description_without_restocking(self):
        ret, item, _ = self.received(qty=1, ret_qty=1)
        ReturnRequest.objects.filter(pk=ret.pk).update(reason_code="wrong_item")
        ret.refresh_from_db()
        stock = item.product.current_stock

        claim = self.claim_inspection(ret)
        _, error = services.finish_inspection(
            claim_id=claim.pk,
            user=claim.claimant,
            accepted=True,
            note="Not our product",
            received_product_name="Mystery item",
            received_quantity=2,
        )
        self.assertIsNone(error)
        ret.refresh_from_db()
        item.product.refresh_from_db()
        self.assertIsNone(ret.received_product_id)
        self.assertEqual(ret.received_product_name, "Mystery item")
        self.assertEqual(ret.received_quantity, 2)
        self.assertEqual(item.product.current_stock, stock)

    def test_received_product_must_belong_to_this_store(self):
        ret, item, _ = self.received(qty=1, ret_qty=1)
        ReturnRequest.objects.filter(pk=ret.pk).update(reason_code="wrong_item")
        ret.refresh_from_db()
        elsewhere = make_product(make_store("Other Store"), name="Foreign")
        claim = self.claim_inspection(ret)
        _, error = services.finish_inspection(
            claim_id=claim.pk,
            user=claim.claimant,
            accepted=True,
            note="Checked",
            received_product_id=elsewhere.pk,
        )
        self.assertIsNotNone(error)
        claim.refresh_from_db()
        self.assertEqual(claim.status, "claimed")
        ret.refresh_from_db()
        self.assertEqual(ret.status, "received")
        self.assertIsNone(ret.received_product_id)

    def test_http_inspection_passes_received_stock_fields(self):
        ret, item, so = self.received(qty=1, ret_qty=1)
        ReturnRequest.objects.filter(pk=ret.pk).update(reason_code="wrong_item")
        ret.refresh_from_db()
        other = make_product(so.store, name="Returned By Mistake")
        claim = self.claim_inspection(ret)
        self.client.force_login(claim.claimant)

        response = self.client.post(
            reverse("returns:finish_inspection", args=[claim.pk]),
            {
                "decision": "accepted",
                "note": "Different product came back",
                "received_product_id": str(other.pk),
                "received_quantity": "1",
            },
            HTTP_ACCEPT="text/html",
        )
        self.assertEqual(response.status_code, 302)
        ret.refresh_from_db()
        other.refresh_from_db()
        item.product.refresh_from_db()
        self.assertEqual(ret.received_product_id, other.pk)
        self.assertEqual(other.current_stock, 1)
        self.assertEqual(item.product.current_stock, 0)
