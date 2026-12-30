"""Earnings stay held while they can still be refunded, and a refund the
treasury can't cover becomes the store's debt."""

from datetime import timedelta
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone

from orders.models import Order
from returns import services as return_services
from returns.tests import ReturnsTestCase

from . import services
from .models import Account, PayrollRun
from .tests import aware, fund


class EarningsHoldTests(ReturnsTestCase):
    """One delivered order of 2 x $50: $90 reaches the treasury."""

    def setUp(self):
        super().setUp()
        self.order, self.so, self.item = self.delivered()
        self.store = self.so.store
        self.owner = self.make_staff(self.store, "owner")
        self.store.membership_set.filter(user=self.owner).update(wage=D("100"))
        self.month = timezone.now().date().replace(day=1)

    def age(self, days):
        Order.objects.filter(pk=self.order.pk).update(
            delivered_at=timezone.now() - timedelta(days=days)
        )

    def inspect(self, ret, accepted=True):
        claim = self.claim_inspection(ret)
        _, error = return_services.finish_inspection(
            claim_id=claim.pk, user=claim.claimant, accepted=accepted, note="Checked"
        )
        self.assertIsNone(error)

    def test_money_is_held_during_the_window_and_released_after(self):
        self.assertEqual(services.store_funds(self.store)["held"], D("90.00"))
        self.age(15)
        self.assertEqual(services.store_funds(self.store)["held"], D("0.00"))

    def test_an_early_payroll_cannot_pay_out_held_money(self):
        services.run_payroll_now()
        self.assertEqual(services.wallet_balance(self.owner), D("0.00"))
        self.assertEqual(self.treasury(self.store).balance, D("90.00"))

    def test_cleared_money_is_paid_out_once_the_month_finishes(self):
        self.age(15)
        # An unfinished month is never paid early; once it ends the cleared
        # money goes out in full.
        self.assertEqual(services.run_payroll_now(), 0)
        self.assertEqual(services.wallet_balance(self.owner), D("0.00"))
        services.run_payroll_now(now=timezone.now() + timedelta(days=40))
        self.assertEqual(services.wallet_balance(self.owner), D("90.00"))

    def test_a_pending_return_keeps_its_value_held_after_the_window(self):
        self.file(self.item, 1)
        self.age(15)
        self.assertEqual(services.store_funds(self.store)["held"], D("45.00"))

    def test_salaries_wait_for_held_money_then_get_paid_in_full(self):
        helper = self.make_staff(self.store)
        self.store.membership_set.filter(user=helper).update(
            wage_type="salary", wage=D("40"), join_date=None
        )
        day_one = aware(services.next_month(self.month))
        Order.objects.filter(pk=self.order.pk).update(delivered_at=day_one - timedelta(days=1))
        self.assertEqual(services.close_due_payrolls(now=day_one), 0)
        self.assertFalse(PayrollRun.objects.exists())
        self.assertEqual(services.close_due_payrolls(now=day_one + timedelta(days=15)), 1)
        self.assertEqual(services.wallet_balance(helper), D("40.00"))

    def test_an_early_close_never_skips_a_waiting_month(self):
        helper = self.make_staff(self.store)
        self.store.membership_set.filter(user=helper).update(
            wage_type="salary", wage=D("40"), join_date=None
        )
        next_month_day_one = aware(services.next_month(self.month))
        Order.objects.filter(pk=self.order.pk).update(
            delivered_at=next_month_day_one - timedelta(days=1)
        )
        self.assertEqual(services.run_payroll_now(now=next_month_day_one), 0)
        self.assertFalse(PayrollRun.objects.exists())

    def test_uncovered_refund_becomes_debt_and_is_taken_from_the_next_sale(self):
        self.age(13)
        treasury = self.treasury(self.store)
        fund(treasury, "-90.00", kind="withdrawal")  # already spent
        ret = self.file(self.item, 2)
        self.carry_to_store(ret)
        self.inspect(ret)
        treasury.refresh_from_db()
        self.assertEqual((treasury.balance, treasury.debt), (D("0.00"), D("90.00")))

        order = self.new_order()
        so = self.add_store_order(order, store=self.store, qty=3)  # $150
        self.deliver_pickup(so)
        self.pack(order)
        claim = self.claim(order.delivery_missions.get(kind="dropoff"))
        self.pick_up(claim)
        _, error = self.complete(claim)
        self.assertIsNone(error)
        treasury.refresh_from_db()
        self.assertEqual((treasury.balance, treasury.debt), (D("45.00"), D("0.00")))
        self.assertEqual(services.platform_summary()["repaid_total"], D("90.00"))
        for account in Account.objects.all():
            self.assertEqual(account.balance, sum(e.amount for e in account.entries.all()))

    def test_pages_show_the_hold_and_render(self):
        self.client.force_login(self.owner)
        page = self.client.get(reverse("fulfillment:store_overview", args=[self.store.pk]))
        self.assertContains(page, "Held for returns: <strong>$90.00</strong>")
        boss = self.make_staff(self.store)
        boss.is_superuser = boss.is_staff = True
        boss.save()
        self.client.force_login(boss)
        self.assertContains(self.client.get(reverse("payments:platform")), "Owed by stores")
