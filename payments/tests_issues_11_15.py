"""Regression tests for code-review issues 12-15.

12: an unfinished month is not paid early, nobody is paid twice, later joiners
    are still paid for that month.
13: each month uses the role/wage that applied then, prorated on changes;
    departed staff receive what they earned; effective-dated pay history.
14: removing staff deactivates the membership instead of deleting work
    history; commission on finished work is still paid on delivery; the former
    member loses access immediately.
15: commission paid on delivery is reversed proportionally on refund, and the
    rule is shown to staff.
"""

import calendar
from datetime import date, timedelta
from decimal import Decimal as D

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from delivery.models import DeliveryMission, StorePickupLocation
from delivery.tests import make_store, make_user
from fulfillment import services as fulfillment_services
from merchant_interface.models import Membership, MembershipTerm
from returns import services as return_services
from returns.tests import ReturnsTestCase

from . import services
from .models import LedgerEntry, PayrollRun
from .rates import money
from .tests import fund, member


def first_of_next_month_plus():
    today = timezone.now().date().replace(day=1)
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return timezone.make_aware(
        timezone.datetime.combine(date(year, month, 1) + timedelta(days=2), timezone.datetime.min.time())
    )


# ---------------------------------------------------------------------------
# Issue 12: early payroll
# ---------------------------------------------------------------------------


class EarlyPayrollTests(TestCase):
    def setUp(self):
        self.store = make_store("Early Payroll Shop")
        self.treasury = services.store_account(self.store)
        self.owner = make_user("owner12")
        self.helper = make_user("helper12")
        member(self.owner, self.store, "owner", "percentage", D("100.00"))
        member(self.helper, self.store, "helper", "salary", D("30.00"))
        fund(self.treasury, "200.00")

    def test_unfinished_month_pays_nothing_and_is_never_paid_twice(self):
        self.assertEqual(services.run_payroll_now(), 0)
        self.assertFalse(PayrollRun.objects.exists())
        self.assertEqual(services.wallet_balance(self.owner), D("0.00"))
        self.assertEqual(services.wallet_balance(self.helper), D("0.00"))

        later = first_of_next_month_plus()
        self.assertEqual(services.run_payroll_now(now=later), 1)
        self.assertEqual(services.wallet_balance(self.helper), D("30.00"))
        self.assertEqual(services.wallet_balance(self.owner), D("170.00"))
        entries = LedgerEntry.objects.count()
        self.assertEqual(services.run_payroll_now(now=later), 0)
        self.assertEqual(LedgerEntry.objects.count(), entries)
        self.assertEqual(PayrollRun.objects.count(), 1)

    def test_later_joiner_is_paid_for_the_month_after_it_finishes(self):
        fund(self.treasury, "1000.00")
        month = timezone.now().date().replace(day=1)
        join_day = 10
        late = make_user("later-joiner")
        member(late, self.store, "helper", "salary", D("310.00"), join_date=date(month.year, month.month, join_day))
        later = first_of_next_month_plus()
        self.assertEqual(services.run_payroll_now(now=later), 1)
        days = calendar.monthrange(month.year, month.month)[1]
        expected = money(D("310.00") * D(days - join_day + 1) / D(days))
        self.assertEqual(services.wallet_balance(late), expected)
        self.assertGreater(services.wallet_balance(late), D("0.00"))


# ---------------------------------------------------------------------------
# Issue 13: effective-dated wages and departed staff
# ---------------------------------------------------------------------------


