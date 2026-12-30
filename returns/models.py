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

# How long a customer has to appeal a store's decision to the platform. A
# rejected item stays at the store for this long before it is sent back.
APPEAL_WINDOW = timedelta(days=3)


class ReturnRequest(models.Model):
    """A customer sending some (or all) units of one ordered item back.

    Life of a return:

        requested  --courier takes it from the customer to the merchant-->
        received   --a store helper/manager inspects it (work pool)-->
            refunded  (good: the customer's money goes to their wallet)
            rejected  (bad: held at the store for APPEAL_WINDOW, then a
                       courier takes it back and the customer pays in cash)
                       --> returned
                |
                `-- appealed  (the customer asked the platform to decide)
                        --> refunded, or back to rejected --> returned
        cancelled  (customer changed their mind before the courier had it)

    Who pays for the trip to the store depends on the reason. A change of
    mind: the customer, in cash at pickup. A fault of the seller's: the store,
    once it (or the platform) agrees; the customer pays nothing up front. If
    the fault claim turns out to be wrong, the customer pays after all.
    """

    STATUS_CHOICES = (
        ("requested", "Waiting for pickup"),
        ("received", "At the merchant, waiting for inspection"),
        ("refunded", "Accepted — refunded"),
        ("rejected", "Rejected by the store"),
        ("appealed", "Under appeal"),
        ("returned", "Rejected — sent back to customer"),
        ("returned_to_store", "Failed redelivery — back at store"),
        ("cancelled", "Cancelled"),
    )
    DECISION_CHOICES = (
        ("accepted", "Accepted"),
        ("rejected", "Rejected"),
    )
    # A return in one of these states still "uses up" its units: they cannot
    # be returned a second time. (A rejected return keeps its units spent: the
    # merchant judged the item unreturnable and it went back to the customer.)
    OPEN_STATUSES = (
        "requested",
        "received",
        "rejected",
        "appealed",
        "returned_to_store",
    )

    REASON_CHOICES = (
        ("damaged", "It arrived damaged or defective"),
        ("wrong_item", "I got the wrong item"),
        ("not_as_described", "It isn't as described"),
        ("changed_mind", "I changed my mind"),
    )
    SELLER_FAULT_REASONS = ("damaged", "wrong_item", "not_as_described")
    APPEAL_OUTCOME_CHOICES = (
        ("upheld", "The store's decision stands"),
        ("overturned", "Decided in the customer's favour"),
    )

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="returns")
    store_order = models.ForeignKey(
        StoreOrder, on_delete=models.CASCADE, related_name="returns"
    )
    store = models.ForeignKey(Store, on_delete=models.PROTECT, related_name="returns")
    order_item = models.ForeignKey(
        OrderItem, on_delete=models.CASCADE, related_name="returns"
    )
    customer = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="return_requests"
    )

    # Snapshots, so later product edits can't change what a return is worth.
    product_name = models.CharField(max_length=100, blank=True)
    unit_price = models.DecimalField(max_digits=10, decimal_places=2)
    quantity = models.PositiveIntegerField()

    reason_code = models.CharField(
        max_length=16, choices=REASON_CHOICES, default="changed_mind"
    )
    # The customer's own description.
    reason = models.TextField(blank=True, max_length=500)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="requested")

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

    # Set with the verdict: who was responsible for the return.
    seller_at_fault = models.BooleanField(null=True, blank=True)
    # Return-trip fee taken out of the refund (the fault claim didn't hold).
    fee_deducted = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal("0.00")
    )

    # The customer's appeal to the platform.
    appeal_deadline = models.DateTimeField(null=True, blank=True)
    appeal_note = models.CharField(max_length=500, blank=True)
    appealed_at = models.DateTimeField(null=True, blank=True)
    appeal_outcome = models.CharField(
        max_length=10, choices=APPEAL_OUTCOME_CHOICES, blank=True
    )
    appeal_response = models.CharField(max_length=500, blank=True)
    appeal_decided_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="decided_return_appeals",
    )
    appeal_decided_at = models.DateTimeField(null=True, blank=True)

    # How many times a failed customer pickup was rescheduled (18).
    pickup_reschedules = models.PositiveSmallIntegerField(default=0)

    # For "wrong item" / mismatched returns: record what actually came back and
    # only restock that recorded product (never the ordered product automatically).
    received_product = models.ForeignKey(
        "products.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="received_returns",
    )
    received_product_name = models.CharField(max_length=100, blank=True)
    received_quantity = models.PositiveIntegerField(null=True, blank=True)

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

    @property
    def claims_seller_fault(self):
        return self.reason_code in self.SELLER_FAULT_REASONS

    @property
    def appeal_pending(self):
        return self.appealed_at is not None and not self.appeal_outcome

    @property
    def can_appeal(self):
        """A rejection, or a fee taken out of a refund, not yet appealed."""
        if self.appealed_at or not self.appeal_deadline:
            return False
        if self.status != "rejected" and not (
            self.status == "refunded" and self.fee_deducted
        ):
            return False
        return timezone.now() < self.appeal_deadline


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
        Membership,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="return_claims",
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


class ReturnDeliveryFailure(models.Model):
    """A courier's failed return pickup or failed redelivery (18)."""

    PICKUP = "return_pickup"
    REDELIVERY = "return_dropoff"
    KINDS = ((PICKUP, "Return pickup"), (REDELIVERY, "Return re-delivery"))

    PICKUP_REASON_CHOICES = (
        ("unreachable", "Couldn't reach the customer"),
        ("not_ready", "Item wasn't ready for collection"),
        ("refused_handover", "Customer wouldn't hand over the item"),
        ("wrong_address", "Couldn't find the address"),
        ("other", "Other reason"),
    )
    REDELIVERY_REASON_CHOICES = (
        ("unreachable", "Couldn't reach the customer"),
        ("refused", "Customer refused the redelivery"),
        ("wrong_address", "Couldn't find the address"),
        ("other", "Other reason"),
    )

    return_request = models.ForeignKey(
        ReturnRequest, on_delete=models.CASCADE, related_name="delivery_failures"
    )
    mission = models.ForeignKey(
        "delivery.DeliveryMission",
        on_delete=models.CASCADE,
        related_name="return_failures",
    )
    courier = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    kind = models.CharField(max_length=16, choices=KINDS)
    reason = models.CharField(max_length=20)
    note = models.CharField(max_length=255, blank=True)
    # On a failed redelivery: the re-delivery fee that was waived because the
    # customer never got the item back. Ownership stays with the store.
    fee_waived = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal("0.00"))
    rescheduled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Return #{self.return_request_id} {self.kind}: {self.reason}"
