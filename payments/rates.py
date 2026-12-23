"""Every number that decides who gets paid what lives in this one file.

Kept free of Django imports so any app (delivery, orders, ...) can import it
without creating an import cycle.
"""

from decimal import ROUND_HALF_UP, Decimal

# The website's cut of every product sold (1%), taken from each store's slice
# of an order when the shopper's cash has been collected.
PLATFORM_FEE_RATE = Decimal("0.01")

# Flat pay per delivery trip. A store -> warehouse leg is one trip and a
# warehouse -> shopper leg is another, so a one-store order has two trips.
COURIER_TRIP_FEE = Decimal("20.00")

# Pay per package a warehouse worker packs (one package per order).
WAREHOUSE_PACK_FEE = Decimal("10.00")

# Pay per ITEM (unit) a store helper/manager checks when a customer's return
# reaches the store. Paid by the platform the moment the verdict is recorded.
RETURN_CHECK_FEE_PER_ITEM = Decimal("0.50")

# What a customer is billed when their return is rejected and the item has to
# be driven back to them (plus the unpaid collection trip if they had claimed a
# fault). Collected in cash by the courier on that trip, and the base fee is
# set equal to what the courier is paid for it so the platform nets zero.
RETURN_REDELIVERY_FEE = COURIER_TRIP_FEE

# What the trip that collects a return costs. Whoever is responsible pays it, so
# the platform never does: the customer (cash at pickup) for a change of mind,
# the store if the item was at fault.
RETURN_PICKUP_CHARGE = COURIER_TRIP_FEE

CENT = Decimal("0.01")


def money(value):
    """Round to cents the way shoppers expect (half-up, not banker's)."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def platform_fee(gross):
    """The website's 1% of a store's sales."""
    return money(Decimal(gross) * PLATFORM_FEE_RATE)


def shipping_fee(store_count):
    """Delivery & handling fee the shopper pays on an order that spans
    `store_count` stores.

    It is exactly what the platform pays out in logistics for that order: one
    pickup trip per store, one drop-off trip, and one packing fee. Charging
    this is what keeps the platform account from going negative, since the 1%
    commission alone can never cover $20 trips and $10 packing. Change
    COURIER_TRIP_FEE / WAREHOUSE_PACK_FEE and the fee follows automatically.
    """
    if not store_count or store_count < 1:
        return money(0)
    return money(COURIER_TRIP_FEE * (store_count + 1) + WAREHOUSE_PACK_FEE)


def return_check_fee(item_count):
    """What the platform pays a store helper for inspecting `item_count`
    returned items (0.50 each)."""
    return money(RETURN_CHECK_FEE_PER_ITEM * int(item_count or 0))
