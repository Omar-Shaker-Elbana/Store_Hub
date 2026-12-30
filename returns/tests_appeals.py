"""Who pays for a return trip, and the customer's appeal to the platform."""

from datetime import timedelta
from decimal import Decimal as D

from django.db.models import Sum
from django.urls import reverse
from django.utils import timezone

from delivery import services as delivery_services
from delivery import tests as dt
from delivery.models import DeliveryMission
from notifications.models import Notification
from orders.models import Order
from payments import services as payments
from payments.models import Account

from . import services
from .models import ReturnRequest
from .tests import ReturnsTestCase, bal

HTML = {"HTTP_ACCEPT": "text/html"}


class Base(ReturnsTestCase):
    def boss(self):
        user = dt.make_user()
        user.is_superuser = user.is_staff = True
        user.save()
        return user

    def returned(self, reason_code="damaged", price=D("50.00"), qty=2):
        """A return that has reached the store."""
        _, so, item = self.delivered(qty=qty, price=price)
        ret, error = services.file_return(
            order_item_id=item.pk, user=self.shopper, quantity=1,
            reason="Cracked", reason_code=reason_code,
        )
        self.assertIsNone(error)
        mission = self.pickup_mission(ret)
        claim = self.claim(mission)
        self.pick_up(claim)
        _, error = self.complete(claim, cash=mission.cod_amount > 0)
        self.assertIsNone(error)
        ret.refresh_from_db()
        return ret, item, so

    def verdict(self, ret, accepted=True, **kwargs):
        claim = self.claim_inspection(ret)
        kwargs.setdefault("note", "Checked")
        _, error = services.finish_inspection(
            claim_id=claim.pk, user=claim.claimant, accepted=accepted, **kwargs
        )
        self.assertIsNone(error)
        ret.refresh_from_db()

    def appeal(self, ret):
        _, error = services.file_appeal(return_id=ret.pk, user=self.shopper, note="It is broken")
        self.assertIsNone(error)
        ret.refresh_from_db()

    def rule(self, ret, ruling, user=None):
        _, error = services.decide_appeal(
            return_id=ret.pk, user=user or self.boss(), ruling=ruling, response="Looked at it"
        )
        self.assertIsNone(error)
        ret.refresh_from_db()

    def stock(self, item):
        item.product.refresh_from_db()
        return item.product.current_stock

    def wallet(self):
        return payments.wallet_balance(self.shopper)

    def trip_back(self, ret):
        return DeliveryMission.objects.exclude(status="cancelled").get(
            return_request=ret, kind="return_dropoff"
        )

    def assert_books_balance(self):
        for account in Account.objects.all():
            total = account.entries.aggregate(t=Sum("amount"))["t"] or D("0")
            self.assertEqual(account.balance, total, account)