class PayrollHistoryTests(TestCase):
    def setUp(self):
        self.store = make_store("History Shop")
        self.treasury = services.store_account(self.store)
        self.helper = make_user("history-helper")
        fund(self.treasury, "1000.00")

    def test_effective_dated_terms_prorate_a_mid_month_raise(self):
        m = member(self.helper, self.store, "helper", "salary", D("60.00"))
        m.terms.all().delete()
        MembershipTerm.objects.create(
            membership=m, role="helper", wage_type="salary",
            wage=D("30.00"), effective_from=date.min, effective_to=date(2026, 4, 15),
        )
        MembershipTerm.objects.create(
            membership=m, role="helper", wage_type="salary",
            wage=D("60.00"), effective_from=date(2026, 4, 16), effective_to=None,
        )
        march = services.run_payroll(self.store, date(2026, 3, 1))
        self.assertEqual(march.salaries_due, D("30.00"))
        april = services.run_payroll(self.store, date(2026, 4, 1))
        # 15 days at $30 + 15 days at $60 (April has 30 days)
        self.assertEqual(april.salaries_due, D("45.00"))
        self.assertEqual(services.wallet_balance(self.helper), D("75.00"))

    def test_a_raise_does_not_rewrite_earlier_months_and_stores_effective_dates(self):
        m = member(self.helper, self.store, "helper", "salary", D("30.00"))
        april = services.run_payroll(self.store, date(2026, 4, 1))
        self.assertEqual(april.salaries_due, D("30.00"))
        today = timezone.now().date()
        m.wage = D("60.00")
        m.save()

        terms = list(m.terms.order_by("effective_from", "id"))
        self.assertEqual(len(terms), 2)
        self.assertEqual(terms[0].wage, D("30.00"))
        self.assertEqual(terms[0].effective_to, today - timedelta(days=1))
        self.assertEqual(terms[1].wage, D("60.00"))
        self.assertEqual(terms[1].effective_from, today)
        self.assertIsNone(terms[1].effective_to)

        # A month before the raise still pays the old wage, not the current one.
        may = services.run_payroll(self.store, date(2026, 5, 1))
        self.assertEqual(may.salaries_due, D("30.00"))

    def test_departed_staff_receive_what_they_earned_and_nothing_afterwards(self):
        m = member(self.helper, self.store, "helper", "salary", D("30.00"))
        m.terms.all().delete()
        MembershipTerm.objects.create(
            membership=m, role="helper", wage_type="salary",
            wage=D("30.00"), effective_from=date(2026, 1, 1), effective_to=date(2026, 4, 20),
        )
        m.is_active = False
        m.end_date = date(2026, 4, 20)
        m.save(update_fields=["is_active", "end_date"])

        april = services.run_payroll(self.store, date(2026, 4, 1))
        self.assertEqual(april.salaries_due, D("20.00"))  # 20 of 30 days
        self.assertEqual(services.wallet_balance(self.helper), D("20.00"))
        may = services.run_payroll(self.store, date(2026, 5, 1))
        self.assertEqual(may.salaries_due, D("0.00"))
        self.assertEqual(services.wallet_balance(self.helper), D("20.00"))


# ---------------------------------------------------------------------------
# Issue 14: removing staff must not erase claims, wages or earned commission
# ---------------------------------------------------------------------------


class StaffRemovalHistoryTests(ReturnsTestCase):
    def setUp(self):
        super().setUp()
        self.store = make_store("Removal Shop")
        StorePickupLocation.objects.update_or_create(
            store=self.store,
            defaults={"address": "1 Market St, Cairo", "phone": "+201001234567"},
        )
        self.owner = self.make_staff(self.store, "owner")
        Membership.objects.filter(user=self.owner, store=self.store).update(
            wage_type="percentage", wage=D("100.00")
        )
        self.helper = self.make_staff(self.store, "helper")
        Membership.objects.filter(user=self.helper, store=self.store).update(
            wage_type="percentage", wage=D("10.00")
        )
        self.client.force_login(self.owner)

    def _started_order(self):
        order = self.new_order()
        so = self.add_store_order(order, store=self.store, qty=2, price=D("50.00"))
        claim, error = fulfillment_services.claim_store_order(
            store_order_id=so.pk, store=self.store, user=self.helper
        )
        self.assertIsNone(error)
        claim, error = fulfillment_services.finish_claim(claim_id=claim.pk, user=self.helper)
        self.assertIsNone(error)
        return order, so, claim

    def _deliver(self, order, so):
        self.deliver_pickup(so)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        claim = self.claim(dropoff)
        self.pick_up(claim)
        _, error = self.complete(claim)
        self.assertIsNone(error)

    def test_removal_deactivates_membership_preserves_claim_and_pays_commission(self):
        order, so, claim = self._started_order()
        helper_membership = Membership.objects.get(user=self.helper, store=self.store)
        response = self.client.post(
            reverse("remove_membership", args=[helper_membership.pk])
        )
        self.assertEqual(response.status_code, 302)
        helper_membership.refresh_from_db()
        self.assertFalse(helper_membership.is_active)
        self.assertIsNotNone(helper_membership.end_date)

        # History survives and the commission earned before removal is paid
        # on delivery, from the snapshotted wage terms.
        claim.refresh_from_db()
        self.assertEqual(claim.membership_id, helper_membership.pk)
        self.assertEqual(claim.wage_type_at_claim, "percentage")
        self.assertEqual(claim.wage_at_claim, D("10.00"))
        self._deliver(order, so)
        claim.refresh_from_db()
        self.assertEqual(claim.wage_earned, D("9.00"))
        self.assertEqual(services.wallet_balance(self.helper), D("9.00"))

    def test_former_member_loses_access_immediately(self):
        helper_membership = Membership.objects.get(user=self.helper, store=self.store)
        self.client.post(reverse("remove_membership", args=[helper_membership.pk]))
        self.client.force_login(self.helper)

        self.assertIsNone(fulfillment_services.eligible_membership(self.helper, self.store))
        self.assertFalse(return_services.is_store_member(self.helper, self.store))
        order = self.new_order()
        so = self.add_store_order(order, store=self.store)
        claim, error = fulfillment_services.claim_store_order(
            store_order_id=so.pk, store=self.store, user=self.helper
        )
        self.assertIsNone(claim)
        self.assertIsNotNone(error)
        self.assertRedirects(
            self.client.get(reverse("fulfillment:work_pool", args=[self.store.pk])),
            reverse("create_store"),
            fetch_redirect_response=False,
        )

    def test_hard_deleted_membership_does_not_cascade_delete_claims(self):
        order, so, claim = self._started_order()
        Membership.objects.filter(user=self.helper, store=self.store).delete()
        claim.refresh_from_db()
        self.assertIsNone(claim.membership)
        self.assertEqual(claim.wage_at_claim, D("10.00"))
        self.assertEqual(claim.role_at_claim, "helper")


