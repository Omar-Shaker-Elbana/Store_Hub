"""Issues 25 and 26: selling_price is required and positive; discounted unit
prices are rounded once to cents and reused everywhere."""

from decimal import Decimal as D
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from delivery import services as delivery_services
from delivery.tests import DeliveryTestCase, make_product, make_store
from merchant_interface.models import Niche, Store
from orders.models import Order, OrderItem
from payments.rates import DELIVERY_FEE
from shopper_interface.models import Cart, CartItem

from . import forms
from .models import Category, Product


class Issue25RequiredPriceTests(TestCase):
    def setUp(self):
        self.niche = Niche.objects.create(name="Pricing")
        self.store = Store.objects.create(name="Price Store", niche=self.niche)
        self.category = Category.objects.create(name="Price Category")
        self.valid = {
            "name": "Priced Item",
            "category": self.category.pk,
            "selling_price": "10.00",
        }

    def test_selling_price_is_required_in_product_form(self):
        data = dict(self.valid)
        del data["selling_price"]
        form = forms.ProductForm(data=data)
        self.assertFalse(form.is_valid())
        self.assertIn("selling_price", form.errors)

    def test_zero_or_negative_selling_price_is_rejected_in_form(self):
        for bad in ("0", "0.00", "-1.00"):
            form = forms.ProductForm(data={**self.valid, "selling_price": bad})
            self.assertFalse(form.is_valid(), bad)
            self.assertIn("greater than zero", str(form.errors["selling_price"]))

    def test_model_full_clean_rejects_missing_or_nonpositive_price(self):
        product = Product(
            name="No price", category=self.category, store=self.store,
            selling_price=D("0.00"),
        )
        with self.assertRaises(ValidationError):
            product.full_clean()

    def test_database_constraint_rejects_nonpositive_price(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Product.objects.create(
                    name="Zero price", category=self.category, store=self.store,
                    selling_price=D("0.00"),
                )

    def test_data_migration_hides_and_repairs_blank_legacy_rows(self):
        from importlib import import_module

        migration = import_module("products.migrations.0009_fix_blank_product_prices")
        with mock.patch("django.apps.apps") as apps:
            migration.fix_blank_prices(apps, None)
        # Verify the migration both hides and repairs legacy blank-priced rows.
        model = apps.get_model.return_value
        model.objects.filter.assert_called_once()
        model.objects.filter.return_value.update.assert_called_once_with(
            selling_price=D("0.01"), is_active=False
        )


class Issue26CentRoundingTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.store = make_store("Rounding Shop")
        self.product = make_product(self.store, "Discounted Widget", D("9.99"))
        self.product.offer = D("15.00")
        self.product.current_stock = 20
        self.product.save()
        self.cart = Cart.objects.get(user=self.shopper)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=10)
        self.client.force_login(self.shopper)

    def test_unit_price_is_rounded_once_to_cents(self):
        # 9.99 * 0.85 = 8.4915 -> 8.49 (not 8.4915 summed ten times = 84.915)
        self.assertEqual(self.product.discounted_price, D("8.49"))
        self.assertEqual(self.product.effective_price, D("8.49"))

    def test_cart_checkout_order_and_courier_cash_all_match(self):
        response = self.client.get(reverse("shopper_interface:cart"))
        self.assertEqual(response.status_code, 200)
        self.cart.refresh_from_db()
        self.assertEqual(self.cart.total_price, D("84.90"))

        response = self.client.get(reverse("checkout"))
        self.assertEqual(response.context["subtotal"], D("84.90"))
        self.assertEqual(response.context["total"], D("84.90") + DELIVERY_FEE)

        response = self.client.post(
            reverse("place_order"),
            {
                "shipping_address": "1 Nile St, Cairo",
                "customer_phone": "01012345678",
                "payment_type": "cash",
            },
        )
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(user=self.shopper)
        store_order = order.store_orders.get()
        item = OrderItem.objects.get()
        self.assertEqual(item.price_at_purchase, D("8.49"))
        self.assertEqual(store_order.subtotal, D("84.90"))
        self.assertEqual(order.total_price, D("84.90") + DELIVERY_FEE)
        self.assertEqual(order.delivery_fee, DELIVERY_FEE)
        self.assertEqual(
            delivery_services._cod_total(order, [store_order]),
            D("84.90") + DELIVERY_FEE,
        )

    def test_ajax_cart_line_and_subtotal_use_the_rounded_unit_price(self):
        item = CartItem.objects.get(cart=self.cart, product=self.product)
        response = self.client.post(
            reverse("shopper_interface:update_cart_item", args=[item.pk]),
            {"quantity": 10},
        )
        data = response.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["line_subtotal"], 84.90)
        self.assertEqual(data["cart_subtotal"], 84.90)
