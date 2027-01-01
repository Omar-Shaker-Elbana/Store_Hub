import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from orders.models import StoreOrder
from warehouse.models import Warehouse

from . import services
from .models import StorePickupLocation

logger = logging.getLogger(__name__)


@receiver(pre_save, sender=StoreOrder)
def remember_previous_status(sender, instance, **kwargs):
    if kwargs.get("raw"):
        return
    instance._delivery_prev_status = (
        StoreOrder.objects.filter(pk=instance.pk)
        .values_list("status", flat=True)
        .first()
        if instance.pk
        else None
    )


@receiver(post_save, sender=StoreOrder)
def react_to_store_order_status(sender, instance, **kwargs):
    """Every StoreOrder save keeps Order.status in step; a move to Shipped
    (from fulfillment's finish_claim, the merchant form, or admin alike)
    opens the pickup mission; a move to Cancelled closes it.

    Failures are logged, not raised, so a delivery problem (e.g. no
    warehouse configured yet) can never break fulfillment or merchant
    order management. The backfill_delivery_missions command repairs gaps.
    """
    if kwargs.get("raw") or not instance.order_id:
        return
    previous = getattr(instance, "_delivery_prev_status", None)
    try:
        with transaction.atomic():
            services.sync_order_status(instance.order_id)
            if previous == instance.status:
                return
            if instance.status == "Shipped":
                mission, error = services.create_pickup_mission(instance)
                if error:
                    logger.warning(
                        "No pickup mission for StoreOrder #%s: %s", instance.pk, error
                    )
                    if "warehouse" in error.lower():
                        # Staff get a live alert listing every blocked order (27).
                        services.alert_staff_no_warehouse()
            elif instance.status == "Cancelled":
                services.handle_store_order_cancelled(instance)
    except Exception:
        logger.exception("delivery: reacting to StoreOrder #%s failed", instance.pk)


@receiver(post_save, sender=Warehouse)
@receiver(post_delete, sender=Warehouse)
def retry_delivery_when_warehouse_changes(sender, instance, **kwargs):
    """A missing warehouse should never leave orders stuck: as soon as an
    active warehouse exists, dispatch the pickup missions and packing tasks
    that were blocked (27)."""
    if kwargs.get("raw"):
        return
    try:
        services.retry_blocked_warehouse_orders()
    except Exception:
        logger.exception("delivery: retrying blocked orders after warehouse change failed")

@receiver(post_save, sender=StorePickupLocation)
def dispatch_orders_waiting_for_pickup_address(sender, instance, **kwargs):
    """Orders marked Shipped before the store had a pickup address get their
    courier mission as soon as one is saved."""
    if kwargs.get("raw") or not (instance.address or "").strip():
        return
    waiting = StoreOrder.objects.filter(
        store_id=instance.store_id, status="Shipped"
    ).order_by("pk")
    for store_order in waiting:
        try:
            with transaction.atomic():
                services.create_pickup_mission(store_order)  # idempotent
        except Exception:
            logger.exception("delivery: dispatching StoreOrder #%s failed", store_order.pk)
