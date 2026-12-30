"""Tests for customer returns: filing, the customer -> merchant pickup mission,
the store's inspection pool, refunds, rejections and the trip back.

Built on delivery's test world (real services end to end, no mocks): an order
is driven all the way to Delivered through the normal pickup -> warehouse ->
packing -> dropoff path, so settlement, the store treasury and the courier
pay are all real before any return is filed.
"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

import delivery.tests as dt
from delivery import services as delivery_services
from delivery.models import DeliveryMission, StorePickupLocation
from merchant_interface.models import Membership
from notifications.models import Notification
from orders.models import Order, StoreOrder
from payments import services as payments
from payments.models import Account, LedgerEntry
from payments.rates import RETURN_CHECK_FEE_PER_ITEM, RETURN_REDELIVERY_FEE, return_check_fee

from . import services
from .models import ReturnClaim, ReturnRequest


def bal(account):
    account.refresh_from_db()
    return account.balance


class ReturnsTestCase(dt.DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.courier3 = dt.make_courier("courier3")

    # -- builders ----------------------------------------------------------

    def delivered(self, qty=2, price=Decimal("50.00")):
        """A fully delivered, settled single-store order. Returns
        (order, store_order, order_item)."""
        order = self.new_order()
        store_order = self.add_store_order(order, qty=qty, price=price)
        self.deliver_pickup(store_order)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        claim = self.claim(dropoff)
        self.pick_up(claim)
        _, error = self.complete(claim)
        self.assertIsNone(error)
        store_order.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(store_order.status, "Delivered")
        return order, store_order, store_order.items.get()

    def make_staff(self, store, role="helper"):
        user = dt.make_user()
        extra = {"wage_type": "percentage", "wage": Decimal("10")} if role == "owner" else {}
        Membership.objects.create(user=user, store=store, role=role, **extra)
        return user

    def file(self, item, qty=1, user=None, reason="Doesn't fit"):
        ret, error = services.file_return(
            order_item_id=item.pk, user=user or self.shopper, quantity=qty, reason=reason
        )
        self.assertIsNone(error)
        return ret

    def pickup_mission(self, ret):
        return DeliveryMission.objects.exclude(status="cancelled").get(
            return_request=ret, kind="return_pickup"
        )

    def carry_to_store(self, ret, courier=None):
        """A courier takes the return from the customer to the merchant."""
        mission = self.pickup_mission(ret)
        claim = self.claim(mission, courier)
        self.pick_up(claim, courier)
        result, error = self.complete(claim, courier)
        self.assertIsNone(error)
        ret.refresh_from_db()
        return result

    def received(self, qty=2, ret_qty=1, price=Decimal("50.00")):
        """Return filed AND handed to the merchant. -> (ret, item, store_order)"""
        order, so, item = self.delivered(qty=qty, price=price)
        ret = self.file(item, ret_qty)
        self.carry_to_store(ret)
        self.assertEqual(ret.status, "received")
        return ret, item, so

    def claim_inspection(self, ret, user=None):
        user = user or self.make_staff(ret.store)
        claim, error = services.claim_return(return_id=ret.pk, store=ret.store, user=user)
        self.assertIsNone(error)
        return claim

    def treasury(self, store):
        return payments.store_account(store)

    def platform(self):
        return payments.platform_account()


# ===========================================================================
# Filing
# ===========================================================================


class FileReturnTests(ReturnsTestCase):
    def test_filing_creates_a_return_and_a_pickup_mission(self):
        order, so, item = self.delivered()
        StorePickupLocation.objects.update_or_create(
            store=so.store,
            defaults={"address": "5 Market St, Giza, Egypt", "phone": "0111"},
        )
        ret = self.file(item, 1)

        self.assertEqual(ret.status, "requested")
        self.assertEqual(ret.quantity, 1)
        self.assertEqual(ret.unit_price, Decimal("50.00"))
        self.assertEqual(ret.amount, Decimal("50.00"))
        self.assertEqual(ret.store, so.store)
        mission = self.pickup_mission(ret)
        self.assertEqual(mission.kind, "return_pickup")
        self.assertEqual(mission.status, "open")
        self.assertEqual(mission.fee, Decimal("20.00"))
        self.assertEqual(mission.cod_amount, Decimal("20.00"))
        # straight to the merchant, never the warehouse
        self.assertIsNone(mission.warehouse)
        self.assertEqual(mission.pickup_address, order.shipping_address)
        self.assertEqual(mission.dropoff_address, "5 Market St, Giza, Egypt")
        self.assertIsNone(mission.store_order)
        self.assertEqual(mission.items_snapshot[0]["quantity"], 1)
        self.assertTrue(
            Notification.objects.filter(recipient=self.shopper, message__contains="Return #").exists()
        )

    def test_return_missions_sit_in_the_delivery_work_pool(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        self.assertIn(mission, delivery_services.open_missions())
        self.assertIn(mission, delivery_services.open_missions("return_pickup"))
        self.assertNotIn(mission, delivery_services.open_missions("pickup"))
        self.assertNotIn(mission, delivery_services.open_missions("dropoff"))

    def test_cannot_return_someone_elses_item(self):
        _, _, item = self.delivered()
        other = dt.make_user("other")
        ret, error = services.file_return(order_item_id=item.pk, user=other, quantity=1)
        self.assertIsNone(ret)
        self.assertEqual(error, "Order item not found.")
        self.assertFalse(ReturnRequest.objects.exists())

    def test_only_delivered_items_can_be_returned(self):
        order = self.new_order()
        so = self.add_store_order(order, status="Shipped")
        ret, error = services.file_return(
            order_item_id=so.items.get().pk, user=self.shopper, quantity=1
        )
        self.assertIsNone(ret)
        self.assertIn("delivered", error)

    def test_quantity_validation(self):
        _, _, item = self.delivered(qty=2)
        for bad in (0, -1, "abc", None, ""):
            ret, error = services.file_return(
                order_item_id=item.pk, user=self.shopper, quantity=bad
            )
            self.assertIsNone(ret, bad)
            self.assertTrue(error)
        ret, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=3)
        self.assertIsNone(ret)
        self.assertIn("at most 2", error)

    def test_partial_returns_cannot_exceed_what_was_ordered(self):
        _, _, item = self.delivered(qty=3)
        self.file(item, 2)
        ret, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=2)
        self.assertIsNone(ret)
        self.assertIn("at most 1", error)
        self.file(item, 1)
        ret, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=1)
        self.assertIn("already part of a return", error)

    def test_a_cancelled_return_frees_its_units(self):
        _, _, item = self.delivered(qty=1)
        ret = self.file(item, 1)
        _, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIsNone(error)
        self.file(item, 1)  # allowed again

    def test_return_window(self):
        order, _, item = self.delivered()
        Order.objects.filter(pk=order.pk).update(delivered_at=timezone.now() - timedelta(days=15))
        ret, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=1)
        self.assertIsNone(ret)
        self.assertIn("return window", error)
        Order.objects.filter(pk=order.pk).update(delivered_at=timezone.now() - timedelta(days=13))
        self.file(item)

    def test_window_can_be_switched_off(self):
        order, _, item = self.delivered()
        Order.objects.filter(pk=order.pk).update(delivered_at=timezone.now() - timedelta(days=400))
        with mock.patch.object(services, "RETURN_WINDOW_DAYS", None):
            self.file(item)

    def test_store_owners_and_managers_are_told(self):
        _, so, item = self.delivered()
        owner = self.make_staff(so.store, "owner")
        helper = self.make_staff(so.store, "helper")
        self.file(item)
        self.assertTrue(Notification.objects.filter(recipient=owner).exists())
        self.assertFalse(Notification.objects.filter(recipient=helper).exists())


# ===========================================================================
# Cancelling
# ===========================================================================


class CancelReturnTests(ReturnsTestCase):
    def test_cancel_before_a_courier_takes_it(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        result, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIsNone(error)
        self.assertEqual(result.status, "cancelled")
        mission.refresh_from_db()
        self.assertEqual(mission.status, "cancelled")
        self.assertNotIn(mission, delivery_services.open_missions())

    def test_cancel_after_claim_but_before_pickup_frees_the_courier(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        claim = self.claim(self.pickup_mission(ret))
        _, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIsNone(error)
        claim.refresh_from_db()
        self.assertEqual(claim.status, "cancelled")
        self.assertTrue(
            Notification.objects.filter(recipient=self.courier, message__contains="cancelled").exists()
        )

    def test_cannot_cancel_once_the_courier_has_the_item(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        self.pick_up(self.claim(self.pickup_mission(ret)))
        result, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIsNone(result)
        self.assertIn("courier already has", error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "requested")

    def test_only_the_customer_can_cancel(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        result, error = services.cancel_return(return_id=ret.pk, user=dt.make_user("x"))
        self.assertIsNone(result)
        self.assertEqual(error, "Return not found.")

    def test_cannot_cancel_a_received_return(self):
        ret, _, _ = self.received()
        _, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIn("can no longer be cancelled", error)


# ===========================================================================
# Customer -> merchant trip
# ===========================================================================


class ReturnPickupTripTests(ReturnsTestCase):
    def test_courier_flow_moves_return_to_the_store_pool_and_pays_20(self):
        _, so, item = self.delivered()
        ret = self.file(item)
        courier_before = payments.wallet_balance(self.courier2)
        platform_before = bal(self.platform())

        self.carry_to_store(ret, self.courier2)

        self.assertEqual(ret.status, "received")
        self.assertIsNotNone(ret.received_at)
        self.assertEqual(payments.wallet_balance(self.courier2) - courier_before, Decimal("20.00"))
        # the customer's cash pays for the courier
        self.assertEqual(bal(self.platform()) - platform_before, Decimal("0.00"))
        self.assertIn(ret, services.inspection_pool(so.store))
        self.assertEqual(self.pickup_mission(ret).status, "completed")

    def test_return_trip_does_not_touch_the_orders_delivery_person_or_status(self):
        order, so, item = self.delivered()
        so.refresh_from_db()
        original = so.delivery_person
        ret = self.file(item)
        claim = self.claim(self.pickup_mission(ret), self.courier3)
        so.refresh_from_db()
        self.assertEqual(so.delivery_person, original)
        self.pick_up(claim, self.courier3)
        self.complete(claim, self.courier3)
        so.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(so.status, "Delivered")
        self.assertEqual(so.delivery_person, original)
        self.assertEqual(order.status, "Delivered")

    def test_code_goes_to_the_store_not_the_customer(self):
        _, so, item = self.delivered()
        staff = self.make_staff(so.store, "helper")
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        claim = self.claim(mission)
        self.assertEqual(services.incoming_returns(so.store), [])  # not collected yet
        self.pick_up(claim)

        rows = services.incoming_returns(so.store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["confirmation_code"], mission.confirmation_code)
        store_notes = list(
            Notification.objects.filter(recipient=staff).values_list("message", flat=True)
        )
        self.assertTrue(any(mission.confirmation_code in m for m in store_notes))
        customer_notes = Notification.objects.filter(recipient=self.shopper)
        self.assertFalse(any(mission.confirmation_code in n.message for n in customer_notes))

    def test_wrong_code_does_not_complete(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        claim = self.claim(self.pickup_mission(ret))
        self.pick_up(claim)
        result, error = self.complete(claim, code="000000" if self.pickup_mission(ret).confirmation_code != "000000" else "111111")
        self.assertIsNone(result)
        self.assertIn("incorrect", error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "requested")

    def test_customer_cannot_take_their_own_return_mission(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        dt._with_flag(self.shopper, "is_delivery_person")
        claim, error = services.delivery_services.claim_mission(
            mission_id=self.pickup_mission(ret).pk, user=self.shopper
        )
        self.assertIsNone(claim)
        self.assertIn("own order", error)

    def test_expired_courier_claim_returns_mission_to_the_pool(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        claim = self.claim(mission)
        self.expire(claim)
        delivery_services.release_expired_claims()
        self.assertIn(mission, delivery_services.open_missions())
        ret.refresh_from_db()
        self.assertEqual(ret.status, "requested")


# ===========================================================================
# Inspection work pool
# ===========================================================================


class InspectionPoolTests(ReturnsTestCase):
    def test_helpers_and_managers_can_claim_others_cannot(self):
        ret, _, so = self.received()
        outsider = dt.make_user("outsider")
        for user in (outsider, self.shopper):
            claim, error = services.claim_return(return_id=ret.pk, store=ret.store, user=user)
            self.assertIsNone(claim)
            self.assertIn("permission", error)
        for role in ("owner", "helper", "manager"):
            user = self.make_staff(ret.store, role)
            claim, error = services.claim_return(return_id=ret.pk, store=ret.store, user=user)
            self.assertIsNone(error, role)
            services.release_claim(claim_id=claim.pk, user=user)

    def test_claim_is_exclusive_and_leaves_the_pool(self):
        ret, _, _ = self.received()
        first = self.make_staff(ret.store)
        self.claim_inspection(ret, first)
        self.assertNotIn(ret, services.inspection_pool(ret.store))
        claim, error = services.claim_return(
            return_id=ret.pk, store=ret.store, user=self.make_staff(ret.store)
        )
        self.assertIsNone(claim)
        self.assertIn("Someone else", error)

    def test_cannot_claim_a_return_from_another_store(self):
        ret, _, _ = self.received()
        other_store = dt.make_store()
        user = self.make_staff(other_store)
        claim, error = services.claim_return(return_id=ret.pk, store=other_store, user=user)
        self.assertIsNone(claim)
        self.assertEqual(error, "Return not found.")

    def test_cannot_claim_a_return_that_has_not_arrived(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        claim, error = services.claim_return(
            return_id=ret.pk, store=ret.store, user=self.make_staff(ret.store)
        )
        self.assertIsNone(claim)
        self.assertIn("no longer available", error)

    def test_release_puts_it_back(self):
        ret, _, _ = self.received()
        user = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        _, error = services.release_claim(claim_id=claim.pk, user=user)
        self.assertIsNone(error)
        self.assertIn(ret, services.inspection_pool(ret.store))

    def test_only_the_claimant_can_release_or_finish(self):
        ret, _, _ = self.received()
        claim = self.claim_inspection(ret)
        other = self.make_staff(ret.store)
        self.assertIn("Only the person", services.release_claim(claim_id=claim.pk, user=other)[1])
        self.assertIn(
            "Only the person",
            services.finish_inspection(claim_id=claim.pk, user=other, accepted=True)[1],
        )

    def test_expired_claim_returns_to_pool_and_cannot_be_finished(self):
        ret, _, _ = self.received()
        user = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        ReturnClaim.objects.filter(pk=claim.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        _, error = services.finish_inspection(claim_id=claim.pk, user=user, accepted=True)
        self.assertIn("expired", error)
        self.assertIn(ret, services.inspection_pool(ret.store))
        ret.refresh_from_db()
        self.assertEqual(ret.status, "received")

    def test_management_command_releases_expired_claims(self):
        ret, _, _ = self.received()
        claim = self.claim_inspection(ret)
        ReturnClaim.objects.filter(pk=claim.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        out = StringIO()
        call_command("release_expired_return_claims", stdout=out)
        claim.refresh_from_db()
        self.assertEqual(claim.status, "expired")
        self.assertIn("Released 1", out.getvalue())

    def test_stranger_claim_after_expiry(self):
        ret, _, _ = self.received()
        a = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, a)
        ReturnClaim.objects.filter(pk=claim.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        b = self.make_staff(ret.store)
        self.claim_inspection(ret, b)  # takes over cleanly


# ===========================================================================
# Accepted: refund
# ===========================================================================


class AcceptedReturnTests(ReturnsTestCase):
    def accept(self, ret, user=None):
        user = user or self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        result, error = services.finish_inspection(claim_id=claim.pk, user=user, accepted=True)
        self.assertIsNone(error)
        ret.refresh_from_db()
        return result, user

    def test_customer_gets_exactly_what_they_paid_in_their_wallet(self):
        ret, item, so = self.received(qty=2, ret_qty=1, price=Decimal("50.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), 0)
        self.accept(ret)
        self.assertEqual(ret.status, "refunded")
        self.assertEqual(ret.decision, "accepted")
        self.assertEqual(ret.refund_amount, Decimal("50.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_money_is_a_reversal_of_the_sale(self):
        ret, item, so = self.received(qty=2, ret_qty=1, price=Decimal("50.00"))
        treasury_before = bal(self.treasury(so.store))
        platform_before = bal(self.platform())
        self.accept(ret)
        # store hands back its 90%, the platform hands back its 10%
        self.assertEqual(bal(self.treasury(so.store)) - treasury_before, Decimal("-45.00"))
        # platform also paid the 0.50 inspection fee (1 item)
        self.assertEqual(
            bal(self.platform()) - platform_before, Decimal("-5.00") + Decimal("-0.50")
        )
        entries = LedgerEntry.objects.filter(kind="return_refund", ref=f"return:{ret.pk}")
        self.assertEqual(sum(e.amount for e in entries), Decimal("0.00"))

    def test_a_sale_made_at_one_percent_is_reversed_at_one_percent(self):
        order, so, item = self.delivered(qty=2, price=Decimal("50.00"))
        # sold before the commission changed (ledger rows are append-only:
        # keep them and move the store's historical rate/balance only)
        StoreOrder.objects.filter(pk=so.pk).update(commission_rate=Decimal("0.01"))
        Account.objects.filter(pk=self.treasury(so.store).pk).update(balance=Decimal("99.00"))
        ret = self.file(item, 1)
        self.carry_to_store(ret)
        treasury_before = bal(self.treasury(so.store))
        self.accept(ret)
        self.assertEqual(bal(self.treasury(so.store)) - treasury_before, Decimal("-49.50"))
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_partial_quantity_refunds_only_those_units(self):
        ret, item, _ = self.received(qty=3, ret_qty=2, price=Decimal("10.00"))
        self.accept(ret)
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("20.00"))

    def test_shipping_fee_is_not_refunded(self):
        ret, item, so = self.received(qty=1, ret_qty=1, price=Decimal("50.00"))
        self.accept(ret)
        # paid 50 + delivery; only the 50 comes back
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_item_goes_back_in_stock(self):
        ret, item, so = self.received(qty=2, ret_qty=2)
        product = item.product
        product.refresh_from_db()
        stock_before, sold_before = product.current_stock, product.sold
        self.accept(ret)
        product.refresh_from_db()
        self.assertEqual(product.current_stock, stock_before + 2)
        self.assertEqual(product.sold, max(sold_before - 2, 0))

    def test_inspector_earns_half_a_dollar_per_item(self):
        ret, _, _ = self.received(qty=4, ret_qty=3)
        _, inspector = self.accept(ret)
        self.assertEqual(payments.wallet_balance(inspector), Decimal("1.50"))
        claim = ReturnClaim.objects.get(return_request=ret)
        self.assertEqual(claim.items_checked, 3)
        self.assertEqual(claim.fee_earned, Decimal("1.50"))
        self.assertEqual(claim.status, "finished")
        entry = LedgerEntry.objects.get(kind="return_check", account__user=inspector)
        self.assertEqual(entry.store, ret.store)

    def test_treasury_shortfall_is_advanced_by_the_platform(self):
        ret, item, so = self.received(qty=2, ret_qty=2, price=Decimal("50.00"))
        Account.objects.filter(pk=self.treasury(so.store).pk).update(balance=Decimal("10.00"))
        platform_before = bal(self.platform())
        self.accept(ret)
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("100.00"))
        self.assertEqual(bal(self.treasury(so.store)), Decimal("0.00"))  # never negative
        # platform fronted the other 90, plus the 1.00 inspection fee (2 items)
        self.assertEqual(bal(self.platform()) - platform_before, Decimal("-91.00"))

    def test_empty_treasury_is_fine(self):
        ret, item, so = self.received(qty=1, ret_qty=1)
        Account.objects.filter(pk=self.treasury(so.store).pk).update(balance=Decimal("0.00"))
        self.accept(ret)
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_refund_is_idempotent(self):
        ret, _, _ = self.received()
        self.accept(ret)
        self.assertIsNone(payments.refund_return(ret))
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_cannot_finish_twice(self):
        ret, _, _ = self.received()
        result, user = self.accept(ret)
        _, error = services.finish_inspection(claim_id=result.pk, user=user, accepted=True)
        self.assertIn("no longer active", error)
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_customer_is_told(self):
        ret, _, _ = self.received()
        self.accept(ret)
        self.assertTrue(
            Notification.objects.filter(recipient=self.shopper, message__contains="accepted").exists()
        )

    def test_order_and_store_order_stay_delivered(self):
        ret, item, so = self.received()
        self.accept(ret)
        so.refresh_from_db()
        so.order.refresh_from_db()
        self.assertEqual(so.status, "Delivered")
        self.assertEqual(so.order.status, "Delivered")

    def test_accepted_units_cannot_be_returned_again(self):
        ret, item, _ = self.received(qty=1, ret_qty=1)
        self.accept(ret)
        _, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=1)
        self.assertIn("already part of a return", error)

    def test_courier_pay_for_the_return_trip_does_not_count_as_in_flight(self):
        ret, _, _ = self.received()
        self.accept(ret)
        summary = payments.platform_summary()
        self.assertEqual(summary["in_flight"], Decimal("0.00"))


# ===========================================================================
# Rejected: back to the customer, who pays 20
# ===========================================================================


class RejectedReturnTests(ReturnsTestCase):
    def reject(self, ret, note="Used and damaged"):
        """Reject, then the customer gives up the appeal so the trip back opens."""
        user = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        result, error = services.finish_inspection(
            claim_id=claim.pk, user=user, accepted=False, note=note
        )
        self.assertIsNone(error)
        _, error = services.waive_appeal(return_id=ret.pk, user=ret.customer)
        self.assertIsNone(error)
        ret.refresh_from_db()
        return result, user

    def dropoff(self, ret):
        return DeliveryMission.objects.exclude(status="cancelled").get(
            return_request=ret, kind="return_dropoff"
        )

    def test_rejection_requires_a_reason(self):
        ret, _, _ = self.received()
        user = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        for note in ("", "   "):
            result, error = services.finish_inspection(
                claim_id=claim.pk, user=user, accepted=False, note=note
            )
            self.assertIsNone(result)
            self.assertIn("why", error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "received")
        self.assertEqual(payments.wallet_balance(user), 0)  # nothing paid on a failed attempt

    def test_rejection_opens_a_return_to_customer_mission(self):
        ret, _, so = self.received()
        self.reject(ret)
        self.assertEqual(ret.status, "rejected")
        self.assertEqual(ret.decision, "rejected")
        self.assertEqual(ret.decision_note, "Used and damaged")
        self.assertEqual(ret.redelivery_fee, RETURN_REDELIVERY_FEE)
        mission = self.dropoff(ret)
        self.assertEqual(mission.kind, "return_dropoff")
        self.assertEqual(mission.fee, Decimal("20.00"))
        self.assertEqual(mission.cod_amount, Decimal("20.00"))  # the extra 20 billed
        self.assertIsNone(mission.warehouse)
        self.assertEqual(mission.dropoff_address, ret.order.shipping_address)
        self.assertIn(mission, delivery_services.open_missions("return_dropoff"))
        # it is a different kind from an order going to the warehouse
        self.assertFalse(DeliveryMission.objects.filter(kind="pickup", return_request=ret).exists())

    def test_no_refund_on_rejection_but_inspector_is_still_paid(self):
        ret, _, so = self.received(qty=2, ret_qty=2)
        treasury_before = bal(self.treasury(so.store))
        _, inspector = self.reject(ret)
        self.assertEqual(payments.wallet_balance(self.shopper), 0)
        self.assertEqual(bal(self.treasury(so.store)), treasury_before)
        self.assertEqual(payments.wallet_balance(inspector), return_check_fee(2))
        self.assertEqual(return_check_fee(2), Decimal("1.00"))
        self.assertFalse(LedgerEntry.objects.filter(kind="return_refund").exists())

    def test_rejected_item_is_not_restocked(self):
        ret, item, _ = self.received(qty=2, ret_qty=2)
        item.product.refresh_from_db()
        stock = item.product.current_stock
        self.reject(ret)
        item.product.refresh_from_db()
        self.assertEqual(item.product.current_stock, stock)

    def test_trip_back_requires_the_cash_and_pays_courier_20_and_platform_gets_20(self):
        ret, _, so = self.received()
        self.reject(ret)
        mission = self.dropoff(ret)
        platform_before = bal(self.platform())
        courier_before = payments.wallet_balance(self.courier3)

        claim = self.claim(mission, self.courier3)
        self.pick_up(claim, self.courier3)
        # customer is told the code and the fee when the courier sets off
        notes = list(Notification.objects.filter(recipient=self.shopper).values_list("message", flat=True))
        self.assertTrue(any(mission.confirmation_code in m and "20" in m for m in notes))

        result, error = self.complete(claim, self.courier3, cash=False)
        self.assertIsNone(result)
        self.assertIn("20", error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "rejected")

        result, error = self.complete(claim, self.courier3, cash=True)
        self.assertIsNone(error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "returned")
        self.assertIsNotNone(ret.completed_at)
        self.assertEqual(payments.wallet_balance(self.courier3) - courier_before, Decimal("20.00"))
        fee = LedgerEntry.objects.get(kind="return_fee", ref=f"return:{ret.pk}")
        self.assertEqual(fee.amount, Decimal("20.00"))
        self.assertEqual(fee.account, self.platform())
        # courier paid 20, customer billed 20: the platform nets zero on the trip back
        self.assertEqual(bal(self.platform()) - platform_before, Decimal("0.00"))

    def test_trip_back_leaves_the_order_untouched(self):
        ret, _, so = self.received()
        so.refresh_from_db()
        person = so.delivery_person
        self.reject(ret)
        claim = self.claim(self.dropoff(ret), self.courier3)
        self.pick_up(claim, self.courier3)
        self.complete(claim, self.courier3)
        so.refresh_from_db()
        so.order.refresh_from_db()
        self.assertEqual(so.status, "Delivered")
        self.assertEqual(so.order.status, "Delivered")
        self.assertEqual(so.delivery_person, person)

    def test_courier_release_and_expiry_keep_the_return_alive(self):
        ret, _, _ = self.received()
        self.reject(ret)
        mission = self.dropoff(ret)
        claim = self.claim(mission, self.courier3)
        self.pick_up(claim, self.courier3)
        self.expire(claim)
        delivery_services.release_expired_claims()
        # the courier holds the item, so it must not reopen on its own
        self.assertNotIn(mission, delivery_services.open_missions())
        delivery_services.force_release_claim(claim_id=claim.pk)
        self.assertIn(mission, delivery_services.open_missions())
        ret.refresh_from_db()
        self.assertEqual(ret.status, "rejected")
        # another courier finishes it
        claim2 = self.claim(mission, self.courier2)
        self.pick_up(claim2, self.courier2)
        _, error = self.complete(claim2, self.courier2)
        self.assertIsNone(error)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "returned")

    def test_rejected_units_cannot_be_returned_again(self):
        ret, item, _ = self.received(qty=1, ret_qty=1)
        self.reject(ret)
        _, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=1)
        self.assertIn("already part of a return", error)

    def test_order_tracking_ignores_return_missions(self):
        ret, _, so = self.received()
        self.reject(ret)
        self.client.force_login(self.shopper)
        response = self.client.get(reverse("delivery:order_tracking", args=[ret.order_id]))
        self.assertEqual(response.status_code, 200)
        kinds = {m.kind for m in response.context["missions"]}
        self.assertTrue(kinds <= {"pickup", "dropoff"})


# ===========================================================================
# Regression: the normal order flow is unchanged
# ===========================================================================


class OrderFlowUnchangedTests(ReturnsTestCase):
    def test_store_order_cancel_never_touches_a_return_mission(self):
        order, so, item = self.delivered()
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        delivery_services.handle_store_order_cancelled(so)
        mission.refresh_from_db()
        self.assertEqual(mission.status, "open")

    def test_return_missions_show_in_the_courier_pool_view(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        self.client.force_login(self.courier)
        response = self.client.get(reverse("delivery:work_pool"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.pickup_mission(ret), list(response.context["available_missions"]))
        response = self.client.get(reverse("delivery:work_pool") + "?kind=return_pickup")
        self.assertEqual(len(response.context["available_missions"]), 1)

    def test_claim_detail_page_renders_for_return_missions(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        claim = self.claim(self.pickup_mission(ret))
        self.client.force_login(self.courier)
        response = self.client.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertEqual(response.status_code, 200)


# ===========================================================================
# HTTP endpoints
# ===========================================================================


class ReturnViewTests(ReturnsTestCase):
    def test_login_required(self):
        _, _, item = self.delivered()
        for url in (
            reverse("returns:my_returns"),
            reverse("returns:inspection_pool", args=[1]),
        ):
            self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(
            self.client.post(reverse("returns:file_return", args=[item.pk])).status_code, 302
        )

    def test_file_and_list_and_detail(self):
        _, so, item = self.delivered()
        self.client.force_login(self.shopper)
        response = self.client.post(
            reverse("returns:file_return", args=[item.pk]), {"quantity": 1, "reason": "Too small"}
        )
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertTrue(body["ok"])
        ret_id = body["return"]["id"]
        self.assertEqual(body["return"]["amount"], "50.00")
        self.assertEqual(body["return"]["missions"][0]["kind"], "return_pickup")

        listing = self.client.get(reverse("returns:my_returns")).json()
        self.assertEqual([r["id"] for r in listing["returns"]], [ret_id])
        detail = self.client.get(reverse("returns:return_detail", args=[ret_id])).json()
        self.assertEqual(detail["return"]["status"], "requested")

    def test_file_errors_are_400_json(self):
        _, _, item = self.delivered(qty=1)
        self.client.force_login(self.shopper)
        response = self.client.post(reverse("returns:file_return", args=[item.pk]), {"quantity": 5})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_get_is_not_allowed_on_actions(self):
        _, _, item = self.delivered()
        self.client.force_login(self.shopper)
        self.assertEqual(self.client.get(reverse("returns:file_return", args=[item.pk])).status_code, 405)

    def test_strangers_cannot_see_a_return(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        self.client.force_login(dt.make_user("nosy"))
        self.assertEqual(self.client.get(reverse("returns:return_detail", args=[ret.pk])).status_code, 404)

    def test_customer_cancel_endpoint(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        self.client.force_login(self.shopper)
        response = self.client.post(reverse("returns:cancel_return", args=[ret.pk]))
        self.assertEqual(response.json()["return"]["status"], "cancelled")

    def test_store_endpoints_end_to_end(self):
        _, so, item = self.delivered()
        ret = self.file(item)
        helper = self.make_staff(so.store, "helper")
        self.client.force_login(helper)

        # courier is carrying it: any member sees the code
        claim = self.claim(self.pickup_mission(ret))
        self.pick_up(claim)
        incoming = self.client.get(reverse("returns:incoming", args=[so.store_id])).json()
        self.assertEqual(
            incoming["incoming"][0]["confirmation_code"], self.pickup_mission(ret).confirmation_code
        )
        self.complete(claim)

        pool = self.client.get(reverse("returns:inspection_pool", args=[so.store_id])).json()
        self.assertEqual([r["id"] for r in pool["available"]], [ret.pk])

        response = self.client.post(reverse("returns:claim_return", args=[so.store_id, ret.pk]))
        self.assertEqual(response.status_code, 201)
        claim_id = response.json()["claim"]["id"]

        bad = self.client.post(reverse("returns:finish_inspection", args=[claim_id]), {"decision": "maybe"})
        self.assertEqual(bad.status_code, 400)

        done = self.client.post(
            reverse("returns:finish_inspection", args=[claim_id]), {"decision": "accepted"}
        )
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json()["claim"]["return"]["status"], "refunded")
        self.assertEqual(payments.wallet_balance(self.shopper), Decimal("50.00"))

    def test_store_pool_is_forbidden_to_non_staff(self):
        _, so, _ = self.delivered()
        self.make_staff(so.store, "owner")
        for user in (dt.make_user("outsider"), self.shopper):
            self.client.force_login(user)
            self.assertEqual(
                self.client.get(reverse("returns:inspection_pool", args=[so.store_id])).status_code, 403
            )

    def test_incoming_is_members_only(self):
        _, so, _ = self.delivered()
        self.client.force_login(dt.make_user("outsider"))
        self.assertEqual(self.client.get(reverse("returns:incoming", args=[so.store_id])).status_code, 403)

    def test_customer_sees_the_code_for_the_trip_back_only_when_it_is_underway(self):
        ret, _, _ = self.received()
        user = self.make_staff(ret.store)
        claim = self.claim_inspection(ret, user)
        services.finish_inspection(claim_id=claim.pk, user=user, accepted=False, note="Broken")
        services.waive_appeal(return_id=ret.pk, user=self.shopper)
        mission = DeliveryMission.objects.get(return_request=ret, kind="return_dropoff")
        self.client.force_login(self.shopper)
        url = reverse("returns:return_detail", args=[ret.pk])
        self.assertIsNone(self.client.get(url).json()["return"]["confirmation_code"])
        courier_claim = self.claim(mission, self.courier3)
        self.pick_up(courier_claim, self.courier3)
        self.assertEqual(
            self.client.get(url).json()["return"]["confirmation_code"], mission.confirmation_code
        )

    def test_owner_overview(self):
        _, so, item = self.delivered()
        self.file(item)
        self.client.force_login(self.make_staff(so.store, "owner"))
        data = self.client.get(reverse("returns:store_returns", args=[so.store_id])).json()
        self.assertEqual(len(data["returns"]), 1)
        self.client.force_login(self.make_staff(so.store, "helper"))
        self.assertEqual(
            self.client.get(reverse("returns:store_returns", args=[so.store_id])).status_code, 403
        )


class RateTests(ReturnsTestCase):
    def test_rates(self):
        self.assertEqual(RETURN_CHECK_FEE_PER_ITEM, Decimal("0.50"))
        self.assertEqual(RETURN_REDELIVERY_FEE, Decimal("20.00"))
        self.assertEqual(return_check_fee(0), Decimal("0.00"))
        self.assertEqual(return_check_fee(5), Decimal("2.50"))


class ReturnSafeguardTests(ReturnsTestCase):
    def test_owner_can_inspect(self):
        ret, _, _ = self.received()
        self.claim_inspection(ret, self.make_staff(ret.store, "owner"))

    def test_nobody_inspects_their_own_return(self):
        ret, _, so = self.received()
        Membership.objects.create(user=self.shopper, store=so.store, role="helper")
        claim, error = services.claim_return(return_id=ret.pk, store=ret.store, user=self.shopper)
        self.assertIsNone(claim)
        self.assertEqual(error, services.OWN_RETURN_ERROR)

    def test_sole_member_cannot_file(self):
        _, so, item = self.delivered()
        Membership.objects.create(user=self.shopper, store=so.store, role="helper")
        ret, error = services.file_return(order_item_id=item.pk, user=self.shopper, quantity=1)
        self.assertIsNone(ret)
        self.assertIn("only person", error)

    def test_collected_return_cannot_expire_or_be_cancelled(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        claim = self.claim(self.pickup_mission(ret))
        self.pick_up(claim)
        self.expire(claim)
        delivery_services.release_expired_claims()
        claim.refresh_from_db()
        self.assertEqual(claim.status, "picked_up")
        delivery_services.force_release_claim(claim_id=claim.pk)
        _, error = services.cancel_return(return_id=ret.pk, user=self.shopper)
        self.assertIn("courier already has", error)

    def test_pickup_needs_cash_confirmation(self):
        _, _, item = self.delivered()
        ret = self.file(item)
        mission = self.pickup_mission(ret)
        claim = self.claim(mission)
        self.pick_up(claim)
        _, error = delivery_services.complete_claim(
            claim_id=claim.pk, user=claim.courier, code=mission.confirmation_code
        )
        self.assertIn("cash", error)

    def test_pages_render_for_a_browser(self):
        order, so, item = self.delivered()
        html = {"HTTP_ACCEPT": "text/html"}
        self.client.force_login(self.shopper)
        for url in (reverse("orders_history"), reverse("past_order", args=[order.pk])):
            self.assertEqual(self.client.get(url, **html).status_code, 200)
        response = self.client.post(
            reverse("returns:file_return", args=[item.pk]), {"quantity": 1}, **html
        )
        ret = ReturnRequest.objects.get()
        self.assertRedirects(response, reverse("returns:return_detail", args=[ret.pk]),
                             fetch_redirect_response=False)
        for url in (reverse("returns:my_returns"),
                    reverse("returns:return_detail", args=[ret.pk]),
                    reverse("past_order", args=[order.pk])):
            self.assertContains(self.client.get(url, **html), "Return")
        self.carry_to_store(ret)
        self.client.force_login(self.make_staff(so.store, "owner"))
        for name in ("returns:inspection_pool", "returns:store_returns"):
            response = self.client.get(reverse(name, args=[so.store_id]), **html)
            self.assertContains(response, item.product.name)
        claim = self.client.post(
            reverse("returns:claim_return", args=[so.store_id, ret.pk]), **html
        )
        self.assertEqual(claim.status_code, 302)
        done = self.client.post(
            reverse("returns:finish_inspection", args=[ReturnClaim.objects.get().pk]),
            {"decision": "accepted"}, **html
        )
        self.assertEqual(done.status_code, 302)
        ret.refresh_from_db()
        self.assertEqual(ret.status, "refunded")
