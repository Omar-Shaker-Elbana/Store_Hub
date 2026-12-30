from django.db.models.signals import post_save
from django.dispatch import receiver

from . import services
from .models import StoreOrder


@receiver(post_save, sender=StoreOrder)
def restock_cancelled_store_order(sender, instance, **kwargs):
    """Every path that cancels a StoreOrder (merchant page, admin inline or
    change form, direct model save) restores stock and recalculates the order
    total exactly once. The `stock_restored` flag is the idempotency guard."""
    if kwargs.get("raw"):
        return
    if instance.status != "Cancelled" or instance.stock_restored:
        return
    services.cancel_store_order_restock(
        instance,
        sender=getattr(instance, "_cancellation_sender", None),
    )
