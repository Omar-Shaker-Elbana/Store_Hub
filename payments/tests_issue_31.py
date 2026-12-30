"""Issue 31: deleting a user never erases ledger history; ledger rows are
protected from deletion and users with financial history are deactivated or
anonymised."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.urls import reverse

from delivery.tests import make_courier, make_store, make_user
from payments import services
from payments.models import (
    Account,
    CourierCashEntry,
    LedgerEntry,
)
from users.services import (
    deactivate_and_anonymize_user,
    delete_or_anonymize_user,
    has_financial_history,
)

User = get_user_model()
D = Decimal


class LedgerProtectionTests(TestCase):
    def setUp(self):
        self.user = make_user("ledger-owner")
        self.wallet = services.user_account(self.user)
        with transaction.atomic():
            locked = services._lock(self.wallet)
            services._post(locked, D("50.00"), "sale", "test earning")
        self.entry = self.wallet.entries.get()

    def test_deleting_user_with_ledger_is_blocked_by_database(self):
        with self.assertRaises(ProtectedError):
            self.user.delete()
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(LedgerEntry.objects.filter(pk=self.entry.pk).count(), 1)
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, D("50.00"))

    def test_single_ledger_row_delete_is_refused(self):
        with self.assertRaises(ProtectedError):
            self.entry.delete()
        self.assertTrue(LedgerEntry.objects.filter(pk=self.entry.pk).exists())

    def test_queryset_ledger_delete_is_refused(self):
        with self.assertRaises(ProtectedError):
            LedgerEntry.objects.filter(pk=self.entry.pk).delete()
        with self.assertRaises(ProtectedError):
            LedgerEntry.objects.all().delete()
        self.assertTrue(LedgerEntry.objects.filter(pk=self.entry.pk).exists())

    def test_account_with_ledger_cannot_be_deleted(self):
        with self.assertRaises(ProtectedError):
            self.wallet.delete()
        with self.assertRaises(ProtectedError):
            Account.objects.filter(pk=self.wallet.pk).delete()
        self.assertTrue(Account.objects.filter(pk=self.wallet.pk).exists())

    def test_courier_cash_entries_protect_the_courier(self):
        courier = make_courier("cash-courier")
        CourierCashEntry.objects.create(
            courier=courier,
            kind=CourierCashEntry.COLLECTION,
            amount=D("20.00"),
        )
        with self.assertRaises(ProtectedError):
            courier.delete()
        self.assertTrue(User.objects.filter(pk=courier.pk).exists())

    def test_user_without_financial_history_can_still_be_deleted(self):
        plain = make_user("no-money-user")
        pk = plain.pk
        plain.delete()
        self.assertFalse(User.objects.filter(pk=pk).exists())


class UserAnonymisationTests(TestCase):
    def setUp(self):
        self.user = make_user("alice")
        self.user.first_name = "Alice"
        self.user.last_name = "Smith"
        self.user.save()
        self.user.profile.phone = "01012345678"
        self.user.profile.address1 = "1 Nile Street"
        self.user.profile.save()
        self.wallet = services.user_account(self.user)
        with transaction.atomic():
            locked = services._lock(self.wallet)
            services._post(locked, D("75.00"), "salary", "January salary")

    def test_service_deactivates_and_anonymises_without_touching_ledger(self):
        from allauth.account.models import EmailAddress

        old_email = self.user.email or "alice31@example.com"
        EmailAddress.objects.create(
            user=self.user, email=old_email, primary=True, verified=True
        )
        old_pk = self.user.pk
        updated = deactivate_and_anonymize_user(self.user)

        self.assertFalse(updated.is_active)
        self.assertEqual(updated.username, f"deactivated-user-{old_pk}")
        self.assertNotIn("alice", updated.email)
        self.assertFalse(EmailAddress.objects.filter(email__iexact=old_email).exists())
        self.assertEqual(updated.first_name, "")
        self.assertEqual(updated.last_name, "")
        self.assertFalse(updated.has_usable_password())
        self.user.profile.refresh_from_db()
        self.assertIsNone(self.user.profile.phone)
        self.assertIsNone(self.user.profile.address1)

        # Ledger and wallet still point at the same user pk and keep balances.
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.user_id, old_pk)
        self.assertEqual(self.wallet.balance, D("75.00"))
        self.assertEqual(self.wallet.entries.count(), 1)
        self.assertTrue(has_financial_history(updated))

    def test_admin_single_delete_anonymises_financial_user(self):
        admin_user = make_user("root31", is_staff=True, is_superuser=True)
        self.client.force_login(admin_user)
        url = reverse("admin:auth_user_delete", args=[self.user.pk])
        response = self.client.post(url, {"post": "yes"}, follow=True)
        self.assertEqual(response.status_code, 200)

        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertNotIn("alice", self.user.email)
        self.assertEqual(LedgerEntry.objects.filter(account=self.wallet).count(), 1)

    def test_admin_bulk_delete_anonymises_financial_user_and_deletes_plain_one(self):
        plain = make_user("plain-to-delete")
        plain_pk = plain.pk
        admin_user = make_user("root31b", is_staff=True, is_superuser=True)
        self.client.force_login(admin_user)
        url = reverse("admin:auth_user_changelist")
        response = self.client.post(
            url,
            {
                "action": "delete_selected",
                "_selected_action": [str(self.user.pk), str(plain.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertFalse(User.objects.filter(pk=plain_pk).exists())
        self.assertEqual(self.wallet.entries.count(), 1)


class OrderAndPayrollProtectionTests(TestCase):
    def test_cod_customer_with_orders_is_protected_and_anonymised(self):
        from delivery.tests import make_product
        from orders.models import Order, OrderItem, StoreOrder

        customer = make_user("cod-shopper")
        customer.first_name = "Cash"
        customer.save()
        store = make_store("COD Protect Store")
        product = make_product(store=store)
        order = Order.objects.create(user=customer, total_price=D("120.00"))
        so = StoreOrder.objects.create(
            order=order, store=store, status="Pending", subtotal=D("100.00")
        )
        OrderItem.objects.create(
            store_order=so, product=product, quantity=1, price_at_purchase=D("100.00")
        )
        from merchant_interface.models import Membership

        m = Membership.objects.create(
            user=customer, store=store, role="helper", wage_type="salary", wage=10
        )

        # No wallet account at all, yet orders mean financial history.
        self.assertFalse(Account.objects.filter(user=customer).exists())
        self.assertTrue(has_financial_history(customer))
        with self.assertRaises(ProtectedError):
            customer.delete()

        self.assertFalse(delete_or_anonymize_user(customer))
        customer.refresh_from_db()
        m.refresh_from_db()
        self.assertFalse(customer.is_active)
        self.assertFalse(m.is_active)
        self.assertEqual(customer.first_name, "")
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_order_settlement_and_payroll_run_are_protected_from_cascade(self):
        from orders.models import Order
        from payments.models import OrderSettlement, PayrollRun

        customer = make_user("settlement-customer")
        store = make_store("Settlement Store")
        order = Order.objects.create(user=customer, total_price=D("50.00"))
        OrderSettlement.objects.create(
            order=order,
            gross_sales=D("50.00"),
            platform_fee=D("5.00"),
            shipping_fee=D("5.00"),
        )
        PayrollRun.objects.create(store=store, period="2026-03-01")

        with self.assertRaises(ProtectedError):
            order.delete()
        with self.assertRaises(ProtectedError):
            store.delete()

    def test_delete_or_anonymize_hard_deletes_plain_user(self):
        plain = make_user("delete-me-plain")
        pk = plain.pk
        self.assertTrue(delete_or_anonymize_user(plain))
        self.assertFalse(User.objects.filter(pk=pk).exists())


class SeedResetWithLedgerTests(TestCase):
    def test_seed_reset_preserves_ledger_users_and_reseeds_cleanly(self):
        from io import StringIO
        from unittest.mock import mock_open, patch

        from django.core.management import call_command

        with patch(
            "users.management.commands.seed_demo_data.open",
            mock_open(),
            create=True,
        ):
            call_command(
                "seed_demo_data", "--shoppers", "2", "--couriers", "1", stdout=StringIO()
            )

            from users.management.commands.seed_demo_data import DEMO_EMAIL_DOMAIN

            victim = User.objects.filter(
                email__iendswith=f"@{DEMO_EMAIL_DOMAIN}"
            ).first()
            wallet = services.user_account(victim)
            with transaction.atomic():
                locked = services._lock(wallet)
                services._post(locked, D("33.00"), "salary", "seeded wage")
            victim_pk = victim.pk
            entry_count = LedgerEntry.objects.count()

            call_command(
                "seed_demo_data",
                "--reset",
                "--shoppers",
                "2",
                "--couriers",
                "1",
                stdout=StringIO(),
            )

        # Old user with ledger is anonymised & kept; ledger untouched.
        victim.refresh_from_db()
        self.assertEqual(victim.pk, victim_pk)
        self.assertFalse(victim.is_active)
        self.assertNotIn(DEMO_EMAIL_DOMAIN, victim.email)
        self.assertEqual(LedgerEntry.objects.count(), entry_count)
        self.assertEqual(services.wallet_balance(victim), D("33.00"))
        # New demo users exist and none has the old username/email.
        self.assertTrue(
            User.objects.filter(email__iendswith=f"@{DEMO_EMAIL_DOMAIN}").exists()
        )
