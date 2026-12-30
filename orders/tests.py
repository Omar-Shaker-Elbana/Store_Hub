"""Tests for merchant order management and the shared cancellation/restock flow."""

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import IntegrityError, transaction
from django.urls import reverse

from delivery.models import DeliveryMission, StorePickupLocation
from delivery.tests import DeliveryTestCase, make_product, make_store, make_user
from merchant_interface.models import Membership
from notifications.models import Notification
from payments.rates import DELIVERY_FEE
from shopper_interface.models import Cart, CartItem
from warehouse.models import WarehouseTask

from .models import Order, OrderItem, StoreOrder
from .services import DELIVERY_FEE_RULE

User = get_user_model()


def make_member(user, store, role):
    return Membership.objects.create(
        user=user,
        store=store,
        role=role,
        wage_type="percentage" if role == "owner" else "salary",
        wage=Decimal("100.00") if role == "owner" else Decimal("3000.00"),
    )


class ManageStoreOrdersTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.owner = make_user("store_owner")
        self.manager = make_user("store_manager")
        self.helper = make_user("store_helper")
        self.outsider = make_user("outsider")
        self.store = make_store("Corner Shop")
        StorePickupLocation.objects.update_or_create(
            store=self.store,
            defaults={"address": "1 Market St, Cairo", "phone": "+201001234567"},
        )
        make_member(self.owner, self.store, "owner")
        make_member(self.manager, self.store, "manager")
        make_member(self.helper, self.store, "helper")
        self.product = make_product(self.store, "Widget", Decimal("50.00"))
        self.product.current_stock = 5
        self.product.sold = 3
        self.product.save()

        self.order = Order.objects.create(
            user=self.shopper,
            shipping_address="12 Nile St, Cairo",
            payment_type="cash",
            total_price=Decimal("130.00"),
            delivery_fee=DELIVERY_FEE,
        )
        self.store_order = StoreOrder.objects.create(
            order=self.order,
            store=self.store,
            status="Pending",
            subtotal=Decimal("100.00"),
        )
        OrderItem.objects.create(
            store_order=self.store_order,
            product=self.product,
            quantity=2,
            price_at_purchase=Decimal("50.00"),
        )

    def test_page_reachable_by_store_members_and_shows_fee_rule(self):
        url = reverse("manage_store_orders", args=[self.store.id])
        for user in (self.owner, self.manager, self.helper):
            self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "merchant_interface/manage_store_orders.html")
            self.assertContains(response, self.order.shipping_address[:0] + "Order #")
            self.assertContains(response, DELIVERY_FEE_RULE)
            self.assertEqual(response.context["can_manage"], user != self.helper)

    def test_outsider_cannot_view(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            reverse("manage_store_orders", args=[self.store.id]), follow=True
        )
        self.assertRedirects(response, reverse("create_store"))
        self.assertTrue(any("permission" in str(m) for m in get_messages(response.wsgi_request)))

    def test_helper_is_read_only(self):
        self.client.force_login(self.helper)
        response = self.client.post(
            reverse("manage_store_orders", args=[self.store.id]),
            {"store_order_id": self.store_order.id, "status": "Cancelled"},
        )
        self.assertRedirects(
            response, reverse("manage_store_orders", args=[self.store.id])
        )
        self.store_order.refresh_from_db()
        self.assertEqual(self.store_order.status, "Pending")
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 5)
        self.assertEqual(self.product.sold, 3)

    def test_cancel_restores_stock_once_notifies_shopper_and_clears_total_and_fee(self):
        self.client.force_login(self.owner)
        url = reverse("manage_store_orders", args=[self.store.id])
        response = self.client.post(
            url, {"store_order_id": self.store_order.id, "status": "Cancelled"}
        )
        self.assertRedirects(response, url)

        self.store_order.refresh_from_db()
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.store_order.status, "Cancelled")
        self.assertTrue(self.store_order.stock_restored)
        self.assertEqual(self.product.current_stock, 7)
        self.assertEqual(self.product.sold, 1)
        # Whole order cancelled: no delivery, so fee and total both become zero.
        self.assertEqual(self.order.delivery_fee, Decimal("0.00"))
        self.assertEqual(self.order.total_price, Decimal("0.00"))
        self.assertEqual(self.order.status, "Cancelled")

        notices = list(Notification.objects.filter(recipient=self.shopper))
        self.assertEqual(len(notices), 1)
        self.assertIn("cancelled", notices[0].message.lower())
        self.assertEqual(notices[0].sender, self.owner)
        self.assertIn("delivery fee", notices[0].message.lower())

        # Saving again (or calling the shared routine again) never restocks twice.
        self.store_order.save()
        from . import services

        self.assertFalse(
            services.cancel_store_order_restock(self.store_order)
        )
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 7)
        self.assertEqual(self.product.sold, 1)
        self.assertEqual(Notification.objects.filter(recipient=self.shopper).count(), 1)

    def test_cancel_closes_open_pickup_mission(self):
        pickup = self.ship(self.store_order)
        self.assertIsNone(pickup.claims.first())

        # Cancelling a shipped slice from admin/direct save closes its mission.
        self.store_order.status = "Cancelled"
        self.store_order.save()
        pickup.refresh_from_db()
        self.assertEqual(pickup.status, "cancelled")
        self.order.refresh_from_db()
        self.assertEqual(self.order.total_price, Decimal("0.00"))
        self.assertEqual(self.order.delivery_fee, Decimal("0.00"))

    def test_cancel_updates_packing_task(self):
        # Two stores whose goods have reached the warehouse; a packing task
        # exists before so2 is cancelled via admin.
        from delivery import services as delivery_services

        order = self.order
        so1 = self.add_store_order(order, store=make_store("Other Shop"))
        self.deliver_pickup(self.store_order)
        self.deliver_pickup(so1)
        delivery_services.advance_order_if_ready(order)
        wh_task = WarehouseTask.objects.exclude(status="cancelled").get(order=order)

        self.store_order.status = "Cancelled"
        self.store_order.save()

        wh_task.refresh_from_db()
        self.assertEqual(
            [row["store"] for row in wh_task.items_snapshot], [so1.store.name]
        )
        order.refresh_from_db()
        self.assertEqual(order.total_price, Decimal("100.00") + DELIVERY_FEE)
        self.assertEqual(order.delivery_fee, DELIVERY_FEE)

    def test_partial_cancel_updates_dropoff_cod_and_keeps_delivery_fee(self):
        from delivery import services as delivery_services

        order, [so1, so2] = self.order_with_stores(2)
        order.total_price = Decimal("230.00")
        order.delivery_fee = DELIVERY_FEE
        order.save()
        for so in (so1, so2):
            self.deliver_pickup(so)
        delivery_services.advance_order_if_ready(order)
        self.pack(order)
        dropoff = DeliveryMission.objects.get(order=order, kind="dropoff")
        self.assertEqual(dropoff.cod_amount, Decimal("200.00") + DELIVERY_FEE)

        so2.status = "Cancelled"
        so2.save()  # admin / direct status change shares the same restock path

        order.refresh_from_db()
        dropoff.refresh_from_db()
        self.assertEqual(order.delivery_fee, DELIVERY_FEE)
        self.assertEqual(order.total_price, Decimal("100.00") + DELIVERY_FEE)
        self.assertEqual(dropoff.cod_amount, Decimal("100.00") + DELIVERY_FEE)
        self.assertEqual(
            [row["store"] for row in dropoff.items_snapshot], [so1.store.name]
        )
        product2 = so2.items.get().product
        product2.refresh_from_db()
        self.assertEqual(product2.current_stock, 2)
        self.assertEqual(product2.sold, 0)

    def test_admin_cancel_restores_stock_and_updates_total(self):
        admin_user = User.objects.create_superuser(
            username="admin", email="admin@example.com", password="testpass123"
        )
        self.client.force_login(admin_user)
        url = reverse("admin:orders_storeorder_change", args=[self.store_order.id])
        response = self.client.post(
            url,
            {
                "order": self.order.id,
                "store": self.store.id,
                "status": "Cancelled",
                "subtotal": "100.00",
                "commission_rate": "0.1000",
                "items-TOTAL_FORMS": "0",
                "items-INITIAL_FORMS": "0",
                "items-MIN_NUM_FORMS": "0",
                "items-MAX_NUM_FORMS": "1000",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.store_order.refresh_from_db()
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(self.store_order.status, "Cancelled")
        self.assertTrue(self.store_order.stock_restored)
        self.assertEqual(self.product.current_stock, 7)
        self.assertEqual(self.product.sold, 1)
        self.assertEqual(self.order.total_price, Decimal("0.00"))
        self.assertEqual(self.order.delivery_fee, Decimal("0.00"))
        self.assertEqual(Notification.objects.filter(recipient=self.shopper).count(), 1)

    def test_shipping_without_pickup_address_warns_and_dispatches_nothing(self):
        StorePickupLocation.objects.filter(store=self.store).delete()
        self.client.force_login(self.owner)
        url = reverse("manage_store_orders", args=[self.store.id])
        self.client.post(
            url, {"store_order_id": self.store_order.id, "status": "Processing"}
        )
        response = self.client.post(
            url, {"store_order_id": self.store_order.id, "status": "Shipped"},
            follow=True,
        )
        self.assertContains(response, "no pickup address is on file")
        self.assertEqual(
            DeliveryMission.objects.filter(store_order=self.store_order).count(), 0
        )
        owner_notes = [
            n.message
            for n in Notification.objects.filter(recipient=self.owner)
            if "pickup address" in n.message.lower()
        ]
        self.assertEqual(len(owner_notes), 1)


# ---------------------------------------------------------------------------
# Issue 11: zero-unit / empty orders must never enter fulfillment
# ---------------------------------------------------------------------------


class PlaceOrderQuantityTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.store = make_store("Quantity Shop")
        self.product = make_product(self.store, "Widget", Decimal("50.00"))
        self.product.current_stock = 5
        self.product.save()
        self.cart = Cart.objects.get(user=self.shopper)
        self.url = reverse("place_order")
        self.client.force_login(self.shopper)

    def _cart_item(self, quantity=1, product=None):
        return CartItem.objects.create(
            cart=self.cart, product=product or self.product, quantity=quantity
        )

    def test_empty_cart_is_rejected(self):
        response = self.client.post(
            self.url, {"shipping_address": "1 Nile St, Cairo", "payment_type": "cash"}
        )
        self.assertRedirects(response, reverse("shopper_interface:cart"), fetch_redirect_response=False)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(StoreOrder.objects.exists())

    def test_quantity_below_one_in_cart_is_rejected(self):
        self._cart_item(quantity=1)
        # Simulate a stale/invalid line reaching checkout; it must be rejected.
        bad_line = CartItem(cart=self.cart, product=self.product, quantity=0)
        with patch("orders.views.CartItem.objects") as mock_manager:
            mock_manager.select_related.return_value.filter.return_value = [bad_line]
            response = self.client.post(
                self.url, {
                    "shipping_address": "1 Nile St, Cairo",
                    "customer_phone": "01012345678",
                    "payment_type": "cash",
                }
            )
        self.assertRedirects(response, reverse("shopper_interface:cart"), fetch_redirect_response=False)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(StoreOrder.objects.exists())
        self.assertEqual(self.product.current_stock, 5)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("invalid quantity" in m.lower() for m in messages))

    def test_out_of_stock_line_is_rejected_at_checkout(self):
        self._cart_item(quantity=1)
        Product = type(self.product)
        Product.objects.filter(pk=self.product.pk).update(current_stock=0)
        response = self.client.post(
            self.url,
            {
                "shipping_address": "1 Nile St, Cairo",
                "customer_phone": "01012345678",
                "payment_type": "cash",
            },
        )
        self.assertRedirects(response, reverse("shopper_interface:cart"), fetch_redirect_response=False)
        self.assertFalse(Order.objects.exists())
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("out of stock" in m.lower() for m in messages))

    def test_order_item_rejects_zero_quantity_and_db_constraint_forbids_it(self):
        order = Order.objects.create(
            user=self.shopper,
            shipping_address="1 Nile St, Cairo",
            payment_type="cash",
            total_price=Decimal("0.00"),
            delivery_fee=Decimal("0.00"),
        )
        store_order = StoreOrder.objects.create(order=order, store=self.store)
        with self.assertRaises(ValueError):
            OrderItem.objects.create(
                store_order=store_order,
                product=self.product,
                quantity=0,
                price_at_purchase=Decimal("50.00"),
            )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                OrderItem.objects.bulk_create([
                    OrderItem(
                        store_order=store_order,
                        product=self.product,
                        quantity=0,
                        price_at_purchase=Decimal("50.00"),
                    )
                ])
