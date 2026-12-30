"""Refused / failed cash-on-delivery, through the real pages."""

from datetime import timedelta
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone

from merchant_interface.models import Membership
from payments import services as payments
from products.models import Product
from shopper_interface.models import Cart, CartItem

from . import services
from .models import DeliveryClaim, DeliveryFailure
from .tests import DeliveryTestCase, make_product, make_store, make_user, messages_of, notes_for


class FailedDeliveryTests(DeliveryTestCase):
    def out_for_delivery(self, stores=1):
        order, sos, dropoff = self.order_at_warehouse(stores)
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        # Enough time has passed for time-based proof of a failed delivery (16).
        DeliveryClaim.objects.filter(pk=claim.pk).update(
            picked_up_at=timezone.now() - timedelta(minutes=20)
        )
        claim.refresh_from_db()
        return order, sos, claim

    def report(self, claim, reason="refused", courier=None, evidence="time"):
        self.client.force_login(courier or self.courier2)
        return self.client.post(
            reverse("delivery:fail_claim", args=[claim.pk]),
            {"reason": reason, "evidence": evidence},
        )

    def backs(self, order):
        return DeliveryClaim.objects.filter(
            mission__order=order, mission__kind="failed_return"
        )

    def test_the_parcel_goes_back_to_every_store_and_stock_returns(self):
        order, sos, claim = self.out_for_delivery(2)
        for so in sos:
            Membership.objects.create(user=make_user(), store=so.store, role="helper")
        before = {p.pk: p.current_stock for p in Product.objects.all()}
        page = self.client
        page.force_login(self.courier2)
        self.assertContains(
            page.get(reverse("delivery:claim_detail", args=[claim.pk])),
            "Report Failed Delivery",
        )
        self.report(claim)
        order.refresh_from_db()
        self.assertEqual(order.status, "Delivery Failed")
        self.assertEqual(self.backs(order).count(), 2)
        self.assertEqual(payments.wallet_balance(self.courier2), D("20.00"))
        self.assertIsNone(getattr(order, "settlement", None))

        for back in self.backs(order).select_related("mission__store_order__store"):
            member = Membership.objects.get(store=back.mission.store_order.store)
            code = back.mission.confirmation_code
            page.force_login(member.user)
            self.assertContains(
                page.get(reverse("fulfillment:work_pool", args=[member.store_id])), code
            )
            self.assertTrue(any(code in n for n in notes_for(member.user)))
            page.force_login(self.courier2)
            self.assertContains(
                page.get(reverse("delivery:claim_detail", args=[back.pk])), "handover code"
            )
            _, error = self.complete(back, self.courier2)
            self.assertIsNone(error)

        order.refresh_from_db()
        self.assertEqual(order.status, "Returned to Store")
        for so in sos:
            item = so.items.get()
            item.product.refresh_from_db()
            self.assertEqual(item.product.current_stock, before[item.product_id] + item.quantity)
        summary = payments.platform_summary()
        self.assertEqual(summary["in_flight"], 0)
        self.assertEqual(summary["failed_total"], summary["courier_total"] + summary["packing_total"])

        page.force_login(self.shopper)
        self.assertContains(
            page.get(reverse("delivery:order_tracking", args=[order.pk])),
            "back at the store",
        )
        self.assertContains(page.get(reverse("past_order", args=[order.pk])), "Delivery failed")
        self.assertContains(page.get(reverse("orders_history")), "Returned to Store")

    def test_only_the_holding_courier_with_a_valid_reason(self):
        order, _, claim = self.out_for_delivery()
        self.report(claim, courier=self.courier)
        self.report(claim, reason="bored")
        self.assertFalse(DeliveryFailure.objects.exists())

    def test_a_courier_holding_the_parcel_keeps_it_past_the_deadline(self):
        order, _, claim = self.out_for_delivery()
        self.report(claim)
        back = self.backs(order).get()
        self.expire(back)
        services.release_expired_claims()
        back.refresh_from_db()
        self.assertEqual(back.status, "picked_up")

    def checkout(self):
        shopper = self.shopper
        cart = Cart.objects.get(user=shopper)
        product = make_product(make_store())
        Product.objects.filter(pk=product.pk).update(current_stock=5)
        CartItem.objects.create(cart=cart, product=product, quantity=1)
        self.client.force_login(shopper)
        return self.client.post(
            reverse("place_order"),
            {
                "shipping_address": "1 St, Cairo, Egypt",
                "customer_phone": "01012345678",
                "payment_type": "cash",
            },
        )

    def fail_one(self, reason):
        _, _, claim = self.out_for_delivery()
        self.report(claim, reason)

    def test_two_refusals_block_cash_on_delivery(self):
        self.fail_one("refused")
        self.assertIsNone(services.cod_block_message(self.shopper))
        self.fail_one("refused")
        response = self.checkout()
        self.assertRedirects(response, reverse("checkout"), fetch_redirect_response=False)
        self.assertTrue(any("unavailable" in m for m in messages_of(response)))
        self.assertContains(self.client.get(reverse("checkout")), "unavailable on your account")

    def test_unreachable_forgiven_and_old_refusals_do_not_count(self):
        self.fail_one("unreachable")
        self.fail_one("refused")
        self.fail_one("refused")
        first, second = DeliveryFailure.objects.filter(reason="refused")
        DeliveryFailure.objects.filter(pk=first.pk).update(forgiven=True)
        self.assertEqual(services.recent_refusals(self.shopper), 1)
        DeliveryFailure.objects.filter(pk=second.pk).update(
            created_at=timezone.now() - timedelta(days=91)
        )
        self.assertEqual(services.recent_refusals(self.shopper), 0)
