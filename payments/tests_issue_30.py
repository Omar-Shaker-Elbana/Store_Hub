"""Issue 30: payroll is run by a scheduled job, never by a page view, and
running the job twice never pays anything extra."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from delivery.tests import make_store, make_user
from merchant_interface.models import Membership

from . import services
from .models import LedgerEntry, PayrollRun

FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]
D = Decimal


def fund(account, amount):
    with transaction.atomic():
        locked = services._lock(account)
        services._post(locked, D(amount), "sale", "test funding")


def next_month_day_one():
    first = timezone.now().date().replace(day=1)
    first_of_next = (first + timedelta(days=40)).replace(day=1)
    return timezone.make_aware(datetime.combine(first_of_next, time(12)))


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class PayrollPagesReadOnlyTests(TestCase):
    def setUp(self):
        self.store = make_store("Payroll Read Shop")
        self.owner = make_user("payroll-owner")
        Membership.objects.create(
            user=self.owner,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=D("100.00"),
            join_date=date(2026, 1, 1),
        )
        treasury = services.store_account(self.store)
        fund(treasury, "200.00")
        # Make the sale look older than this month so a month is due.
        LedgerEntry.objects.filter(account=treasury).update(
            created_at=timezone.now() - timedelta(days=45)
        )

    def assert_no_payroll_moved(self):
        self.assertEqual(PayrollRun.objects.count(), 0)
        self.assertEqual(services.wallet_balance(self.owner), D("0.00"))
        treasury = services.store_account(self.store)
        self.assertEqual(treasury.balance, D("200.00"))

    def test_wallet_get_does_not_run_payroll(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("payments:wallet")).status_code, 200)
        self.assert_no_payroll_moved()

    def test_platform_get_does_not_run_payroll(self):
        root = make_user("root30", is_staff=True, is_superuser=True)
        self.client.force_login(root)
        self.assertEqual(self.client.get(reverse("payments:platform")).status_code, 200)
        self.assert_no_payroll_moved()

    def test_store_overview_get_does_not_run_payroll(self):
        self.client.force_login(self.owner)
        url = reverse("fulfillment:store_overview", args=[self.store.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assert_no_payroll_moved()


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class ScheduledPayrollJobTests(TestCase):
    def test_running_the_scheduled_job_twice_pays_nothing_extra(self):
        store = make_store("Scheduled Job Shop")
        owner = make_user("job-owner")
        Membership.objects.create(
            user=owner,
            store=store,
            role="owner",
            wage_type="percentage",
            wage=D("100.00"),
            join_date=date(2026, 1, 1),
        )
        fund(services.store_account(store), "200.00")
        future = next_month_day_one() + timedelta(days=2)

        with patch("payments.services.timezone.now", return_value=future):
            call_command("run_payroll", stdout=StringIO())
            self.assertEqual(PayrollRun.objects.count(), 1)
            self.assertEqual(services.wallet_balance(owner), D("200.00"))

            # Run the scheduled job again: nothing extra is paid.
            call_command("run_payroll", stdout=StringIO())
            self.assertEqual(PayrollRun.objects.count(), 1)
            self.assertEqual(services.wallet_balance(owner), D("200.00"))
            treasury = services.store_account(store)
            self.assertEqual(treasury.balance, D("0.00"))
            self.assertEqual(
                LedgerEntry.objects.filter(account__user=owner, kind="profit_share").count(),
                1,
            )

    def test_direct_store_month_run_is_idempotent_too(self):
        from payments.services import run_payroll

        store = make_store("Direct Run Shop")
        owner = make_user("direct-owner")
        Membership.objects.create(
            user=owner,
            store=store,
            role="owner",
            wage_type="percentage",
            wage=D("100.00"),
            join_date=date(2026, 1, 1),
        )
        fund(services.store_account(store), "75.00")
        period = date(2026, 3, 1)
        self.assertIsNotNone(run_payroll(store, period))
        self.assertIsNone(run_payroll(store, period))
        self.assertEqual(services.wallet_balance(owner), D("75.00"))
        self.assertEqual(PayrollRun.objects.filter(store=store, period=period).count(), 1)