# ---------------------------------------------------------------------------
# Issue 15: commission reversed on refund, and rule shown to staff
# ---------------------------------------------------------------------------


class CommissionReversalTests(ReturnsTestCase):
    def setUp(self):
        super().setUp()
        self.store = make_store("Reversal Shop")
        self.helper = self.make_staff(self.store, "helper")
        Membership.objects.filter(user=self.helper, store=self.store).update(
            wage_type="percentage", wage=D("10.00")
        )

    def _delivered_with_commission(self):
        order = self.new_order()
        so = self.add_store_order(order, store=self.store, qty=2, price=D("50.00"))
        StorePickupLocation.objects.update_or_create(
            store=self.store,
            defaults={"address": "1 Market St, Cairo", "phone": "+201001234567"},
        )
        claim, error = fulfillment_services.claim_store_order(
            store_order_id=so.pk, store=self.store, user=self.helper
        )
        self.assertIsNone(error)
        claim, error = fulfillment_services.finish_claim(claim_id=claim.pk, user=self.helper)
        self.assertIsNone(error)
        self.deliver_pickup(so)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        delivery_claim = self.claim(dropoff)
        self.pick_up(delivery_claim)
        _, error = self.complete(delivery_claim)
        self.assertIsNone(error)
        return order, so, so.items.get(), claim

    def test_refund_reverses_the_refunded_share_of_commission(self):
        order, so, item, claim = self._delivered_with_commission()
        self.assertEqual(services.wallet_balance(self.helper), D("9.00"))
        treasury_before = services.store_account(self.store).balance
        self.assertEqual(treasury_before, D("81.00"))

        StorePickupLocation.objects.update_or_create(
            store=self.store,
            defaults={"address": "1 Market St, Cairo", "phone": "+201001234567"},
        )
        ret = self.file(item, 1)  # $50 of the $100 order: half the sale
        self.carry_to_store(ret)
        claim_inspection = self.claim_inspection(ret)
        _, error = return_services.finish_inspection(
            claim_id=claim_inspection.pk, user=claim_inspection.claimant,
            accepted=True, note="Checked",
        )
        self.assertIsNone(error)

        self.assertEqual(services.wallet_balance(self.helper), D("4.50"))
        claim.refresh_from_db()
        self.assertEqual(claim.wage_earned, D("4.50"))
        reversals = LedgerEntry.objects.filter(kind="commission_reversal")
        self.assertEqual(reversals.count(), 2)
        self.assertEqual(
            reversals.get(account__user=self.helper).amount, D("-4.50")
        )
        self.assertEqual(
            services.store_account(self.store).balance, treasury_before - D("45.00") + D("4.50")
        )
        # Calling refund again is a no-op (no double reversal).
        self.assertIsNone(services.refund_return(ret))
        self.assertEqual(services.wallet_balance(self.helper), D("4.50"))
        self.assertEqual(LedgerEntry.objects.filter(kind="commission_reversal").count(), 2)

    def test_staff_pages_explain_the_commission_reversal_rule(self):
        order = self.new_order()
        so = self.add_store_order(order, store=self.store)
        claim, error = fulfillment_services.claim_store_order(
            store_order_id=so.pk, store=self.store, user=self.helper
        )
        self.assertIsNone(error)
        self.client.force_login(self.helper)
        pool = self.client.get(reverse("fulfillment:work_pool", args=[self.store.pk]))
        self.assertContains(pool, "commission on the refunded share is reversed")
        detail = self.client.get(reverse("fulfillment:claim_detail", args=[claim.pk]))
        self.assertContains(detail, "commission on the refunded share is reversed")
