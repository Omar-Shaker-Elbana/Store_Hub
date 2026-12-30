"""Shared order-total and cancellation/restock logic.

Used by the merchant order-management view and by the StoreOrder post_save
signal, so cancelling from the website or from Django admin goes through the
same restock, notification and delivery-task update path.
"""

from collections import defaultdict
from decimal import Decimal

from django.db import transaction

from notifications.models import Notification
from payments.rates import delivery_fee

from .models import Order, StoreOrder

ZERO = Decimal("0.00")

# Stated delivery-fee rule for partial cancellations:
# The delivery fee is a flat per-order price agreed at checkout (waived above
# the free-delivery minimum). Cancelling one store's part of an order does NOT
# change that fee — the shopper still gets the remaining items delivered.
# If EVERY store's part is cancelled, no delivery happens, so the fee and the
# order total are both reduced to zero.
DELIVERY_FEE_RULE = (
    "The flat delivery fee stays on an order when only part of it is cancelled; "
    "it is waived in full when every item in the order is cancelled."
)

# Stated delivery-fee refund rule for returns (21):
# If EVERY unit in an order is returned and accepted with the seller at fault,
# the flat delivery fee is refunded to the shopper's wallet as well (the
# delivery shouldn't cost them when the store got the whole order wrong).
# Partial returns, or returns where the shopper was at fault, do not refund
# the delivery fee.
DELIVERY_FEE_REFUND_RULE = (
    "If every item in your order is returned because the seller was at fault, "
    "the delivery fee is refunded to your wallet too. Partial returns and "
    "change-of-mind returns do not refund the delivery fee."
)

WALLET_CHECKOUT_RULE = (
    "Your wallet balance can be applied at checkout; you pay the remaining "
    "amount in cash on delivery."
)


def recalculate_order_totals(order):
    """Recompute Order.total_price (and delivery_fee when the whole order was
    cancelled) from the slices that are still live.

    Returns the updated Order, or None if `order` is None.
    """
    if order is None:
        return None
    live = list(StoreOrder.objects.filter(order=order).exclude(status="Cancelled"))
    products_total = sum((so.subtotal or ZERO for so in live), ZERO)
    if not live:
        fee = ZERO
        # The whole order is gone: give back any wallet balance spent on it.
        from payments import services as payments_services

        payments_services.refund_wallet_applied(order)
    elif order.delivery_fee is not None:
        fee = order.delivery_fee
    else:  # older/seed orders without an explicit fee
        fee = delivery_fee(products_total)
    total = products_total + fee if live else ZERO
    if order.total_price != total or order.delivery_fee != fee:
        order.total_price = total
        order.delivery_fee = fee
        order.save(update_fields=["total_price", "delivery_fee"])
    if live and (order.wallet_applied or ZERO) > total:
        from payments import services as payments_services

        payments_services.cap_wallet_applied_to_order_total(order, order_total=total)
        order.refresh_from_db(fields=["wallet_applied"])
    return order


def cancel_store_order_restock(store_order, *, sender=None, notify_shopper=True):
    """Restore stock and sold counts once, recalculate the order total and
    cash-to-collect, tell the shopper, and refresh packing/delivery tasks.

    Safe to call repeatedly (including for an already-cancelled StoreOrder):
    `StoreOrder.stock_restored` is the idempotency guard. All status changes to
    "Cancelled" — merchant page, admin, or direct saves — reach this via
    orders.signals. Returns True when this call performed the restock.
    """
    with transaction.atomic():
        locked = StoreOrder.objects.select_for_update().get(pk=store_order.pk)
        if locked.status != "Cancelled" or locked.stock_restored:
            return False

        quantities = defaultdict(int)
        for item in locked.items.filter(product_id__isnull=False):
            quantities[item.product_id] += item.quantity or 0
        if quantities:
            from products.models import Product

            locked_products = Product.objects.select_for_update().in_bulk(
                list(quantities)
            )
            for product_id, quantity in quantities.items():
                product = locked_products.get(product_id)
                if product is None:
                    continue
                product.current_stock = (product.current_stock or 0) + quantity
                product.sold = max((product.sold or 0) - quantity, 0)
                product.save(update_fields=["current_stock", "sold", "last_updated"])

        locked.stock_restored = True
        locked.save(update_fields=["stock_restored"])

        if locked.order_id:
            recalculate_order_totals(Order.objects.get(pk=locked.order_id))
            from delivery import services as delivery_services

            delivery_services.handle_store_order_cancelled(locked)

        if notify_shopper and locked.order_id:
            order = Order.objects.filter(pk=locked.order_id).first()
            if order and order.user_id:
                store_name = locked.store.name if locked.store_id else "a store"
                Notification.objects.create(
                    recipient=order.user,
                    sender=sender,
                    message=(
                        f"Your order #{order.pk} from {store_name} was cancelled. "
                        f"Your order total is now {order.total_price or ZERO}. "
                        f"{DELIVERY_FEE_RULE}"
                    ),
                )
    return True
