"""Return pickups, pickup addresses, commission reversal, email and former staff."""

from decimal import Decimal as D
from importlib import import_module

from django.apps import apps
from django.urls import reverse

from delivery import services as delivery_services
from delivery.models import DeliveryMission, StorePickupLocation
from fulfillment.models import OrderClaim
from merchant_interface.models import Membership, MembershipChangeRequest
from merchant_interface.views import _notify_store_owners
from notifications.models import Notification
from payments import services as payments
from payments import tests_issues_11_15 as commission_tests

from . import services as return_services
from .tests import ReturnsTestCase


class ReturnPickupAndAddressTests(ReturnsTestCase):
    def test_pickup_can_be_failed_before_collecting_but_not_after(self):
        _, _, item = self.delivered()
        ret = self.file(item, 1)
        claim = self.claim(self.pickup_mission(ret), self.courier)
        page = self.client
        page.force_login(self.courier)
        response = page.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertContains(response, "Report Return Failure")

        self.pick_up(claim, self.courier)
        _, error = delivery_services.report_return_failure(
            claim_id=claim.pk, user=self.courier, reason="unreachable"
        )
        self.assertIsNotNone(error)
        response = page.get(reverse("delivery:claim_detail", args=[claim.pk]))
        self.assertNotContains(response, "Report Return Failure")

    def test_saving_a_pickup_address_releases_waiting_orders(self):
        order = self.new_order()
        store_order = self.add_store_order(order)
        StorePickupLocation.objects.filter(store=store_order.store).delete()
        store_order.status = "Shipped"
        store_order.save()
        missions = DeliveryMission.objects.filter(store_order=store_order, kind="pickup")
        self.assertEqual(missions.count(), 0)
        location = StorePickupLocation.objects.create(
            store=store_order.store, address="1 Market St", phone="01012345678"
        )
        location.save()
        self.assertEqual(missions.count(), 1)


class FormerStaffTests(ReturnsTestCase):
    def test_former_owner_is_not_notified_and_their_requests_are_closed(self):
        _, store_order, _ = self.delivered()
        store = store_order.store
        stay = self.make_staff(store, "owner")
        gone = self.make_staff(store, "owner")
        helper = self.make_staff(store)
        Membership.objects.filter(user=stay, store=store).update(wage=D("90"))
        request = MembershipChangeRequest.objects.create(
            membership=Membership.objects.get(user=helper, store=store),
            requested_by=gone,
            new_role="helper",
            new_wage_type="salary",
            new_wage=D("100"),
        )
        self.client.force_login(gone)
        membership = Membership.objects.get(user=gone, store=store)
        self.client.post(reverse("remove_membership", args=[membership.pk]))

        request.refresh_from_db()
        self.assertEqual(request.status, "rejected")
        Notification.objects.all().delete()
        _notify_store_owners(store, "Pay changed")
        self.assertFalse(Notification.objects.filter(recipient=gone).exists())
        self.assertTrue(Notification.objects.filter(recipient=stay).exists())


class CommissionShortfallTests(ReturnsTestCase):
    def setUp(self):
        super().setUp()
        self.store = commission_tests.make_store("Reversal Shop")
        self.helper = self.make_staff(self.store, "helper")
        Membership.objects.filter(user=self.helper, store=self.store).update(
            wage_type="percentage", wage=D("10.00")
        )

    _delivered_with_commission = (
        commission_tests.CommissionReversalTests._delivered_with_commission
    )

    def _refund_one(self, item):
        ret = self.file(item, 1)
        self.carry_to_store(ret)
        inspection = self.claim_inspection(ret)
        _, error = return_services.finish_inspection(
            claim_id=inspection.pk, user=inspection.claimant, accepted=True, note="Checked"
        )
        self.assertIsNone(error)

    def test_two_half_returns_reverse_the_whole_commission(self):
        _, _, item, claim = self._delivered_with_commission()
        self._refund_one(item)
        self._refund_one(item)
        claim.refresh_from_db()
        self.assertEqual(claim.commission_reversed, D("9.00"))
        self.assertEqual(payments.wallet_balance(self.helper), D("0.00"))

    def test_withdrawn_commission_is_owed_and_later_recovered(self):
        _, _, item, claim = self._delivered_with_commission()
        payments.withdraw(self.helper, "9.00")
        self._refund_one(item)
        claim.refresh_from_db()
        self.assertEqual(claim.commission_owed, D("4.50"))

        self._delivered_with_commission()  # earns another 9.00
        claim.refresh_from_db()
        self.assertEqual(claim.commission_owed, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.helper), D("4.50"))

    def test_backfill_records_earlier_reversals(self):
        _, _, item, claim = self._delivered_with_commission()
        self._refund_one(item)
        OrderClaim.objects.filter(pk=claim.pk).update(commission_reversed=0)
        migration = import_module("fulfillment.migrations.0005_backfill_commission_reversed")
        migration.backfill(apps, None)
        claim.refresh_from_db()
        self.assertEqual(claim.commission_reversed, D("4.50"))
