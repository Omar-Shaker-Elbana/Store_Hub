import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from merchant_interface.models import Store
from orders.models import Order, StoreOrder
from payments.rates import COURIER_TRIP_FEE
from warehouse.models import Warehouse

User = settings.AUTH_USER_MODEL

CLAIM_DURATION = timedelta(hours=24)
MAX_ACTIVE_CLAIMS = 5  # missions one courier can hold at the same time
MAX_CODE_ATTEMPTS = 5  # wrong confirmation codes before a claim locks

# Flat pay per trip, set in one place (payments/rates.py): store -> warehouse
# is one trip, warehouse -> shopper is another.
PICKUP_FEE = COURIER_TRIP_FEE
DROPOFF_FEE = COURIER_TRIP_FEE
# A customer who refuses this many cash-on-delivery parcels within the window
# can't order with cash on delivery until the older refusals age out.
COD_REFUSAL_LIMIT = 2
COD_REFUSAL_WINDOW = timedelta(days=90)
# Returns: customer -> merchant, and (rejected returns) merchant -> customer.
RETURN_PICKUP_FEE = COURIER_TRIP_FEE
RETURN_DROPOFF_FEE = COURIER_TRIP_FEE

# Mission kinds that are part of a return, not of an outgoing order.
RETURN_KINDS = ("return_pickup", "return_dropoff")
# An undelivered parcel going back to the merchant.
FAILED_RETURN_KIND = "failed_return"
# Kinds where a courier holding the goods keeps the mission past its deadline,
# and which leave the order's assigned delivery person alone on returns.
HELD_GOODS_KINDS = RETURN_KINDS + (FAILED_RETURN_KIND,)
# Mission kinds on which the courier may have cash to collect.
CASH_KINDS = ("dropoff", "return_pickup", "return_dropoff")


def new_confirmation_code():
    return f"{secrets.randbelow(10**6):06d}"


def area_hint(address):
    """Coarse location (last two comma-separated parts) shown in the work
    pool, so couriers can choose by area without seeing a shopper's full
    address before they claim."""
    parts = [p.strip() for p in (address or "").split(",") if p.strip()]
    if len(parts) < 2:
        # One chunk of text is the whole address (street included): show nothing.
        return ""
    if len(parts) == 2:
        # "Street, City": the last two parts ARE the whole address, so only
        # the last part (the city) is safe to show.
        return parts[-1]
    return ", ".join(parts[-2:])


class StorePickupLocation(models.Model):
    """Where couriers collect a store's goods. Store has no address field of
    its own, so it lives here (editable in admin) until the merchant
    interface grows a form for it."""

    store = models.OneToOneField(
        Store, on_delete=models.CASCADE, related_name="pickup_location"
    )
    address = models.CharField(max_length=255)
    phone = models.CharField(max_length=32, blank=True)
    notes = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return f"{self.store} pickup point"


