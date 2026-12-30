"""Every number that decides who gets paid what lives in this one file.

Kept free of Django imports so any app (delivery, orders, ...) can import it
without creating an import cycle.
"""

from decimal import ROUND_HALF_UP, Decimal

# The website's commission on every product sold (10%), taken from each store's
# slice of an order when the shopper's cash has been collected. Each StoreOrder
# remembers the rate it was sold at, so changing this never rewrites old sales.
PLATFORM_FEE_RATE = Decimal("0.10")

# What the shopper pays for delivery: one flat fee per order, however many
# stores it spans, and nothing once the products reach the minimum. This is a
# price, not the cost: the platform still pays every trip and package below and
# makes up the difference out of its commission.
DELIVERY_FEE = Decimal("30.00")
FREE_DELIVERY_MINIMUM = Decimal("500.00")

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

# Maximum cash a courier may hold before remitting it. A courier at or above
# this balance cannot claim another cash-collecting mission.
COURIER_CASH_LIMIT = Decimal("5000.00")

CENT = Decimal("0.01")


def money(value):
    """Round to cents the way shoppers expect (half-up, not banker's)."""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def platform_fee(gross, rate=None):
    """The website's commission on `gross` sales, at `rate` (today's rate if
    not given)."""
    rate = PLATFORM_FEE_RATE if rate is None else rate
    return money(Decimal(gross) * rate)


def default_commission_rate():
    """Model default: the rate in force when a sale is made."""
    return PLATFORM_FEE_RATE


def percent(rate):
    """Decimal("0.10") -> "10", Decimal("0.125") -> "12.5" (for display)."""
    return f"{(Decimal(rate) * 100).normalize():f}"


def delivery_fee(subtotal):
    """What a shopper pays to have `subtotal` worth of products delivered."""
    subtotal = Decimal(subtotal or 0)
    if subtotal <= 0 or subtotal >= FREE_DELIVERY_MINIMUM:
        return money(0)
    return money(DELIVERY_FEE)


def free_delivery_gap(subtotal):
    """How much more the shopper needs to add to get free delivery."""
    return money(max(FREE_DELIVERY_MINIMUM - Decimal(subtotal or 0), 0))


def return_check_fee(item_count):
    """What the platform pays a store helper for inspecting `item_count`
    returned items (0.50 each)."""
    return money(RETURN_CHECK_FEE_PER_ITEM * int(item_count or 0))
