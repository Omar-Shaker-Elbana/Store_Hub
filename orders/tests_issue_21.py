"""Issue 21: delivery-fee refund rule and wallet usable at checkout."""

from decimal import Decimal as D

from django.urls import reverse

from delivery import services as delivery_services
from delivery.tests import DeliveryTestCase, make_product, make_store
from payments import services as payments
from payments.models import LedgerEntry
from payments.rates import DELIVERY_FEE
from shopper_interface.models import Cart, CartItem

from returns import services as returns_services
from returns.tests import ReturnsTestCase

from . import services as orders_services
from .models import Order
from .services import cancel_store_order_restock


def credit_wallet(user, amount):
    wallet = payments._lock(payments.user_account(user))
    payments._post(wallet, amount, "return_refund", "test credit")


class DeliveryFeeRefundRuleTests(ReturnsTestCase):
    def _delivered_order(self, qty=2, price=D("50.00")):
        order, store_order, item = self.delivered(qty=qty, price=price)
        order.delivery_fee = DELIVERY_FEE
        order.total_price = store_order.subtotal + DELIVERY_FEE
        order.save(update_fields=["delivery_fee", "total_price"])
        order.refresh_from_db()
        return order, store_order, item

    def _return_to_store(self, item, qty, reason_code="wrong_item"):
        ret, error = returns_services.file_return(
            order_item_id=item.pk,
            user=self.shopper,
            quantity=qty,
            reason="Not right",
            reason_code=reason_code,
        )
        self.assertIsNone(error)
        self.carry_to_store(ret)
        claim = self.claim_inspection(ret)
        _, error = returns_services.finish_inspection(
            claim_id=claim.pk, user=claim.claimant, accepted=True, note="Checked"
        )
        self.assertIsNone(error)
        ret.refresh_from_db()
        return ret

    def test_written_rule_is_exposed(self):
        self.assertIn("seller was at fault", orders_services.DELIVERY_FEE_REFUND_RULE.lower())

    def test_all_units_returned_for_seller_fault_refunds_delivery_fee(self):
        order, _, item = self._delivered_order(qty=2)
        ret = self._return_to_store(item, 2)
        self.assertTrue(ret.seller_at_fault)
        order.refresh_from_db()
        self.assertEqual(order.delivery_fee_refunded, DELIVERY_FEE)
        # 2 x $50 item refund + $30 delivery fee refund.
        self.assertEqual(payments.wallet_balance(self.shopper), D("130.00"))
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.shopper,
                kind="delivery_fee_refund",
                ref=f"delivery_fee_refund:{order.pk}",
            ).exists()
        )

    def test_partial_return_does_not_refund_fee_until_every_unit_is_back(self):
        order, _, item = self._delivered_order(qty=2)
        self._return_to_store(item, 1)
        order.refresh_from_db()
        self.assertEqual(order.delivery_fee_refunded, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("50.00"))

        self._return_to_store(item, 1)
        order.refresh_from_db()
        self.assertEqual(order.delivery_fee_refunded, DELIVERY_FEE)
        self.assertEqual(payments.wallet_balance(self.shopper), D("130.00"))

    def test_changed_mind_full_return_does_not_refund_fee(self):
        order, _, item = self._delivered_order(qty=2)
        self._return_to_store(item, 2, reason_code="changed_mind")
        order.refresh_from_db()
        self.assertEqual(order.delivery_fee_refunded, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("100.00"))