class WhoPaysTests(Base):
    def test_fault_claim_is_free_at_pickup_and_needs_details(self):
        _, _, item = self.delivered()
        _, error = services.file_return(
            order_item_id=item.pk, user=self.shopper, quantity=1, reason_code="damaged"
        )
        self.assertIn("Describe", error)
        _, error = services.file_return(
            order_item_id=item.pk, user=self.shopper, quantity=1, reason_code="nope"
        )
        self.assertIn("why", error)
        ret, _ = services.file_return(
            order_item_id=item.pk, user=self.shopper, quantity=1,
            reason="Cracked", reason_code="damaged",
        )
        self.assertEqual(ret.pickup_fee, 0)
        self.assertEqual(self.pickup_mission(ret).cod_amount, 0)

    def test_change_of_mind_still_pays_cash(self):
        ret, _, so = self.returned("changed_mind")
        self.assertEqual(ret.pickup_fee, D("20"))
        before = bal(self.treasury(so.store))
        self.verdict(ret)
        self.assertEqual(self.wallet(), D("50"))
        self.assertEqual(before - bal(self.treasury(so.store)), D("45.00"))

    def test_store_pays_the_trip_when_at_fault_and_broken_goods_stay_off_sale(self):
        ret, item, so = self.returned("damaged")
        before, stock = bal(self.treasury(so.store)), self.stock(item)
        self.verdict(ret)
        self.assertTrue(ret.seller_at_fault)
        self.assertEqual(self.wallet(), D("50"))
        self.assertEqual(before - bal(self.treasury(so.store)), D("65.00"))
        self.assertEqual(self.stock(item), stock)
        self.assert_books_balance()

    def test_wrong_item_does_not_restock_ordered_product_but_restocks_received_item(self):
        from delivery.tests import make_product

        ret, item, so = self.returned("wrong_item")
        ordered_stock, received = self.stock(item), make_product(so.store, name="Other Widget")
        received_stock = received.current_stock
        claim = self.claim_inspection(ret)
        _, error = services.finish_inspection(
            claim_id=claim.pk,
            user=claim.claimant,
            accepted=True,
            note="Different item came back",
            received_product_id=received.pk,
            received_quantity=1,
        )
        self.assertIsNone(error)
        ret.refresh_from_db()
        self.assertEqual(ret.received_product_id, received.pk)
        self.assertEqual(ret.received_quantity, 1)
        self.assertEqual(self.stock(item), ordered_stock)
        received.refresh_from_db()
        self.assertEqual(received.current_stock, received_stock + 1)
        self.assert_books_balance()

    def test_empty_treasury_turns_the_trip_into_debt(self):
        ret, _, so = self.returned("damaged")
        account = self.treasury(so.store)
        payments._post(account, -account.balance, "salary", "drained")
        self.verdict(ret)
        account.refresh_from_db()
        self.assertEqual(account.balance, 0)
        self.assertEqual(account.debt, D("65.00"))
        self.assert_books_balance()

    def test_item_found_fine_takes_the_trip_out_of_the_refund(self):
        ret, item, so = self.returned("damaged")
        before, stock = bal(self.treasury(so.store)), self.stock(item)
        self.verdict(ret, no_fault=True)
        self.assertEqual((ret.refund_amount, ret.fee_deducted), (D("30"), D("20")))
        self.assertEqual(self.wallet(), D("30"))
        self.assertEqual(before - bal(self.treasury(so.store)), D("45.00"))
        self.assertEqual(self.stock(item), stock + 1)
        self.assertTrue(ret.can_appeal)
        self.assert_books_balance()

    def test_deduction_never_exceeds_the_refund(self):
        ret, _, _ = self.returned("damaged", price=D("12.00"))
        self.verdict(ret, no_fault=True)
        self.assertEqual((ret.refund_amount, ret.fee_deducted), (D("0"), D("12")))
        self.assertEqual(self.wallet(), 0)

    def test_no_fault_needs_a_note_and_a_fault_claim(self):
        ret, _, _ = self.returned("changed_mind")
        claim = self.claim_inspection(ret)
        for note in ("", "Fine"):
            result, error = services.finish_inspection(
                claim_id=claim.pk, user=claim.claimant, accepted=True,
                no_fault=True, note=note,
            )
            self.assertIsNone(result)

    def test_rejected_fault_claim_bills_both_trips(self):
        ret, _, _ = self.returned("damaged")
        self.verdict(ret, accepted=False)
        self.assertEqual(ret.redelivery_fee, D("40"))
        services.waive_appeal(return_id=ret.pk, user=self.shopper)
        mission = self.trip_back(ret)
        self.assertEqual(mission.cod_amount, D("40"))
        before = bal(self.platform())
        claim = self.claim(mission, self.courier3)
        self.pick_up(claim, self.courier3)
        _, error = self.complete(claim, self.courier3)
        self.assertIsNone(error)
        self.assertEqual(bal(self.platform()) - before, D("20"))  # +40 cash, -20 courier