class DeliveryMission(models.Model):
    """One leg of a delivery, waiting in (or already out of) the work pool.

    PICKUP  = merchant location -> warehouse, carrying ONLY that store's
              StoreOrder items.
    DROPOFF = warehouse -> shopper, carrying the whole order.
    RETURN_PICKUP  = customer -> the merchant (NOT the warehouse), carrying
                     the returned units for inspection.
    RETURN_DROPOFF = merchant -> customer, for a return the merchant
                     rejected. The customer pays the re-delivery fee in cash.
    FAILED_RETURN  = courier -> merchant, one per store, when a dropoff was
                     refused or the shopper couldn't be reached.

    Who holds a mission is tracked by DeliveryClaim rows (same pattern as
    fulfillment.OrderClaim), so every attempt stays in history.
    """

    KIND_CHOICES = (
        ("pickup", "Merchant → Warehouse"),
        ("dropoff", "Warehouse → Shopper"),
        ("return_pickup", "Return: Customer → Merchant"),
        ("return_dropoff", "Return: Merchant → Customer"),
        ("failed_return", "Undelivered: Back to Merchant"),
    )
    STATUS_CHOICES = (
        ("open", "Open"),
        ("completed", "Completed"),
        ("cancelled", "Cancelled"),
        ("failed", "Failed"),
    )

    kind = models.CharField(max_length=14, choices=KIND_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="open")
    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="delivery_missions"
    )
    store_order = models.ForeignKey(
        StoreOrder,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="delivery_missions",
    )
    # Return of an item: the mission belongs to a ReturnRequest. (store_order
    # stays empty on those, so cancelling a store order can never touch them.)
    return_request = models.ForeignKey(
        "returns.ReturnRequest",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="delivery_missions",
    )
    # Empty for return missions: returns never pass through the warehouse.
    warehouse = models.ForeignKey(
        Warehouse,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="missions",
    )

    # Snapshots, so later edits don't change a mission that's already live.
    pickup_address = models.CharField(max_length=255)
    pickup_contact = models.CharField(max_length=160, blank=True)
    dropoff_address = models.CharField(max_length=255)
    dropoff_contact = models.CharField(max_length=160, blank=True)
    items_snapshot = models.JSONField(default=list)

    fee = models.DecimalField(max_digits=8, decimal_places=2)
    # Cash the courier must collect from the shopper (checkout is cash-only).
    cod_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    # Read out by the RECEIVER (warehouse staff / shopper) and typed in by
    # the courier to prove the handover happened.
    confirmation_code = models.CharField(max_length=6, default=new_confirmation_code)

    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Couriers can't see or claim the mission before this (empty = right away).
    # Used to keep a rejected return at the store while it can be appealed.
    available_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["status", "kind", "created_at"])]
        constraints = [
            models.UniqueConstraint(
                fields=["store_order"],
                condition=models.Q(kind="pickup") & ~models.Q(status="cancelled"),
                name="one_live_pickup_per_store_order",
            ),
            models.UniqueConstraint(
                fields=["store_order"],
                condition=models.Q(kind="failed_return")
                & ~models.Q(status="cancelled"),
                name="one_live_failed_return_per_store_order",
            ),
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(kind="dropoff") & ~models.Q(status="cancelled"),
                name="one_live_dropoff_per_order",
            ),
            models.UniqueConstraint(
                fields=["return_request"],
                condition=models.Q(kind="return_pickup") & ~models.Q(status="cancelled"),
                name="one_live_return_pickup_per_return",
            ),
            models.UniqueConstraint(
                fields=["return_request"],
                condition=models.Q(kind="return_dropoff") & ~models.Q(status="cancelled"),
                name="one_live_return_dropoff_per_return",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} for Order #{self.order_id} ({self.status})"

    @property
    def is_return(self):
        return self.kind in RETURN_KINDS

    @property
    def item_count(self):
        return sum(int(i.get("quantity") or 0) for i in self.items_snapshot)

    @property
    def pickup_area_hint(self):
        return area_hint(self.pickup_address)

    @property
    def dropoff_area_hint(self):
        return area_hint(self.dropoff_address)


class DeliveryClaim(models.Model):
    """One courier's exclusive 24h hold on a mission."""

    ACTIVE_STATUSES = ("claimed", "picked_up")
    STATUS_CHOICES = (
        ("claimed", "Claimed"),
        ("picked_up", "Picked up"),
        ("delivered", "Delivered"),
        ("expired", "Expired"),
        ("released", "Released"),
        ("cancelled", "Cancelled"),
        ("failed", "Delivery failed"),
    )

    mission = models.ForeignKey(
        DeliveryMission, on_delete=models.CASCADE, related_name="claims"
    )
    courier = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="delivery_claims"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="claimed")
    claimed_at = models.DateTimeField(auto_now_add=True)
    deadline = models.DateTimeField()
    picked_up_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    code_attempts = models.PositiveSmallIntegerField(default=0)
    cash_collected = models.BooleanField(default=False)
    fee_earned = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True
    )

    class Meta:
        ordering = ["-claimed_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["mission"],
                condition=models.Q(status__in=("claimed", "picked_up")),
                name="one_active_claim_per_delivery_mission",
            )
        ]

    def __str__(self):
        return f"{self.courier} on mission #{self.mission_id} ({self.status})"

    @property
    def is_active(self):
        return self.status in self.ACTIVE_STATUSES

    @property
    def is_expired(self):
        return self.is_active and timezone.now() >= self.deadline

    @property
    def time_left(self):
        if not self.is_active:
            return timedelta(0)
        return max(self.deadline - timezone.now(), timedelta(0))


class DeliveryFailure(models.Model):
    """One cash-on-delivery parcel the courier couldn't hand over."""

    REFUSED = "refused"
    REASON_CHOICES = (
        (REFUSED, "Customer refused the parcel"),
        ("unreachable", "Couldn't reach the customer"),
    )

    order = models.OneToOneField(
        Order, on_delete=models.CASCADE, related_name="delivery_failure"
    )
    customer = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="delivery_failures"
    )
    courier = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    reason = models.CharField(max_length=12, choices=REASON_CHOICES)
    note = models.CharField(max_length=255, blank=True)
    # Set by staff when a refusal shouldn't count against the customer.
    forgiven = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order #{self.order_id}: {self.get_reason_display()}"
