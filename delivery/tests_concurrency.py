"""Issue 29: real concurrency guarantees on PostgreSQL.

CI runs these tests against a PostgreSQL service configured through the
POSTGRES_* environment variables, where ``select_for_update()`` takes row-level
locks. Locally (SQLite falls back when POSTGRES_DB is unset) SQLite ignores row
locks and shares one in-memory database across threads, so the same operations
run back-to-back in separate transactions instead: the logical guarantees are
identical, while the physical lock contention is exercised on PostgreSQL.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connection, connections, transaction
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from delivery import services as delivery_services
from delivery.models import DeliveryClaim, DeliveryMission, Warehouse
from delivery.tests import make_courier, make_product, make_store, make_user
from merchant_interface.models import Membership
from orders.models import Order, OrderItem, StoreOrder
from payments import services as payments_services
from payments.models import LedgerEntry, PayrollRun
from shopper_interface.models import Cart, CartItem

User = get_user_model()
FAST_HASHER = ["django.contrib.auth.hashers.MD5PasswordHasher"]
D = Decimal


def _race(first, second):
    """Run two DB operations concurrently (PostgreSQL) or sequentially (SQLite)."""
    if connection.vendor != "postgresql":
        return first(), second()

    barrier = threading.Barrier(2)

    def worker(action):
        try:
            barrier.wait(timeout=10)
            return "result", action()
        except BaseException as exc:
            return "error", exc
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker, action) for action in (first, second)]
        outcomes = [future.result(timeout=60) for future in futures]
    for kind, value in outcomes:
        if kind == "error":
            raise value
    return tuple(value for _, value in outcomes)


def _fund(account, amount):
    with transaction.atomic():
        locked = payments_services._lock(account)
        payments_services._post(locked, D(amount), "sale", "test funding")


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class LastUnitStockConcurrencyTests(TransactionTestCase):
    """Two checkouts racing for the last unit must not both succeed (bug #2)."""

    def setUp(self):
        self.store = make_store("Last Unit Shop")
        self.product = make_product(self.store, "Last Widget", D("50.00"))
        self.product.current_stock = 1
        self.product.save()

        self.shoppers = [make_user(f"racer-{i}") for i in range(2)]
        self.clients = []
        for shopper in self.shoppers:
            cart, _ = Cart.objects.get_or_create(user=shopper)
            CartItem.objects.create(cart=cart, product=self.product, quantity=1)
            client = Client()
            client.force_login(shopper)
            self.clients.append(client)

        self.payload = {
            "shipping_address": "1 Nile St, Cairo",
            "customer_phone": "01012345678",
            "payment_type": "cash",
        }

    def test_only_one_checkout_gets_the_last_unit(self):
        url = reverse("place_order")
        responses = _race(
            lambda: self.clients[0].post(url, self.payload),
            lambda: self.clients[1].post(url, self.payload),
        )

        self.assertEqual(Order.objects.filter(user__in=self.shoppers).count(), 1)
        self.assertEqual(OrderItem.objects.filter(product=self.product).count(), 1)
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 0)

        winner = [r for r in responses if any(
            "order placed successfully" in str(m).lower()
            for m in get_messages(r.wsgi_request)
        )]
        loser = [r for r in responses if r not in winner]
        self.assertEqual(len(winner), 1)
        self.assertEqual(len(loser), 1)
        self.assertTrue(any(
            "stock" in str(m).lower() for m in get_messages(loser[0].wsgi_request)
        ))


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class DoubleClaimConcurrencyTests(TransactionTestCase):
    """Two couriers racing to claim one mission: exactly one claim exists."""

    def setUp(self):
        Warehouse.objects.create(
            name="Main Warehouse",
            address="Industrial Zone, Cairo, Egypt",
            phone="0100000000",
            is_default=True,
        )
        self.store = make_store("Claim Shop")
        self.product = make_product(self.store, "Parcel", D("50.00"))
        self.shopper = make_user("claim-shopper")
        self.couriers = [make_courier(f"claim-courier-{i}") for i in range(2)]

        order = Order.objects.create(
            user=self.shopper,
            shipping_address="12 Nile St, Cairo",
            payment_type="cash",
            status="Pending",
        )
        store_order = StoreOrder.objects.create(
            order=order, store=self.store, status="Processing", subtotal=D("50.00")
        )
        OrderItem.objects.create(
            store_order=store_order,
            product=self.product,
            quantity=1,
            price_at_purchase=D("50.00"),
        )
        # Shipped fires the signal that dispatches the pickup mission.
        store_order.status = "Shipped"
        store_order.save()
        self.mission = DeliveryMission.objects.get(store_order=store_order, kind="pickup")
        self.store_order = store_order

    def test_only_one_courier_claims_the_mission(self):
        outcomes = _race(
            lambda: delivery_services.claim_mission(
                mission_id=self.mission.pk, user=self.couriers[0]
            ),
            lambda: delivery_services.claim_mission(
                mission_id=self.mission.pk, user=self.couriers[1]
            ),
        )

        claims = list(DeliveryClaim.objects.filter(mission=self.mission))
        self.assertEqual(len(claims), 1)
        self.assertEqual(sum(claim is not None for claim, _ in outcomes), 1)
        self.assertEqual(sum(error is not None for _, error in outcomes), 1)
        self.assertIn("claimed", next(error for _, error in outcomes if error).lower())
        self.store_order.refresh_from_db()
        self.assertEqual(self.store_order.delivery_person_id, claims[0].courier_id)


