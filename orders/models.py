from decimal import Decimal

from django.conf import settings
from django.db import models

from merchant_interface.models import Store
from payments.rates import default_commission_rate, percent
from products.models import Product

User = settings.AUTH_USER_MODEL


class Order(models.Model):
    """One checkout transaction: single user, single shipping address, single payment.
    May fan out into several StoreOrders when the cart spans multiple merchants."""

    PAYMENT_CHOICES = (
        ("cash", "Cash"),
        # ('card', 'Card'),
    )

    STATUS_CHOICES = (
        ("Pending", "Pending"),
        ("Processing", "Processing"),
        ("Shipped", "Shipped"),
        ("At Warehouse", "At Warehouse"),
        ("Out for Delivery", "Out for Delivery"),
        ("Delivered", "Delivered"),
        ("Cancelled", "Cancelled"),
        # The courier couldn't hand the parcel over and is taking it back.
        ("Delivery Failed", "Delivery Failed"),
        ("Returned to Store", "Returned to Store"),
    )

    user = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    shipped_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    total_price = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # Flat per-order delivery price agreed at checkout. A partial cancellation
    # leaves it unchanged; if every StoreOrder is cancelled, no delivery takes
    # place and it is waived (see orders.services.DELIVERY_FEE_RULE).
    delivery_fee = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # Wallet balance applied at checkout (21). Cash on delivery is collected
    # only for total_price - wallet_applied. Refunded if the order is fully
    # cancelled; delivery_fee_refunded is set when the delivery-fee refund
    # rule for full seller-fault returns applies.
    wallet_applied = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    delivery_fee_refunded = models.DecimalField(
        max_digits=10, decimal_places=2, default=Decimal("0.00")
    )
    shipping_address = models.CharField(max_length=255, null=True, blank=True)
    # Validated at checkout and snapshotted here so couriers can reach the
    # customer during delivery. Only the courier holding the mission sees it.
    customer_phone = models.CharField(max_length=20, blank=True, null=True)
    payment_type = models.CharField(
        max_length=4, choices=PAYMENT_CHOICES, null=True, blank=True
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Pending", null=True, blank=True
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order #{self.pk} ({self.user})"


class StoreOrder(models.Model):
    """A single merchant's slice of an Order. Status and delivery_person live
    here, not on Order, so Store A can mark their items Shipped without
    touching Store B's items in the same checkout."""

    STATUS_CHOICES = (
        ("Pending", "Pending"),
        ("Processing", "Processing"),
        ("Shipped", "Shipped"),
        ("At Warehouse", "At Warehouse"),
        ("Out for Delivery", "Out for Delivery"),
        ("Delivered", "Delivered"),
        ("Cancelled", "Cancelled"),
        # The courier couldn't hand the parcel over and is taking it back.
        ("Delivery Failed", "Delivery Failed"),
        ("Returned to Store", "Returned to Store"),
    )

    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name="store_orders",
        null=True,
        blank=True,
    )
    store = models.ForeignKey(Store, on_delete=models.PROTECT, null=True, blank=True)
    delivery_person = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_store_orders",
    )
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default="Pending", null=True, blank=True
    )
    subtotal = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # The platform's commission rate when this was sold. Settlement and refunds
    # both use it, so a sale is always reversed at the rate it was made at.
    commission_rate = models.DecimalField(
        max_digits=5, decimal_places=4, default=default_commission_rate
    )
    # Set once when a cancellation restores the ordered units, so repeated
    # saves (or an admin edit of an already-cancelled slice) never restock twice.
    stock_restored = models.BooleanField(default=False)

    class Meta:
        ordering = ["-order__created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["order", "store"], name="unique_store_per_order"
            )
        ]

    @property
    def commission_percent(self):
        return percent(self.commission_rate)

    def __str__(self):
        return f"{self.store} portion of Order #{self.order_id} — {self.status}"


class OrderItem(models.Model):
    store_order = models.ForeignKey(
        StoreOrder,
        on_delete=models.CASCADE,
        related_name="items",
        null=True,
        blank=True,
    )
    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, null=True, blank=True
    )
    quantity = models.PositiveIntegerField(default=1)
    price_at_purchase = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1),
                name="order_item_quantity_gte_1",
            ),
        ]

    def clean(self):
        super().clean()
        if self.quantity is None or self.quantity < 1:
            from django.core.exceptions import ValidationError

            raise ValidationError({"quantity": "Quantity must be at least 1."})

    def save(self, *args, **kwargs):
        if self.quantity is None or self.quantity < 1:
            raise ValueError("OrderItem.quantity must be at least 1")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.quantity} x {self.product}"
