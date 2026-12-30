"""Tests for issue 6: courier cash owed, remittances, withdrawal hold and
cash-mission limit, and the collected = remitted + outstanding reconciliation."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse

from delivery import services as delivery_services
from delivery.models import DeliveryMission
from delivery.tests import DeliveryTestCase

from . import services
from .models import CourierCash, CourierCashEntry, CourierRemittance

D = Decimal
User = get_user_model()


class CourierCashTests(DeliveryTestCase):
    def deliver_cash_order(self, price=D("50.00"), qty=2):
        order, [so] = self.order_with_stores(1)
        so.subtotal = price * qty
        so.save(update_fields=["subtotal"])
        self.deliver_pickup(so)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        result, error = self.complete(claim, self.courier2)
        self.assertIsNone(error)
        return order, dropoff, claim

    def test_cash_collection_adds_to_per_courier_outstanding_and_reconciles(self):
        _, dropoff, claim = self.deliver_cash_order()
        cash = CourierCash.objects.get(courier=self.courier2)
        self.assertEqual(cash.collected, dropoff.cod_amount)
        self.assertEqual(cash.remitted, D("0.00"))
        self.assertEqual(cash.outstanding, dropoff.cod_amount)
        self.assertFalse(CourierCash.objects.filter(courier=self.courier).exists())

        entries = CourierCashEntry.objects.filter(courier=self.courier2)
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries[0].kind, CourierCashEntry.COLLECTION)
        self.assertEqual(entries[0].amount, dropoff.cod_amount)
        self.assertEqual(entries[0].claim_id, claim.pk)
        self.assertEqual(entries[0].ref, f"delivery_claim:{claim.pk}")
        self.assertEqual(entries[0].order_id, dropoff.order_id)

        summary = services.courier_cash_summary()
        totals = summary["totals"]
        self.assertEqual(totals["collected"], dropoff.cod_amount)
        self.assertEqual(totals["remitted"], D("0.00"))
        self.assertEqual(totals["outstanding"], dropoff.cod_amount)
        self.assertEqual(totals["collected"], totals["remitted"] + totals["outstanding"])

    def test_recording_the_same_cash_collection_twice_is_idempotent(self):
        _, dropoff, claim = self.deliver_cash_order()
        before = CourierCash.objects.get(courier=self.courier2).collected
        self.assertIsNone(
            services.record_cash_collection(
                self.courier2, dropoff.cod_amount, claim=claim, order_id=dropoff.order_id
            )
        )
        self.assertEqual(CourierCash.objects.get(courier=self.courier2).collected, before)
        self.assertEqual(
            CourierCashEntry.objects.filter(courier=self.courier2).count(), 1
        )

    def test_remittance_records_and_reconciles_on_platform_page(self):
        _, dropoff, _ = self.deliver_cash_order()
        superuser = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="pass"
        )
        self.client.force_login(superuser)
        url = reverse("payments:courier_cash")

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(self.courier2))
        self.assertContains(response, f"${dropoff.cod_amount:.2f}")

        amount = dropoff.cod_amount - D("10.00")
        response = self.client.post(
            url,
            {"courier_id": self.courier2.pk, "amount": str(amount), "note": "End of shift"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        remittance = CourierRemittance.objects.get(courier=self.courier2)
        self.assertEqual(remittance.amount, amount)
        self.assertEqual(remittance.note, "End of shift")
        self.assertEqual(remittance.recorded_by, superuser)
        self.assertEqual(CourierCashEntry.objects.filter(kind=CourierCashEntry.REMITTANCE).count(), 1)

        cash = CourierCash.objects.get(courier=self.courier2)
        self.assertEqual(cash.collected, dropoff.cod_amount)
        self.assertEqual(cash.remitted, amount)
        self.assertEqual(cash.outstanding, D("10.00"))
        summary = services.courier_cash_summary()
        self.assertEqual(
            summary["totals"]["collected"],
            summary["totals"]["remitted"] + summary["totals"]["outstanding"],
        )
        self.assertContains(response, "End of shift")

        # Cannot remit more than the courier owes.
        with self.assertRaises(services.WalletError):
            services.record_remittance(self.courier2, "10.01")

        self.client.post(url, {"courier_id": self.courier2.pk, "amount": "10.00"})
        self.assertEqual(CourierCash.objects.get(courier=self.courier2).outstanding, D("0.00"))

    def test_withdrawals_blocked_while_cash_outstanding_and_allowed_after_remitting(self):
        _, dropoff, _ = self.deliver_cash_order()
        self.assertEqual(services.wallet_balance(self.courier2), D("20.00"))
        self.assertEqual(services.available_to_withdraw(self.courier2), D("0.00"))
        with self.assertRaises(services.WalletError) as ctx:
            services.withdraw(self.courier2, "10.00")
        self.assertIn("unremitted cash", str(ctx.exception))

        self.client.force_login(self.courier2)
        response = self.client.post(reverse("payments:withdraw"), {"amount": "10.00"}, follow=True)
        self.assertEqual(services.wallet_balance(self.courier2), D("20.00"))
        self.assertContains(response, "You are holding")

        services.record_remittance(self.courier2, dropoff.cod_amount)
        self.assertEqual(services.available_to_withdraw(self.courier2), D("20.00"))
        services.withdraw(self.courier2, "20.00")
        self.assertEqual(services.wallet_balance(self.courier2), D("0.00"))

    @override_settings(COURIER_CASH_LIMIT=D("200.00"))
    def test_cash_limit_stops_further_cash_missions_until_remitting(self):
        order1, dropoff1, _ = self.deliver_cash_order()
        self.assertGreater(dropoff1.cod_amount, D("50.00"))
        _, _, dropoff2 = self.order_at_warehouse(1)

        claim, error = delivery_services.claim_mission(
            mission_id=dropoff2.pk, user=self.courier2
        )
        self.assertIsNone(claim)
        self.assertIn("unremitted cash", error)

        # Remitting enough to get back under the limit allows the next mission.
        services.record_remittance(
            self.courier2, dropoff1.cod_amount - D("20.00")
        )
        claim, error = delivery_services.claim_mission(
            mission_id=dropoff2.pk, user=self.courier2
        )
        self.assertIsNone(error)
        self.assertEqual(claim.courier_id, self.courier2.pk)

    def test_non_cash_and_failed_deliveries_create_no_cash_owed(self):
        order, [so] = self.order_with_stores(1, payment_type="card")
        self.deliver_pickup(so)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        claim = self.claim(dropoff, self.courier2)
        self.pick_up(claim, self.courier2)
        self.complete(claim, self.courier2, cash=False)
        self.assertFalse(CourierCash.objects.exists())

        order2, dropoff2, _ = self.deliver_cash_order()
        _, _, dropoff3 = self.order_at_warehouse(1)
        claim3 = self.claim(dropoff3, self.courier2)
        self.pick_up(claim3, self.courier2)
        from datetime import timedelta

        from django.utils import timezone

        from delivery.models import DeliveryClaim

        DeliveryClaim.objects.filter(pk=claim3.pk).update(
            picked_up_at=timezone.now() - timedelta(minutes=20)
        )
        result, error = delivery_services.fail_delivery(
            claim_id=claim3.pk, user=self.courier2, reason="refused"
        )
        self.assertIsNone(error)
        self.assertEqual(
            CourierCash.objects.get(courier=self.courier2).outstanding,
            dropoff2.cod_amount,
        )

    def test_platform_cash_page_requires_superuser(self):
        self.client.force_login(self.courier2)
        self.assertEqual(
            self.client.get(reverse("payments:courier_cash")).status_code, 403
        )
        self.assertEqual(
            self.client.post(
                reverse("payments:courier_cash"),
                {"courier_id": self.courier2.pk, "amount": "10"},
            ).status_code,
            403,
        )
