from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from merchant_interface.models import Membership, Store
from orders.models import Order, OrderItem, StoreOrder

User = settings.AUTH_USER_MODEL

# How long after an order is delivered a customer may still file a return.
# Set to None to allow returns at any time.
RETURN_WINDOW_DAYS = 14

# Store staff get the same exclusive 24h hold on an inspection that
# fulfillment gives them on an order.
CLAIM_DURATION = timedelta(hours=24)


class ReturnRequest(models.Model):
    """A customer sending some (or all) units of one ordered item back.

    Life of a return:

        requested  --courier takes it from the customer to the merchant-->
        received   --a store helper/manager inspects it (work pool)-->
            refunded  (good: the customer's money goes to their wallet)
            rejected  (bad: a courier takes it back; the customer pays the
                       re-delivery fee in cash) --> returned
        cancelled  (customer changed their mind before the courier had it)
    """

    STATUS_CHOICES = (
        ("requested", "Waiting for pickup"),
        ("received", "At the merchant, waiting for inspection"),
        ("refunded", "Accepted — refunded"),
        ("rejected", "Rejected — being sent back"),
        ("returned", "Rejected — sent back to customer"),
        ("cancelled", "Cancelled"),
    )
    DECISION_CHOICES = (
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
    )
    # A return in one of these states still "uses up" its units: they cannot
    # be returned a second time. (A rejected return keeps its units spent: the
    # merchant judged the item unreturnable and it went back to the customer.)
    OPEN_STATUSES = ("requested", "received", "rejected")

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="returns")
    store_order = models.ForeignKey(
        StoreOrder, on_delete=models.CASCADE, related_name="returns"
    )
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="returns")
    order_item = models.ForeignKey(
        OrderItem, on_delete=models.CASCADE, related_name="returns"
    )
    customer = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="return_requests"
    )

    # Snapshots, so later product edits can't change what a return is worth.
    product_name = models.CharField(max_length=100, blank=True)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField()

    reason = models.TextField(blank=True, max_length=500)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="requested")

    decision = models.CharField(
        max_length=10, choices=DECISION_CHOICES, null=True, blank=True
    )
    decision_note = models.CharField(max_length=500, blank=True)
    inspected_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="inspected_returns",
    )
    # Filled in as the money moves.
    refund_amount = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    # Paid in cash to the courier who collects the item.
    pickup_fee = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0.00")
    )
    redelivery_fee = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0.00")
    )

    created_at = models.DateTimeField(auto_now_add=True)
    received_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["store", "status"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gte=1), name="return_quantity_positive"
            ),
        ]

    def __str__(self):
        return f"Return #{self.pk}: {self.quantity} x {self.product_name} ({self.status})"

    @property
    def amount(self):
        """What the customer paid for the returned units."""
        return (self.unit_price or Decimal("0.00")) * self.quantity

    @property
    def is_open(self):
        return self.status in self.OPEN_STATUSES


class ReturnClaim(models.Model):
    """One store helper/manager's exclusive 24h hold on inspecting a return
    (same pattern as fulfillment.OrderClaim). Past claims are kept for
    history and pay auditing."""

    STATUS_CHOICES = (
        ("claimed", "Claimed"),
        ("finished", "Finished"),
        ("expired", "Expired"),
        ("released", "Released"),
    )

    return_request = models.ForeignKey(
        ReturnRequest, on_delete=models.CASCADE, related_name="claims"
    )
    membership = models.ForeignKey(
        Membership, on_delete=models.CASCADE, related_name="return_claims"
    )
    claimant = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="return_claims"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="claimed")
    claimed_at = models.DateTimeField(auto_now_add=True)
    deadline = models.DateTimeField()
    finished_at = models.DateTimeField(null=True, blank=True)
    items_checked = models.PositiveIntegerField(null=True, blank=True)
    fee_earned = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )

    class Meta:
        ordering = ["-claimed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["return_request"],
                condition=models.Q(status="claimed"),
                name="one_active_claim_per_return",
            )
        ]

    def __str__(self):
        return f"{self.claimant} inspecting return #{self.return_request_id} ({self.status})"

    @property
    def is_expired(self):
        return self.status == "claimed" and timezone.now() >= self.deadline

    @property
    def time_left(self):
        if self.status != "claimed":
            return timedelta(0)
        return max(self.deadline - timezone.now(), timedelta(0))