class CheckoutWalletTests(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        self.store = make_store("Wallet Shop")
        self.product = make_product(self.store, "Widget", D("50.00"))
        self.product.current_stock = 10
        self.product.save()
        self.cart = Cart.objects.get(user=self.shopper)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=2)
        self.client.force_login(self.shopper)

    def _order_payload(self, **extra):
        data = {
            "shipping_address": "12 Nile St, Cairo",
            "customer_phone": "01012345678",
            "payment_type": "cash",
        }
        data.update(extra)
        return data

    def test_checkout_page_shows_wallet_and_fee_refund_rules(self):
        credit_wallet(self.shopper, D("40.00"))
        response = self.client.get(reverse("checkout"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, orders_services.DELIVERY_FEE_REFUND_RULE)
        self.assertContains(response, orders_services.WALLET_CHECKOUT_RULE)
        self.assertContains(response, "$40.00")
        self.assertContains(response, "name=\"use_wallet\"")

    def test_wallet_applied_at_checkout_and_cash_only_for_remainder(self):
        credit_wallet(self.shopper, D("50.00"))
        response = self.client.post(
            reverse("place_order"), self._order_payload(use_wallet="on")
        )
        self.assertRedirects(
            response, reverse("shopper_interface:cart"), fetch_redirect_response=False
        )
        order = Order.objects.get(user=self.shopper)
        self.assertEqual(order.wallet_applied, D("50.00"))
        self.assertEqual(order.total_price, D("130.00"))
        self.assertEqual(order.delivery_fee, DELIVERY_FEE)
        self.assertEqual(payments.wallet_balance(self.shopper), D("0.00"))
        self.assertEqual(
            delivery_services._cod_total(order, list(order.store_orders.all())),
            D("80.00"),
        )

    def test_checkout_without_wallet_option_leaves_balance_intact(self):
        credit_wallet(self.shopper, D("50.00"))
        self.client.post(reverse("place_order"), self._order_payload())
        order = Order.objects.get(user=self.shopper)
        self.assertEqual(order.wallet_applied, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("50.00"))
        self.assertEqual(
            delivery_services._cod_total(order, list(order.store_orders.all())),
            D("130.00"),
        )

    def test_wallet_can_cover_whole_order_so_no_cash_is_collected(self):
        credit_wallet(self.shopper, D("200.00"))
        self.client.post(reverse("place_order"), self._order_payload(use_wallet="on"))
        order = Order.objects.get(user=self.shopper)
        self.assertEqual(order.wallet_applied, D("130.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("70.00"))
        self.assertEqual(
            delivery_services._cod_total(order, list(order.store_orders.all())),
            D("0.00"),
        )
        # Applying the same order twice must never debit twice.
        self.assertEqual(payments.apply_wallet_to_order(self.shopper, order), D("130.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("70.00"))

    def test_full_cancellation_returns_wallet_payment(self):
        credit_wallet(self.shopper, D("50.00"))
        self.client.post(reverse("place_order"), self._order_payload(use_wallet="on"))
        order = Order.objects.get(user=self.shopper)
        so = order.store_orders.get()
        so.status = "Cancelled"
        so.save()
        cancel_store_order_restock(so)
        order.refresh_from_db()
        self.assertEqual(order.wallet_applied, D("0.00"))
        self.assertEqual(order.delivery_fee, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("50.00"))
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.shopper,
                kind="checkout_wallet_refund",
                ref=f"checkout_wallet_refund:{order.pk}",
            ).exists()
        )


class PartialCancelWalletTests(DeliveryTestCase):
    """Cancelling some of an order's store slices must return the wallet value
    that covered the cancelled items, while keeping the flat delivery fee."""

    def _build_order(self, credit, *, use_wallet=True):
        from .models import OrderItem, StoreOrder

        store_a = make_store("Store A")
        store_b = make_store("Store B")
        product_a = make_product(store_a, "Item A", D("40.00"))
        product_b = make_product(store_b, "Item B", D("30.00"))
        order = Order.objects.create(
            user=self.shopper,
            shipping_address="12 Nile St, Cairo",
            payment_type="cash",
            total_price=D("100.00"),
            delivery_fee=D("30.00"),
        )
        so_a = StoreOrder.objects.create(
            order=order, store=store_a, subtotal=D("40.00")
        )
        so_b = StoreOrder.objects.create(
            order=order, store=store_b, subtotal=D("30.00")
        )
        OrderItem.objects.create(
            store_order=so_a,
            product=product_a,
            quantity=1,
            price_at_purchase=D("40.00"),
        )
        OrderItem.objects.create(
            store_order=so_b,
            product=product_b,
            quantity=1,
            price_at_purchase=D("30.00"),
        )
        credit_wallet(self.shopper, credit)
        if use_wallet:
            applied = payments.apply_wallet_to_order(self.shopper, order)
            self.assertEqual(applied, min(credit, D("100.00")))
        order.refresh_from_db()
        return order, so_a, so_b

    def _cancel(self, store_order):
        store_order.status = "Cancelled"
        store_order.save(update_fields=["status"])
        cancel_store_order_restock(store_order)

    def test_partial_cancel_refunds_excess_wallet_payment(self):
        order, so_a, so_b = self._build_order(D("100.00"))
        self.assertEqual(order.wallet_applied, D("100.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("0.00"))

        self._cancel(so_a)
        order.refresh_from_db()
        # 30 goods + 30 flat delivery fee remain; 40 of wallet payment returns.
        self.assertEqual(order.total_price, D("60.00"))
        self.assertEqual(order.delivery_fee, D("30.00"))
        self.assertEqual(order.wallet_applied, D("60.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("40.00"))
        self.assertEqual(
            delivery_services._cod_total(
                order, list(order.store_orders.exclude(status="Cancelled"))
            ),
            D("0.00"),
        )
        partial_ref = f"checkout_wallet_refund_partial:{order.pk}:100.00"
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.shopper,
                kind="checkout_wallet_refund",
                ref=partial_ref,
                amount=D("40.00"),
            ).exists()
        )
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__kind="platform",
                kind="checkout_wallet_refund",
                ref=partial_ref,
                amount=D("-40.00"),
            ).exists()
        )

        # Re-running the recalculation / cap must not refund twice.
        orders_services.recalculate_order_totals(order)
        payments.cap_wallet_applied_to_order_total(order)
        order.refresh_from_db()
        self.assertEqual(order.wallet_applied, D("60.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("40.00"))

        # Cancelling the rest returns the remaining wallet value as well.
        self._cancel(so_b)
        order.refresh_from_db()
        self.assertEqual(order.total_price, D("0.00"))
        self.assertEqual(order.delivery_fee, D("0.00"))
        self.assertEqual(order.wallet_applied, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("100.00"))
        self.assertTrue(
            LedgerEntry.objects.filter(
                account__user=self.shopper,
                kind="checkout_wallet_refund",
                ref=f"checkout_wallet_refund:{order.pk}",
                amount=D("60.00"),
            ).exists()
        )

    def test_partial_cancel_keeps_wallet_when_it_does_not_exceed_remaining_total(self):
        order, so_a, so_b = self._build_order(D("20.00"))
        self.assertEqual(order.wallet_applied, D("20.00"))
        self.assertEqual(
            delivery_services._cod_total(order, list(order.store_orders.all())),
            D("80.00"),
        )

        self._cancel(so_a)
        order.refresh_from_db()
        self.assertEqual(order.total_price, D("60.00"))
        self.assertEqual(order.wallet_applied, D("20.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("0.00"))
        self.assertEqual(
            delivery_services._cod_total(
                order, list(order.store_orders.exclude(status="Cancelled"))
            ),
            D("40.00"),
        )
        self.assertFalse(
            LedgerEntry.objects.filter(
                kind="checkout_wallet_refund",
                ref__startswith="checkout_wallet_refund_partial:",
            ).exists()
        )

        self._cancel(so_b)
        order.refresh_from_db()
        self.assertEqual(order.wallet_applied, D("0.00"))
        self.assertEqual(payments.wallet_balance(self.shopper), D("20.00"))
