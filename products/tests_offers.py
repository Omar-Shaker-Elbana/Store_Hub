"""Tests for 100% offers (issue 10): a zero discounted price must be charged,
not treated as missing."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from merchant_interface.models import Niche, Store
from orders.models import Order, OrderItem, StoreOrder
from shopper_interface.models import Cart, CartItem

from .forms import ProductForm
from .models import Category, Product

User = get_user_model()


class HundredPercentOfferTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="shopper@example.com",
            email="shopper@example.com",
            password="StrongPass123",
        )
        self.niche = Niche.objects.create(name="Freebies")
        self.store = Store.objects.create(name="Free Shop", niche=self.niche)
        self.category = Category.objects.create(name="Samples")
        self.product = Product.objects.create(
            name="Free Sample",
            category=self.category,
            store=self.store,
            selling_price=Decimal("50.00"),
            offer=Decimal("100.00"),
            current_stock=5,
        )
        self.cart = Cart.objects.get(user=self.user)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)
        self.client.force_login(self.user)

    def test_discounted_price_and_effective_price_are_zero(self):
        self.assertEqual(self.product.discounted_price, Decimal("0.00"))
        self.assertEqual(self.product.effective_price, Decimal("0.00"))

    def test_effective_price_falls_back_only_when_none(self):
        self.product.selling_price = None
        self.assertEqual(self.product.effective_price, None)
        self.product.selling_price = Decimal("50.00")
        self.product.offer = None
        self.assertEqual(self.product.effective_price, Decimal("50.00"))

    def test_cart_page_and_ajax_use_zero(self):
        response = self.client.get(reverse("shopper_interface:cart"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-price="0.00"')
        self.cart.refresh_from_db()
        self.assertEqual(self.cart.total_price, Decimal("0.00"))

        item = CartItem.objects.get(cart=self.cart, product=self.product)
        response = self.client.post(
            reverse("shopper_interface:update_cart_item", args=[item.id]),
            {"quantity": 3},
        )
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["line_subtotal"], 0.0)
        self.assertEqual(data["cart_subtotal"], 0.0)

    def test_checkout_and_placed_order_charge_zero(self):
        response = self.client.get(reverse("checkout"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["subtotal"], Decimal("0.00"))
        self.assertContains(response, "$0.00")

        response = self.client.post(
            reverse("place_order"),
            {
                "shipping_address": "1 Nile St, Cairo",
                "customer_phone": "01012345678",
                "payment_type": "cash",
            },
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(user=self.user)
        self.assertEqual(order.total_price, Decimal("0.00"))
        item = OrderItem.objects.get(product=self.product)
        self.assertEqual(item.price_at_purchase, Decimal("0.00"))
        store_order = StoreOrder.objects.get(order=order)
        self.assertEqual(store_order.subtotal, Decimal("0.00"))
        self.product.refresh_from_db()
        self.assertEqual(self.product.current_stock, 3)
        self.assertEqual(self.product.sold, 2)

    @override_settings(ALLOW_100_PERCENT_OFFER=False)
    def test_form_caps_offer_below_100_when_free_items_disabled(self):
        form = ProductForm(
            data={
                "name": "Free Sample",
                "category": self.category.id,
                "selling_price": "50.00",
                "offer": "100",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("offer", form.errors)
        self.assertIn("below 100%", str(form.errors["offer"]))

        form = ProductForm(
            data={
                "name": "Almost Free Sample",
                "category": self.category.id,
                "selling_price": "50.00",
                "offer": "99.99",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