@override_settings(PASSWORD_HASHERS=FAST_HASHER)
class DoublePayoutConcurrencyTests(TransactionTestCase):
    """Concurrent payouts must pay once, never twice (bug #4 / issue 29)."""

    def setUp(self):
        self.store = make_store("Payout Shop")
        self.owner = make_user("payout-owner")
        self.courier = make_courier("payout-courier")

    def _mission_claim(self):
        Warehouse.objects.create(
            name="Main Warehouse",
            address="Industrial Zone, Cairo, Egypt",
            phone="0100000000",
            is_default=True,
        )
        product = make_product(self.store, "Parcel", D("50.00"))
        shopper = make_user("payout-shopper")
        order = Order.objects.create(
            user=shopper,
            shipping_address="12 Nile St, Cairo",
            payment_type="cash",
            status="Pending",
        )
        store_order = StoreOrder.objects.create(
            order=order, store=self.store, status="Processing", subtotal=D("50.00")
        )
        OrderItem.objects.create(
            store_order=store_order,
            product=product,
            quantity=1,
            price_at_purchase=D("50.00"),
        )
        store_order.status = "Shipped"
        store_order.save()
        mission = DeliveryMission.objects.get(store_order=store_order, kind="pickup")
        claim, error = delivery_services.claim_mission(
            mission_id=mission.pk, user=self.courier
        )
        self.assertIsNone(error)
        claim.fee_earned = D("20.00")
        claim.save(update_fields=["fee_earned"])
        return claim

    def test_courier_is_paid_once_for_one_claim(self):
        claim = self._mission_claim()
        payments_services.platform_account()
        payments_services.user_account(self.courier)

        results = _race(
            lambda: payments_services.pay_courier(claim),
            lambda: payments_services.pay_courier(claim),
        )

        self.assertEqual(sum(entry is not None for entry in results), 1)
        wallet = payments_services.user_account(self.courier)
        ref = f"delivery_claim:{claim.pk}"
        self.assertEqual(
            LedgerEntry.objects.filter(account=wallet, ref=ref).count(), 1
        )
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, D("20.00"))
        platform = payments_services.platform_account()
        platform.refresh_from_db()
        self.assertEqual(platform.balance, D("-20.00"))

    def test_monthly_payroll_pays_a_store_month_once(self):
        treasury = payments_services.store_account(self.store)
        _fund(treasury, "200.00")
        Membership.objects.create(
            user=self.owner,
            store=self.store,
            role="owner",
            wage_type="percentage",
            wage=D("100.00"),
            join_date=date(2026, 1, 1),
        )
        period = date(2026, 4, 1)

        runs = _race(
            lambda: payments_services.run_payroll(self.store, period),
            lambda: payments_services.run_payroll(self.store, period),
        )

        self.assertEqual(sum(run is not None for run in runs), 1)
        self.assertEqual(PayrollRun.objects.filter(store=self.store, period=period).count(), 1)
        wallet = payments_services.user_account(self.owner)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, D("200.00"))
        treasury.refresh_from_db()
        self.assertEqual(treasury.balance, D("0.00"))