class AppealTests(Base):
    def test_item_is_held_until_the_window_passes(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        mission = self.trip_back(ret)
        self.assertNotIn(mission, delivery_services.open_missions())
        _, error = delivery_services.claim_mission(mission_id=mission.pk, user=self.courier3)
        self.assertIsNotNone(error)
        past = timezone.now() - timedelta(seconds=1)
        DeliveryMission.objects.filter(pk=mission.pk).update(available_at=past)
        ReturnRequest.objects.filter(pk=ret.pk).update(appeal_deadline=past)
        self.assertIn(mission, delivery_services.open_missions("returns"))
        _, error = services.file_appeal(return_id=ret.pk, user=self.shopper, note="late")
        self.assertIn("can't be appealed", error)

    def test_appeal_stops_the_trip_back_and_tells_the_platform(self):
        boss = self.boss()
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        mission = self.trip_back(ret)
        self.appeal(ret)
        self.assertEqual(ret.status, "appealed")
        mission.refresh_from_db()
        self.assertEqual(mission.status, "cancelled")
        self.assertTrue(Notification.objects.filter(recipient=boss).exists())
        _, error = services.file_appeal(return_id=ret.pk, user=self.shopper, note="again")
        self.assertIsNotNone(error)

    def test_only_the_customer_can_appeal_and_must_say_why(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        _, error = services.file_appeal(return_id=ret.pk, user=self.courier, note="x")
        self.assertEqual(error, "Return not found.")
        _, error = services.file_appeal(return_id=ret.pk, user=self.shopper, note="  ")
        self.assertIsNotNone(error)

    def test_upheld_appeal_sends_the_item_back_at_once(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        self.rule(ret, "uphold")
        self.assertEqual((ret.status, ret.appeal_outcome), ("rejected", "upheld"))
        self.assertIn(self.trip_back(ret), delivery_services.open_missions())
        self.assertEqual(self.trip_back(ret).cod_amount, D("40"))
        self.assertFalse(ret.can_appeal)
        self.assertEqual(self.wallet(), 0)

    def test_overturned_with_store_at_fault(self):
        ret, item, so = self.returned()
        before, stock = bal(self.treasury(so.store)), self.stock(item)
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        self.rule(ret, "refund_store_fault")
        self.assertEqual((ret.status, ret.appeal_outcome), ("refunded", "overturned"))
        self.assertEqual(self.wallet(), D("50"))
        self.assertEqual(before - bal(self.treasury(so.store)), D("65.00"))
        self.assertEqual(self.stock(item), stock)
        self.assert_books_balance()

    def test_overturned_with_customer_paying_the_trip(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        self.rule(ret, "refund")
        self.assertEqual(self.wallet(), D("30"))
        self.assert_books_balance()

    def test_change_of_mind_rejection_can_be_overturned(self):
        ret, _, _ = self.returned("changed_mind")
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        _, error = services.decide_appeal(
            return_id=ret.pk, user=self.boss(), ruling="refund_store_fault", response="x"
        )
        self.assertIsNotNone(error)
        self.rule(ret, "refund")
        self.assertEqual(self.wallet(), D("50"))

    def test_fee_appeal(self):
        ret, _, so = self.returned()
        self.verdict(ret, no_fault=True)
        before = bal(self.treasury(so.store))
        self.appeal(ret)
        self.assertEqual(ret.status, "refunded")
        self.rule(ret, "refund_store_fault")
        self.assertEqual(self.wallet(), D("50"))
        self.assertEqual((ret.fee_deducted, ret.refund_amount), (0, D("50")))
        self.assertEqual(before - bal(self.treasury(so.store)), D("20"))
        self.assert_books_balance()

    def test_who_may_rule(self):
        ret, _, so = self.returned()
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        member = self.make_staff(so.store)
        member.is_superuser = True
        member.save()
        for user in (self.shopper, self.make_staff(so.store), member):
            _, error = services.decide_appeal(
                return_id=ret.pk, user=user, ruling="uphold", response="x"
            )
            self.assertEqual(error, "You can't decide this appeal.")


class HeldMoneyTests(Base):
    def age(self, ret):
        Order.objects.filter(pk=ret.order_id).update(
            delivered_at=timezone.now() - timedelta(days=30)
        )

    def held(self, so):
        return payments.store_funds(so.store)["held"]

    def test_money_stays_held_while_an_appeal_can_change_the_result(self):
        ret, _, so = self.returned()
        self.age(ret)
        self.verdict(ret, accepted=False)
        self.assertEqual(self.held(so), D("65.00"))  # sale share + trip
        ReturnRequest.objects.filter(pk=ret.pk).update(appeal_deadline=timezone.now())
        self.assertEqual(self.held(so), 0)

    def test_pending_appeal_holds_until_ruled(self):
        ret, _, so = self.returned()
        self.age(ret)
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        self.assertEqual(self.held(so), D("65.00"))
        self.rule(ret, "uphold")
        self.assertEqual(self.held(so), 0)

    def test_disputed_fee_is_held(self):
        ret, _, so = self.returned()
        self.age(ret)
        self.verdict(ret, no_fault=True)
        self.assertEqual(self.held(so), D("20"))


class PageTests(Base):
    def page(self, user, name, *args):
        self.client.force_login(user)
        response = self.client.get(reverse(name, args=args), **HTML)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def post(self, user, name, args, data=None):
        self.client.force_login(user)
        return self.client.post(reverse(name, args=args), data or {}, **HTML)

    def test_the_whole_appeal_through_the_pages(self):
        _, so, item = self.delivered(qty=2)
        html = self.page(self.shopper, "past_order", so.order_id)
        self.assertIn('name="reason_code"', html)
        self.post(self.shopper, "returns:file_return", [item.pk],
                  {"quantity": 1, "reason": "Cracked", "reason_code": "damaged"})
        ret = ReturnRequest.objects.get()
        self.assertIn("nothing at pickup", self.page(self.shopper, "returns:return_detail", ret.pk))
        self.carry_free(ret)
        staff = self.make_staff(so.store, "owner")
        self.post(staff, "returns:claim_return", [so.store_id, ret.pk])
        pool = self.page(staff, "returns:inspection_pool", so.store_id)
        self.assertIn('value="accepted_no_fault"', pool)
        self.post(staff, "returns:finish_inspection", [ret.claims.get().pk],
                  {"decision": "rejected", "note": "Looks fine"})
        self.assertIn("Keep these aside",
                      self.page(staff, "returns:inspection_pool", so.store_id))
        detail = self.page(self.shopper, "returns:return_detail", ret.pk)
        self.assertIn("Send appeal", detail)
        self.assertIn("$40.00", detail)
        self.assertIn("Appeal", self.page(self.shopper, "returns:my_returns"))
        self.post(self.shopper, "returns:file_appeal", [ret.pk], {"note": "It is cracked"})
        boss = self.boss()
        self.assertIn("It is cracked", self.page(boss, "returns:appeals"))
        self.assertIn("Appeals (1)", self.page(boss, "payments:platform"))
        self.assertIn("Decide this appeal", self.page(boss, "returns:return_detail", ret.pk))
        self.post(boss, "returns:decide_appeal", [ret.pk],
                  {"ruling": "refund_store_fault", "response": "Agreed"})
        self.assertIn("Agreed", self.page(self.shopper, "returns:return_detail", ret.pk))
        self.assertIn("Agreed", self.page(boss, "returns:appeals"))
        self.page(staff, "returns:store_returns", so.store_id)

    def carry_free(self, ret):
        claim = self.claim(self.pickup_mission(ret))
        self.pick_up(claim)
        _, error = self.complete(claim, cash=False)
        self.assertIsNone(error)

    def test_waive_button(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        self.post(self.shopper, "returns:waive_appeal", [ret.pk])
        self.assertIn(self.trip_back(ret), delivery_services.open_missions())

    def test_appeals_are_for_platform_staff_only(self):
        ret, _, _ = self.returned()
        self.verdict(ret, accepted=False)
        self.appeal(ret)
        self.client.force_login(self.shopper)
        self.assertEqual(self.client.get(reverse("returns:appeals")).status_code, 403)
        response = self.client.post(
            reverse("returns:decide_appeal", args=[ret.pk]),
            {"ruling": "refund", "response": "me"},
        )
        self.assertEqual(response.status_code, 403)
