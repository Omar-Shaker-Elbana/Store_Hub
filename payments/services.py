"""All money movement goes through this module.

Lock order is always platform -> store treasury -> user wallet, so two
payouts running at the same time can never deadlock each other.
"""

import calendar
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from fulfillment.models import OrderClaim
from merchant_interface.models import Membership
from notifications.models import Notification
from orders.models import Order, StoreOrder
from returns.models import RETURN_WINDOW_DAYS, ReturnRequest

from .models import (
    Account,
    CourierCash,
    CourierCashEntry,
    CourierRemittance,
    LedgerEntry,
    OrderSettlement,
    PayrollRun,
)
from .rates import (
    CENT,
    COURIER_CASH_LIMIT,
    DELIVERY_FEE,
    FREE_DELIVERY_MINIMUM,
    PLATFORM_FEE_RATE,
    RETURN_PICKUP_CHARGE,
    WAREHOUSE_PACK_FEE,
    delivery_fee,
    money,
    percent,
    platform_fee,
    return_check_fee,
)

ZERO = Decimal("0.00")
# Only these roles can be on a monthly salary (owners are always on a profit
# percentage — see Membership.clean()).
SALARIED_ROLES = ("manager", "helper")


class WalletError(Exception):
    """Raised with a message that is safe to show to the user."""


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------


def _get_or_create(**lookup):
    account = Account.objects.filter(**lookup).first()
    if account:
        return account
    try:
        with transaction.atomic():
            return Account.objects.create(**lookup)
    except IntegrityError:  # someone else created it a moment ago
        return Account.objects.get(**lookup)


def platform_account():
    return _get_or_create(kind=Account.PLATFORM)


def user_account(user):
    return _get_or_create(kind=Account.USER, user=user)


def store_account(store):
    return _get_or_create(kind=Account.STORE, store=store)


def wallet_balance(user):
    """Read-only: never creates a wallet just because a page was opened."""
    balance = Account.objects.filter(kind=Account.USER, user=user).values_list(
        "balance", flat=True
    ).first()
    return balance if balance is not None else ZERO


def _lock(account):
    """Re-read an account under a row lock. Must be inside a transaction."""
    return Account.objects.select_for_update().get(pk=account.pk)


def _post(account, amount, kind, description, *, order_id=None, store_id=None, ref=""):
    """Add one signed entry to an already-locked account."""
    account.balance = account.balance + amount
    account.save(update_fields=["balance"])
    return LedgerEntry.objects.create(
        account=account,
        kind=kind,
        amount=amount,
        balance_after=account.balance,
        description=description[:255],
        order_id=order_id,
        store_id=store_id,
        ref=ref,
    )


def _already_paid(account, kind, ref):
    return LedgerEntry.objects.filter(account=account, kind=kind, ref=ref).exists()


# ---------------------------------------------------------------------------
# Courier and warehouse pay (paid by the platform the moment the work is done)
# ---------------------------------------------------------------------------


@transaction.atomic
def pay_courier(claim):
    """Credit a courier for one completed trip (flat COURIER_TRIP_FEE, taken
    from the platform account). Safe to call twice for the same claim."""
    amount = money(claim.fee_earned or ZERO)
    if amount <= 0:
        return None
    ref = f"delivery_claim:{claim.pk}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(claim.courier))
    if _already_paid(wallet, "delivery_trip", ref):
        return None
    mission = claim.mission
    label = f"{mission.get_kind_display()} — order #{mission.order_id}"
    _post(
        platform,
        -amount,
        "delivery_trip",
        f"Courier pay to {claim.courier}: {label}",
        order_id=mission.order_id,
        ref=ref,
    )
    entry = _post(
        wallet,
        amount,
        "delivery_trip",
        label,
        order_id=mission.order_id,
        ref=ref,
    )
    recover_commission_debts(claim.courier)
    return entry


@transaction.atomic
def pay_packer(warehouse_claim):
    """Credit a warehouse worker for one packed package (WAREHOUSE_PACK_FEE,
    taken from the platform account). Safe to call twice for the same claim."""
    amount = WAREHOUSE_PACK_FEE
    ref = f"warehouse_claim:{warehouse_claim.pk}"
    order_id = warehouse_claim.task.order_id
    platform = _lock(platform_account())
    wallet = _lock(user_account(warehouse_claim.worker))
    if _already_paid(wallet, "packing", ref):
        return None
    _post(
        platform,
        -amount,
        "packing",
        f"Packing pay to {warehouse_claim.worker}: order #{order_id}",
        order_id=order_id,
        ref=ref,
    )
    entry = _post(
        wallet,
        amount,
        "packing",
        f"Packed order #{order_id}",
        order_id=order_id,
        ref=ref,
    )
    recover_commission_debts(warehouse_claim.worker)
    return entry


# ---------------------------------------------------------------------------
# Returns: inspection pay, customer refund, re-delivery fee
# ---------------------------------------------------------------------------


@transaction.atomic
def pay_inspector(return_claim):
    """Credit the store helper/manager who checked a returned item: 0.50 per
    item, paid by the platform. Safe to call twice for the same claim."""
    amount = return_check_fee(return_claim.items_checked)
    if amount <= 0:
        return None
    ref = f"return_claim:{return_claim.pk}"
    request = return_claim.return_request
    platform = _lock(platform_account())
    wallet = _lock(user_account(return_claim.claimant))
    if _already_paid(wallet, "return_check", ref):
        return None
    _post(
        platform,
        -amount,
        "return_check",
        f"Return check pay to {return_claim.claimant}: return #{request.pk}",
        order_id=request.order_id,
        store_id=request.store_id,
        ref=ref,
    )
    entry = _post(
        wallet,
        amount,
        "return_check",
        f"Checked {return_claim.items_checked} returned item(s) — return #{request.pk}",
        order_id=request.order_id,
        store_id=request.store_id,
        ref=ref,
    )
    recover_commission_debts(return_claim.claimant)
    return entry


@transaction.atomic
def refund_return(return_request):
    """Give the customer back what they paid for the returned items.

    It reverses the sale: the platform hands back the commission it took and the
    store treasury hands back the rest. A treasury can never go below zero,
    so whatever it cannot cover is advanced by the platform and recorded as
    the store's debt, which settle_order takes back from its next sales.
    Idempotent per return. Returns the customer's ledger entry (None if
    already refunded).
    """
    gross = money(return_request.amount)
    if gross <= 0:
        return None
    ref = f"return:{return_request.pk}"
    platform = _lock(platform_account())
    treasury = _lock(store_account(return_request.store))
    wallet = _lock(user_account(return_request.customer))
    if _already_paid(wallet, "return_refund", ref):
        return None

    owed_by_store = gross - platform_fee(gross, return_request.store_order.commission_rate)
    from_store = max(min(owed_by_store, treasury.balance), ZERO)
    from_platform = gross - from_store
    shortfall = owed_by_store - from_store
    if shortfall > 0:
        treasury.debt += shortfall
        treasury.save(update_fields=["debt"])
    order_id = return_request.order_id
    store_id = return_request.store_id
    if from_store > 0:
        _post(
            treasury,
            -from_store,
            "return_refund",
            f"Refund to {return_request.customer}: return #{return_request.pk}",
            order_id=order_id,
            store_id=store_id,
            ref=ref,
        )
    if from_platform > 0:
        _post(
            platform,
            -from_platform,
            "return_refund",
            f"Platform share of refund (commission back + any treasury shortfall): "
            f"return #{return_request.pk}",
            order_id=order_id,
            store_id=store_id,
            ref=ref,
        )
    entry = _post(
        wallet,
        gross,
        "return_refund",
        f"Refund for returned {return_request.product_name} "
        f"(x{return_request.quantity}) — order #{order_id}",
        order_id=order_id,
        store_id=store_id,
        ref=ref,
    )
    _reverse_staff_commission(return_request)
    return entry


# ---------------------------------------------------------------------------
# Checkout wallet and delivery-fee refund rule (21)
# ---------------------------------------------------------------------------


@transaction.atomic
def apply_wallet_to_order(user, order):
    """Apply the shopper's wallet balance toward an order at checkout.

    Cash on delivery is then collected only for the remainder. Idempotent per
    order, and capped at the order total so a wallet can never go negative.
    Returns the amount applied.
    """
    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    already = money(locked_order.wallet_applied or ZERO)
    if already > 0:
        return already
    total = money(locked_order.total_price or ZERO)
    if total <= 0 or user is None:
        return ZERO
    platform = _lock(platform_account())
    wallet = _lock(user_account(user))
    ref = f"checkout_wallet:{order.pk}"
    if _already_paid(wallet, "checkout_wallet", ref):
        return ZERO
    amount = min(total, wallet.balance)
    if amount <= 0:
        return ZERO
    _post(
        wallet,
        -amount,
        "checkout_wallet",
        f"Wallet applied to order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    _post(
        platform,
        amount,
        "checkout_wallet",
        f"Wallet payment toward order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    locked_order.wallet_applied = amount
    locked_order.save(update_fields=["wallet_applied"])
    return amount


@transaction.atomic
def refund_wallet_applied(order):
    """Give back the wallet balance spent on an order that was cancelled in
    full. Idempotent per order."""
    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    amount = money(locked_order.wallet_applied or ZERO)
    if amount <= 0:
        return ZERO
    ref = f"checkout_wallet_refund:{order.pk}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(locked_order.user))
    if _already_paid(wallet, "checkout_wallet_refund", ref):
        return ZERO
    _post(
        platform,
        -amount,
        "checkout_wallet_refund",
        f"Wallet payment refunded on cancelled order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    _post(
        wallet,
        amount,
        "checkout_wallet_refund",
        f"Wallet balance returned for cancelled order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    locked_order.wallet_applied = ZERO
    locked_order.save(update_fields=["wallet_applied"])
    return amount


@transaction.atomic
def cap_wallet_applied_to_order_total(order, *, order_total=None):
    """Refund any wallet amount that exceeds the order's current total.

    Used after a partial cancellation: the shopper keeps wallet coverage up to
    the remaining amount due, but any excess (from cancelled items) is returned
    to their wallet. Idempotent because the order row is locked and only the
    excess over the current total is refunded.
    """
    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    applied = money(locked_order.wallet_applied or ZERO)
    if applied <= 0:
        return ZERO
    total = money(locked_order.total_price if order_total is None else order_total)
    excess = applied - total
    if excess <= 0:
        return ZERO
    ref = f"checkout_wallet_refund_partial:{order.pk}:{applied}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(locked_order.user))
    if _already_paid(wallet, "checkout_wallet_refund", ref):
        return ZERO
    _post(
        platform,
        -excess,
        "checkout_wallet_refund",
        f"Excess wallet payment refunded after order #{order.pk} was partially cancelled",
        order_id=order.pk,
        ref=ref,
    )
    _post(
        wallet,
        excess,
        "checkout_wallet_refund",
        f"Wallet balance returned for cancelled items in order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    locked_order.wallet_applied = total
    locked_order.save(update_fields=["wallet_applied"])
    return excess


@transaction.atomic
def refund_delivery_fee(order):
    """Refund the flat delivery fee to the customer's wallet when every unit
    in the order was returned with the seller at fault (see
    orders.services.DELIVERY_FEE_REFUND_RULE). Idempotent per order."""
    locked_order = Order.objects.select_for_update().get(pk=order.pk)
    fee = money(locked_order.delivery_fee or ZERO)
    if fee <= 0 or money(locked_order.delivery_fee_refunded or ZERO) > 0:
        return ZERO
    if locked_order.user is None:
        return ZERO
    ref = f"delivery_fee_refund:{order.pk}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(locked_order.user))
    if _already_paid(wallet, "delivery_fee_refund", ref):
        return ZERO
    _post(
        platform,
        -fee,
        "delivery_fee_refund",
        f"Delivery fee refunded on order #{order.pk} (all items returned, seller at fault)",
        order_id=order.pk,
        ref=ref,
    )
    _post(
        wallet,
        fee,
        "delivery_fee_refund",
        f"Delivery fee refund for order #{order.pk}",
        order_id=order.pk,
        ref=ref,
    )
    locked_order.delivery_fee_refunded = fee
    locked_order.save(update_fields=["delivery_fee_refunded"])
    return fee


def _reverse_staff_commission(return_request):
    """Reverse percentage commission in proportion to everything refunded on
    the store order so far. Working from the running total means several
    partial returns add up exactly. Whatever the worker's wallet can't cover is
    recorded on the claim and taken from their later earnings."""
    store_order = return_request.store_order
    gross = money(store_order.subtotal or ZERO)
    if gross <= 0:
        return
    earlier = ReturnRequest.objects.filter(
        store_order=store_order, status="refunded"
    ).exclude(pk=return_request.pk)
    refunded = money(return_request.amount) + sum(
        (money(ret.amount) for ret in earlier), ZERO
    )

    claims = OrderClaim.objects.select_for_update().filter(
        store_order=store_order, status="finished"
    )
    for claim in claims:
        wallet = _lock(user_account(claim.claimant))
        original = LedgerEntry.objects.filter(
            account=wallet, kind="commission", ref=f"claim:{claim.pk}"
        ).aggregate(total=Sum("amount"))["total"] or ZERO
        if original <= 0:
            continue
        if refunded >= gross:
            target = money(original)
        else:
            target = (original * refunded / gross).quantize(CENT, rounding=ROUND_DOWN)
        due = target - claim.commission_reversed
        if due <= 0:
            continue
        taken = min(due, wallet.balance)
        if taken > 0:
            _move_commission(
                wallet, claim, taken,
                f"return:{return_request.pk}:claim:{claim.pk}",
                return_request.order_id,
            )
        short = due - taken
        claim.commission_reversed = target
        claim.commission_owed += short
        claim.wage_earned = money(original) - target
        claim.save(update_fields=["commission_reversed", "commission_owed", "wage_earned"])
        if short > 0:
            Notification.objects.create(
                recipient=claim.claimant,
                message=(
                    f"${short} of commission on order #{return_request.order_id} was "
                    "refunded to the customer. It will be taken from your next earnings."
                ),
            )


def _move_commission(wallet, claim, amount, ref, order_id):
    """Move reversed commission from a worker's wallet back to the store."""
    store = claim.store_order.store
    treasury = _lock(store_account(store))
    for account, signed, text in (
        (wallet, -amount, f"Commission reversed (order #{order_id})"),
        (treasury, amount, f"Staff commission returned ({claim.claimant})"),
    ):
        _post(
            account, signed, "commission_reversal", text,
            order_id=order_id, store_id=store.pk, ref=ref,
        )


@transaction.atomic
def recover_commission_debts(user):
    """Take commission still owed out of a wallet that has just been credited."""
    claims = OrderClaim.objects.select_for_update().filter(
        claimant=user, commission_owed__gt=0
    ).order_by("pk")
    for claim in claims:
        wallet = _lock(user_account(user))
        taken = min(claim.commission_owed, wallet.balance)
        if taken <= 0:
            return
        prefix = f"recover:{claim.pk}:"
        number = LedgerEntry.objects.filter(account=wallet, ref__startswith=prefix).count() + 1
        _move_commission(wallet, claim, taken, f"{prefix}{number}", claim.store_order.order_id)
        claim.commission_owed -= taken
        claim.save(update_fields=["commission_owed"])


def _post_trip_fee(account, amount, description, ref, return_request):
    return _post(
        account,
        amount,
        "return_fee",
        description,
        order_id=return_request.order_id,
        store_id=return_request.store_id,
        ref=ref,
    )


@transaction.atomic
def charge_store_return_trip(return_request):
    """The item was at fault, so the store pays for the trip that brought it
    back (the platform has already paid the courier). Whatever the treasury
    can't cover becomes debt, like a refund shortfall. Idempotent."""
    amount = RETURN_PICKUP_CHARGE
    ref = f"return_trip_store:{return_request.pk}"
    platform = _lock(platform_account())
    treasury = _lock(store_account(return_request.store))
    if _already_paid(platform, "return_fee", ref):
        return
    from_store = max(min(amount, treasury.balance), ZERO)
    if amount > from_store:
        treasury.debt += amount - from_store
        treasury.save(update_fields=["debt"])
    if from_store > 0:
        text = f"Return trip for faulty item: return #{return_request.pk}"
        _post_trip_fee(treasury, -from_store, text, ref, return_request)
        _post_trip_fee(platform, from_store, text, ref, return_request)


@transaction.atomic
def deduct_return_trip_fee(return_request):
    """The fault claim didn't hold up, so the customer pays for the trip after
    all, out of the refund they were just given (never more than it).
    Returns the amount taken."""
    ref = f"return_trip_deduct:{return_request.pk}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(return_request.customer))
    if _already_paid(wallet, "return_fee", ref):
        return ZERO
    amount = min(RETURN_PICKUP_CHARGE, money(return_request.amount), wallet.balance)
    if amount <= 0:
        return ZERO
    text = f"Return trip fee: return #{return_request.pk}"
    _post_trip_fee(wallet, -amount, text, ref, return_request)
    _post_trip_fee(platform, amount, text, ref, return_request)
    return amount


@transaction.atomic
def give_back_return_trip_fee(return_request):
    """An appeal showed the item was at fault: the customer gets the deducted
    trip fee back (charge the store separately)."""
    amount = money(return_request.fee_deducted)
    ref = f"return_trip_undo:{return_request.pk}"
    platform = _lock(platform_account())
    wallet = _lock(user_account(return_request.customer))
    if amount <= 0 or _already_paid(wallet, "return_fee", ref):
        return
    text = f"Return trip fee given back after appeal: return #{return_request.pk}"
    _post_trip_fee(platform, -amount, text, ref, return_request)
    _post_trip_fee(wallet, amount, text, ref, return_request)


@transaction.atomic
def record_return_pickup_fee(return_request, amount):
    """Book the cash the courier collected when picking up a return."""
    amount = money(amount or ZERO)
    if amount <= 0:
        return None
    ref = f"return_pickup:{return_request.pk}"
    platform = _lock(platform_account())
    if _already_paid(platform, "return_fee", ref):
        return None
    return _post(
        platform,
        amount,
        "return_fee",
        f"Pickup fee for return #{return_request.pk}",
        order_id=return_request.order_id,
        store_id=return_request.store_id,
        ref=ref,
    )


@transaction.atomic
def record_return_redelivery_fee(return_request, amount):
    """The courier collected the re-delivery fee in cash from the customer;
    book it to the platform (which pays the courier for that trip)."""
    amount = money(amount or ZERO)
    if amount <= 0:
        return None
    ref = f"return:{return_request.pk}"
    platform = _lock(platform_account())
    if _already_paid(platform, "return_fee", ref):
        return None
    return _post(
        platform,
        amount,
        "return_fee",
        f"Re-delivery fee for rejected return #{return_request.pk}",
        order_id=return_request.order_id,
        store_id=return_request.store_id,
        ref=ref,
    )


# ---------------------------------------------------------------------------
# Order settlement (runs when the shopper's cash has been collected)
# ---------------------------------------------------------------------------


@transaction.atomic
def settle_order(order_id):
    """Split the shopper's cash for a delivered order.

    For every delivered store slice:
      * the commission it was sold at goes to the platform account,
      * the rest goes to that store's treasury,
      * a percentage-wage helper/manager who finished the claim gets their
        commission out of that rest (owners take profit share at payroll
        instead, so they never get a staff commission here).
    The delivery fee agreed at checkout (nothing for free delivery) goes to
    the platform, which already advanced the courier and packing pay.

    Idempotent: returns the existing OrderSettlement if already settled.
    """
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order is None:
        return None
    existing = OrderSettlement.objects.filter(order=order).first()
    if existing:
        return existing

    store_orders = list(
        StoreOrder.objects.select_related("store")
        .filter(order=order, status="Delivered")
        .order_by("pk")
    )
    if not store_orders:
        return None

    platform = _lock(platform_account())
    gross_total = ZERO
    fee_total = ZERO

    for store_order in store_orders:
        gross = money(store_order.subtotal or ZERO)
        fee = platform_fee(gross, store_order.commission_rate)
        net = gross - fee
        store = store_order.store
        ref = f"store_order:{store_order.pk}"

        if fee > 0:
            _post(
                platform,
                fee,
                "platform_fee",
                f"{percent(store_order.commission_rate)}% commission on order "
                f"#{order.pk} sales at {store}",
                order_id=order.pk,
                store_id=store.pk,
                ref=ref,
            )
        treasury = _lock(store_account(store))
        _post(
            treasury,
            net,
            "sale",
            f"Order #{order.pk} sales (after {fee} commission)",
            order_id=order.pk,
            store_id=store.pk,
            ref=ref,
        )

        claims = OrderClaim.objects.select_related("membership", "claimant").filter(
            store_order=store_order, status="finished"
        )
        for claim in claims:
            # Use the wage terms snapshotted when the work was claimed (falling
            # back to the membership) so later pay changes or removal cannot
            # alter commission for already-finished work.
            membership = claim.membership
            role = claim.role_at_claim or (membership.role if membership else None)
            wage_type = claim.wage_type_at_claim or (
                membership.wage_type if membership else None
            )
            wage = (
                claim.wage_at_claim
                if claim.wage_at_claim is not None
                else (membership.wage if membership else None)
            )
            # Owners are paid through their profit share in payroll, not a
            # per-order staff commission on top of it.
            if role == "owner":
                continue
            if wage_type != "percentage" or not wage:
                continue
            commission = min(money(net * wage / Decimal("100")), treasury.balance)
            if commission <= 0:
                continue
            wallet = _lock(user_account(claim.claimant))
            claim_ref = f"claim:{claim.pk}"
            _post(
                treasury,
                -commission,
                "commission",
                f"Commission to {claim.claimant} on order #{order.pk}",
                order_id=order.pk,
                store_id=store.pk,
                ref=claim_ref,
            )
            _post(
                wallet,
                commission,
                "commission",
                f"{wage}% commission on order #{order.pk} at {store}",
                order_id=order.pk,
                store_id=store.pk,
                ref=claim_ref,
            )
            claim.wage_earned = commission
            claim.save(update_fields=["wage_earned"])

        # After staff commission: that is the workers' pay, not the store's.
        repay = min(treasury.debt, treasury.balance)
        if repay > 0:
            treasury.debt -= repay
            treasury.save(update_fields=["debt"])
            for account, amount in ((treasury, -repay), (platform, repay)):
                _post(
                    account,
                    amount,
                    "debt_repayment",
                    f"{store} repays an earlier refund or return fee from order #{order.pk}",
                    order_id=order.pk,
                    store_id=store.pk,
                    ref=ref,
                )

        gross_total += gross
        fee_total += fee

    shipping = order.delivery_fee
    if shipping is None:  # not placed through checkout
        shipping = delivery_fee(gross_total)
    if shipping > 0:
        _post(
            platform,
            shipping,
            "shipping_fee",
            f"Delivery fee — order #{order.pk}",
            order_id=order.pk,
            ref=f"order:{order.pk}",
        )
    # Wallet money was already received at checkout: consume it here.
    wallet_used = money(order.wallet_applied or ZERO)
    if wallet_used > 0:
        _post(
            platform,
            -wallet_used,
            "checkout_wallet_settled",
            f"Wallet payment used for order #{order.pk}",
            order_id=order.pk,
            ref=f"checkout_wallet:{order.pk}",
        )

    for claim in OrderClaim.objects.filter(
        store_order__in=store_orders, status="finished"
    ):
        recover_commission_debts(claim.claimant)

    return OrderSettlement.objects.create(
        order=order,
        gross_sales=gross_total,
        platform_fee=fee_total,
        shipping_fee=shipping,
    )


# ---------------------------------------------------------------------------
# Earnings held until they can no longer be refunded
# ---------------------------------------------------------------------------

def _unsettled_returns(store, now):
    """Returns that can still cost the store money: waiting for a verdict or
    for the platform, or still open to appeal."""
    appealable = Q(appealed_at__isnull=True, appeal_deadline__gt=now)
    pending = Q(appealed_at__isnull=False, appeal_outcome="")
    return ReturnRequest.objects.filter(store=store).select_related("store_order").filter(
        Q(status__in=("requested", "received", "appealed"))
        | (Q(status="rejected") & appealable)
        | (Q(status="refunded", fee_deducted__gt=0) & (appealable | pending))
    )


def _store_exposure(ret):
    """What the store would pay if this return went against it."""
    trip = RETURN_PICKUP_CHARGE if ret.claims_seller_fault else ZERO
    if ret.status == "refunded":  # already refunded; only the trip is in doubt
        return trip
    return ret.amount - platform_fee(ret.amount, ret.store_order.commission_rate) + trip


def _return_window():
    return timedelta(days=RETURN_WINDOW_DAYS or 0)


def held_earnings(store, balance, now=None, delivered_before=None):
    """The part of a treasury `balance` that may not be paid out yet.

    A delivered order's money is held while its return window is open. After
    that, only what returns and appeals could still cost stays held.
    `delivered_before` (a date) limits the answer to orders delivered before it.
    """
    now = now or timezone.now()
    cutoff = now - _return_window()
    in_window = Q(pk__in=[])
    if RETURN_WINDOW_DAYS is not None:
        in_window = Q(order__delivered_at__gte=cutoff) | Q(
            order__delivered_at__isnull=True, order__settlement__settled_at__gte=cutoff
        )
    store_orders = list(
        StoreOrder.objects.filter(
            store=store, status="Delivered", order__settlement__isnull=False
        )
        .filter(in_window | Q(returns__in=_unsettled_returns(store, now)))
        .select_related("order", "order__settlement")
        .distinct()
    )
    if delivered_before:
        store_orders = [
            so
            for so in store_orders
            if (so.order.delivered_at or so.order.settlement.settled_at).date()
            < delivered_before
        ]
    if not store_orders:
        return ZERO

    # What is left of each order in this treasury.
    left = dict(
        LedgerEntry.objects.filter(
            account__kind=Account.STORE,
            account__store=store,
            order_id__in=[so.order_id for so in store_orders],
        )
        .order_by()
        .values_list("order_id")
        .annotate(total=Sum("amount"))
    )
    pending = {}
    for ret in _unsettled_returns(store, now):
        value = _store_exposure(ret)
        pending[ret.store_order_id] = pending.get(ret.store_order_id, ZERO) + value

    total = ZERO
    for so in store_orders:
        remaining = max(left.get(so.order_id) or ZERO, ZERO)
        delivered = so.order.delivered_at or so.order.settlement.settled_at
        if RETURN_WINDOW_DAYS is not None and delivered >= cutoff:
            total += remaining
        else:
            total += min(pending.get(so.pk, ZERO), remaining)

    return min(total, max(balance, ZERO))


def store_funds(store):
    """Read-only figures for the store's pages."""
    account = Account.objects.filter(kind=Account.STORE, store=store).first()
    balance = account.balance if account else ZERO
    held = held_earnings(store, balance)
    return {
        "balance": balance,
        "held": held,
        "available": balance - held,
        "debt": account.debt if account else ZERO,
    }


# ---------------------------------------------------------------------------
# Monthly payroll (salaries first, then the owners share what is left)
# ---------------------------------------------------------------------------


def next_month(day):
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return date(year, month, 1)


def _month_end(period):
    return period.replace(day=calendar.monthrange(period.year, period.month)[1])


def _salary_for_month(membership, period):
    """Full monthly salary, pro-rated by days if they joined mid-month.
    Returns None if they hadn't joined yet by the end of the month."""
    last_day = _month_end(period)
    joined = membership.join_date
    if joined and joined > last_day:
        return None
    days_in_month = last_day.day
    if joined and joined > period:
        days_worked = (last_day - joined).days + 1
        return money(membership.wage * days_worked / days_in_month)
    return money(membership.wage)


def _overlap_days(start, end, period_start, period_end):
    lo = max(start, period_start)
    hi = min(end, period_end)
    if hi < lo:
        return 0
    return (hi - lo).days + 1


def _terms_for_month(membership, period):
    """Yield (role,wage_type,wage,days) terms that applied in the month.

    Uses MembershipTerm history when present (effective-dated, so raises and
    departures don't rewrite past months). Falls back to the current membership
    row for legacy data with no terms yet.
    """
    period_start = period.replace(day=1)
    period_end = _month_end(period)
    days_in_month = period_end.day
    terms = list(membership.terms.all()) if hasattr(membership, "terms") else []
    # If there is no term history (or it is out of sync with the membership,
    # e.g. bulk-updated fixtures), fall back to the current membership terms.
    if not terms or (
        terms[-1].role != membership.role
        or terms[-1].wage_type != membership.wage_type
        or terms[-1].wage != membership.wage
    ):
        joined = membership.join_date or date.min
        if joined > period_end:
            return []
        start = max(joined, period_start)
        end = period_end
        if not getattr(membership, "is_active", True):
            end = min(end, getattr(membership, "end_date", None) or period_end)
        days = _overlap_days(start, end, period_start, period_end)
        if days <= 0:
            return []
        return [(membership.role, membership.wage_type, membership.wage, days, days_in_month)]
    result = []
    for term in terms:
        start = max(term.effective_from, period_start)
        term_end = term.effective_to or period_end
        end = min(term_end, period_end)
        days = _overlap_days(start, end, period_start, period_end)
        if days > 0:
            result.append((term.role, term.wage_type, term.wage, days, days_in_month))
    return result


def _salary_due_for_month(membership, period):
    total = ZERO
    for role, wage_type, wage, days, days_in_month in _terms_for_month(membership, period):
        if role in SALARIED_ROLES and wage_type == "salary" and wage and wage > 0:
            total += money(wage * Decimal(days) / Decimal(days_in_month))
    return total


def _owner_share_for_month(membership, period, pool):
    """Owner profit share for the month, pro-rated by active owner-days.

    If an owner was active only part of the month (left/joined mid-month), they
    receive that fraction of their percentage share; unearned remainder stays in
    the treasury (no one else gets it automatically).
    """
    total = ZERO
    for role, wage_type, wage, days, days_in_month in _terms_for_month(membership, period):
        if role == "owner" and wage_type == "percentage" and wage and wage > 0:
            share = (pool * wage / Decimal("100")) * (Decimal(days) / Decimal(days_in_month))
            total += share
    return money(total)


@transaction.atomic
def run_payroll(store, period, *, now=None):
    """Pay one store's month. Returns the PayrollRun, or None if that month
    was already paid or has to wait for held money (see held_earnings).

    Only cleared money is paid out.
    1. Salaried managers/helpers are paid from it. If it can't cover
       everyone, each is paid the same fraction of what they are owed (the
       shortfall is recorded on the run, not carried).
    2. Whatever is left is shared among the owners by their profit-share
       percentage. Any unallocated remainder stays in the treasury.

    A shortfall is never carried, so while salaries can't be met and some of
    this month's sales (or earlier ones) are still held, the month is left
    unpaid and tried again later.
    """
    period = period.replace(day=1)
    treasury = _lock(store_account(store))
    # Checked *after* taking the lock, so two payroll runs started at the
    # same moment can't both decide the month is still unpaid.
    if PayrollRun.objects.filter(store=store, period=period).exists():
        return None
    label = f"{period:%B %Y}"

    owed = []
    # Use pay-history terms so past months use the wage/role that applied then
    # (pro-rated on changes) and departed staff still get what they earned.
    memberships = Membership.objects.select_related("user").filter(
        store=store
    ).prefetch_related("terms")
    for membership in memberships.order_by("join_date", "pk"):
        amount = _salary_due_for_month(membership, period)
        if amount and amount > 0:
            owed.append((membership, amount))
    due = sum((amount for _, amount in owed), ZERO)

    spendable = treasury.balance - held_earnings(store, treasury.balance, now)
    if due > spendable and held_earnings(
        store, treasury.balance, now, delivered_before=next_month(period)
    ):
        return None

    full = due <= spendable
    ratio = Decimal("1") if full or due == 0 else spendable / due
    paid = ZERO
    for membership, amount in owed:
        pay = amount if full else (amount * ratio).quantize(CENT, rounding=ROUND_DOWN)
        pay = min(pay, spendable - paid)
        if pay <= 0:
            continue
        wallet = _lock(user_account(membership.user))
        ref = f"payroll:{store.pk}:{period:%Y-%m}:{membership.pk}"
        _post(
            treasury,
            -pay,
            "salary",
            f"{label} salary to {membership.user}",
            store_id=store.pk,
            ref=ref,
        )
        _post(
            wallet,
            pay,
            "salary",
            f"{label} salary at {store}",
            store_id=store.pk,
            ref=ref,
        )
        paid += pay

    pool = spendable - paid
    distributed = ZERO
    for membership in memberships.order_by("pk"):
        share = _owner_share_for_month(membership, period, pool).quantize(CENT, rounding=ROUND_DOWN)
        share = min(share, pool - distributed)
        if share <= 0:
            continue
        wallet = _lock(user_account(membership.user))
        ref = f"payroll:{store.pk}:{period:%Y-%m}:{membership.pk}"
        _post(
            treasury,
            -share,
            "profit_share",
            f"{label} profit share to {membership.user}",
            store_id=store.pk,
            ref=ref,
        )
        _post(
            wallet,
            share,
            "profit_share",
            f"{label} profit share at {store}",
            store_id=store.pk,
            ref=ref,
        )
        distributed += share

    for membership in memberships:
        recover_commission_debts(membership.user)

    return PayrollRun.objects.create(
        store=store,
        period=period,
        salaries_due=due,
        salaries_paid=paid,
        profit_distributed=distributed,
    )


def _unpaid_months(account):
    """Unpaid months of one store's treasury, oldest first, never ending."""
    last = PayrollRun.objects.filter(store=account.store).order_by("-period").first()
    if last:
        month = next_month(last.period)
    else:
        first_entry = account.entries.order_by("created_at", "id").first()
        if first_entry is None:
            return
        month = first_entry.created_at.date().replace(day=1)
    while True:
        yield month
        month = next_month(month)


def _store_accounts(stores):
    accounts = Account.objects.filter(kind=Account.STORE).select_related("store")
    return accounts if stores is None else accounts.filter(store__in=stores)


def close_due_payrolls(stores=None, now=None):
    """Pay every fully finished month that hasn't been paid yet.

    Run by the scheduled `run_payroll` job (`python manage.py run_payroll` from
    cron / systemd timer / CI schedule, see deploy/ and .github/workflows/).
    Never called from page views. Each store+month is protected by a treasury
    row lock and a unique PayrollRun constraint, so running the job twice
    (even concurrently) never pays a month twice.
    """
    this_month = (now or timezone.now()).date().replace(day=1)
    closed = 0
    for account in _store_accounts(stores):
        for month in _unpaid_months(account):
            # Stop at a waiting month too, so a later one is never paid first.
            if month >= this_month or not run_payroll(account.store, month, now=now):
                break
            closed += 1
    return closed


def run_payroll_now(stores=None, now=None):
    """Close finished payroll months now.

    An unfinished (current) month is not paid early, because that would pay a
    full month before it is earned. It is paid when the month is finished by
    close_due_payrolls() / the scheduled run_payroll command.
    """
    return close_due_payrolls(stores=stores, now=now)


# ---------------------------------------------------------------------------
# Withdrawals
# ---------------------------------------------------------------------------


def parse_amount(raw):
    try:
        amount = Decimal(str(raw).strip())
        if not amount.is_finite():
            raise InvalidOperation
        # Always round *down* to cents: never take more than was asked for.
        amount = amount.quantize(CENT, rounding=ROUND_DOWN)
    except (InvalidOperation, ValueError):
        raise WalletError("Enter a valid amount.")
    if amount <= 0:
        raise WalletError("Enter an amount greater than zero.")
    return amount


# ---------------------------------------------------------------------------
# Courier cash held on hand (cash-on-delivery / return fees) and remittances
# ---------------------------------------------------------------------------


def courier_cash_limit():
    return money(getattr(settings, "COURIER_CASH_LIMIT", COURIER_CASH_LIMIT))


def _lock_courier_cash(courier):
    """Inside a transaction: get or create this courier's cash record locked."""
    cash = CourierCash.objects.select_for_update().filter(courier=courier).first()
    if cash:
        return cash
    try:
        with transaction.atomic():
            return CourierCash.objects.create(courier=courier)
    except IntegrityError:
        return CourierCash.objects.select_for_update().get(courier=courier)


def courier_cash(courier):
    """Read-only summary of how much shopper cash a courier is holding."""
    record = CourierCash.objects.filter(courier=courier).first()
    if record is None:
        return {"collected": ZERO, "remitted": ZERO, "outstanding": ZERO}
    return {
        "collected": record.collected,
        "remitted": record.remitted,
        "outstanding": record.outstanding,
    }


def outstanding_cash(courier):
    return courier_cash(courier)["outstanding"]


def available_to_withdraw(user):
    """Trip pay / wages minus any shopper cash still in the courier's hands."""
    return max(ZERO, wallet_balance(user) - outstanding_cash(user))


@transaction.atomic
def record_cash_collection(courier, raw_amount, *, claim=None, order_id=None):
    """Record shopper cash physically collected by a courier.

    Idempotent per delivery claim: completing the same claim twice can never
    add the cash twice. Safe to call from inside complete_claim's transaction.
    """
    amount = money(raw_amount)
    if amount <= 0:
        return None
    ref = f"delivery_claim:{claim.pk}" if claim else ""
    if ref and CourierCashEntry.objects.filter(
        courier=courier, kind=CourierCashEntry.COLLECTION, ref=ref
    ).exists():
        return None
    cash = _lock_courier_cash(courier)
    label = f"Cash collected on {claim.mission.get_kind_display()} (claim #{claim.pk})" if claim else "Cash collected"
    entry = CourierCashEntry.objects.create(
        courier=courier,
        kind=CourierCashEntry.COLLECTION,
        amount=amount,
        description=label,
        claim=claim,
        order_id=order_id,
        ref=ref,
    )
    cash.collected = cash.collected + amount
    cash.save(update_fields=["collected", "updated_at"])
    return entry


@transaction.atomic
def record_remittance(courier, raw_amount, *, note="", recorded_by=None):
    """Record a courier handing collected cash over to the platform."""
    amount = parse_amount(raw_amount)
    cash = _lock_courier_cash(courier)
    if amount > cash.outstanding:
        raise WalletError(
            f"{courier} only owes ${cash.outstanding} in cash — remit at most that amount."
        )
    remittance = CourierRemittance.objects.create(
        courier=courier,
        amount=amount,
        note=(note or "").strip(),
        recorded_by=recorded_by,
    )
    CourierCashEntry.objects.create(
        courier=courier,
        kind=CourierCashEntry.REMITTANCE,
        amount=amount,
        description=note or f"Cash remittance #{remittance.pk}",
        remittance=remittance,
        ref=f"remittance:{remittance.pk}",
    )
    cash.remitted = cash.remitted + amount
    cash.save(update_fields=["remitted", "updated_at"])
    return remittance


def courier_cash_summary():
    """Reconciliation for the platform page: collected = remitted + outstanding.

    Totals come straight from the append-only ledger, with the per-courier
    `CourierCash` outstanding shown alongside so any drift is visible.
    """
    rows = []
    for record in CourierCash.objects.select_related("courier").order_by(
        "-updated_at", "courier__username"
    ):
        entries = record.courier.cash_entries
        collected = entries.filter(kind=CourierCashEntry.COLLECTION).aggregate(
            t=Sum("amount")
        )["t"] or ZERO
        remitted = entries.filter(kind=CourierCashEntry.REMITTANCE).aggregate(
            t=Sum("amount")
        )["t"] or ZERO
        rows.append(
            {
                "courier": record.courier,
                "collected": collected,
                "remitted": remitted,
                "outstanding": collected - remitted,
                "recorded_outstanding": record.outstanding,
            }
        )
    totals = {
        "collected": sum((r["collected"] for r in rows), ZERO),
        "remitted": sum((r["remitted"] for r in rows), ZERO),
        "outstanding": sum((r["outstanding"] for r in rows), ZERO),
    }
    return {
        "rows": rows,
        "remittances": CourierRemittance.objects.select_related("courier", "recorded_by")[:50],
        "totals": totals,
        "limit": courier_cash_limit(),
    }


@transaction.atomic
def withdraw(user, raw_amount):
    """Take money out of a wallet. Outstanding courier cash is held against
    the balance so trip pay can't be withdrawn while shopper cash is on hand."""
    amount = parse_amount(raw_amount)
    wallet = _lock(user_account(user))
    outstanding = outstanding_cash(user)
    available = max(ZERO, wallet.balance - outstanding)
    if amount > available:
        if outstanding > 0:
            raise WalletError(
                f"You are holding ${outstanding} in unremitted cash. "
                f"Remit it before withdrawing (available to withdraw: ${available})."
            )
        raise WalletError(
            f"You can only withdraw up to your available balance (${wallet.balance})."
        )
    return _post(wallet, -amount, "withdrawal", "Withdrawal")


# ---------------------------------------------------------------------------
# Read models for the pages
# ---------------------------------------------------------------------------


def wallet_totals(account):
    entries = account.entries
    earned = entries.filter(amount__gt=0).aggregate(t=Sum("amount"))["t"] or ZERO
    withdrawn = (
        entries.filter(kind="withdrawal").aggregate(t=Sum("amount"))["t"] or ZERO
    )
    month_start = timezone.now().date().replace(day=1)
    earned_month = (
        entries.filter(amount__gt=0, created_at__date__gte=month_start).aggregate(
            t=Sum("amount")
        )["t"]
        or ZERO
    )
    return {
        "earned": earned,
        "withdrawn": -withdrawn,
        "earned_month": earned_month,
    }


def platform_summary():
    """Everything the superuser page needs about the website's own money."""
    platform = platform_account()
    entries = platform.entries
    month_start = timezone.now().date().replace(day=1)

    def total(kind, since=None, negate=False):
        qs = entries.filter(kind=kind)
        if since:
            qs = qs.filter(created_at__date__gte=since)
        value = qs.aggregate(t=Sum("amount"))["t"] or ZERO
        return -value if negate else value

    in_flight = (
        entries.filter(
            kind__in=("delivery_trip", "packing"),
            order__settlement__isnull=True,
            order__delivery_failure__isnull=True,
        ).aggregate(t=Sum("amount"))["t"]
        or ZERO
    )
    # What delivering those orders will bring in: delivery fee + commission.
    in_transit = entries.filter(
        kind__in=("delivery_trip", "packing"),
        order__settlement__isnull=True,
        order__delivery_failure__isnull=True,
    ).values("order_id")
    expected = sum(
        (
            platform_fee(so.subtotal or ZERO, so.commission_rate)
            for so in StoreOrder.objects.filter(order_id__in=in_transit).exclude(status="Cancelled")
        ),
        ZERO,
    ) + (
        Order.objects.filter(pk__in=in_transit).aggregate(t=Sum("delivery_fee"))["t"] or ZERO
    )
    # Trips and packing of orders that were never paid for: not coming back.
    failed = entries.filter(
        kind__in=("delivery_trip", "packing"), order__delivery_failure__isnull=False
    )
    month_net = (
        entries.filter(created_at__date__gte=month_start).aggregate(t=Sum("amount"))["t"]
        or ZERO
    )
    return {
        "account": platform,
        "balance": platform.balance,
        "fees_total": total("platform_fee"),
        "fees_month": total("platform_fee", month_start),
        "shipping_total": total("shipping_fee"),
        "shipping_month": total("shipping_fee", month_start),
        "courier_total": total("delivery_trip", negate=True),
        "courier_month": total("delivery_trip", month_start, negate=True),
        "packing_total": total("packing", negate=True),
        "packing_month": total("packing", month_start, negate=True),
        "refunds_total": total("return_refund", negate=True),
        "refunds_month": total("return_refund", month_start, negate=True),
        "inspection_total": total("return_check", negate=True),
        "inspection_month": total("return_check", month_start, negate=True),
        "return_fees_total": total("return_fee"),
        "return_fees_month": total("return_fee", month_start),
        # Courier/packing pay already advanced for orders whose cash hasn't
        # arrived yet, and what delivering them will bring in.
        "in_flight": -in_flight,
        "expected_from_in_flight": expected,
        "commission_percent": percent(PLATFORM_FEE_RATE),
        "delivery_fee": DELIVERY_FEE,
        "free_delivery_minimum": FREE_DELIVERY_MINIMUM,
        "month_net": month_net,
        "month_start": month_start,
        "failed_total": -(failed.aggregate(t=Sum("amount"))["t"] or ZERO),
        "failed_month": -(
            failed.filter(created_at__date__gte=month_start).aggregate(t=Sum("amount"))["t"]
            or ZERO
        ),
        "repaid_total": total("debt_repayment"),
        "owed_by_stores": Account.objects.filter(kind=Account.STORE).aggregate(
            t=Sum("debt")
        )["t"]
        or ZERO,
        "orders_settled": OrderSettlement.objects.count(),
        "cash_collected": sum(
            CourierCashEntry.objects.filter(kind=CourierCashEntry.COLLECTION).values_list(
                "amount", flat=True
            ),
            ZERO,
        ),
        "cash_remitted": sum(
            CourierCashEntry.objects.filter(kind=CourierCashEntry.REMITTANCE).values_list(
                "amount", flat=True
            ),
            ZERO,
        ),
        "cash_outstanding": sum(
            CourierCash.objects.values_list("collected", flat=True)
        )
        - sum(CourierCash.objects.values_list("remitted", flat=True)),
    }


def warehouse_worker_payouts(since=None):
    """Per warehouse worker: packages packed and what the platform paid them."""
    qs = LedgerEntry.objects.filter(kind="packing", account__kind=Account.USER)
    if since:
        qs = qs.filter(created_at__date__gte=since)
    return (
        qs.values("account__user__id", "account__user__username", "account__user__email")
        .annotate(packages=Count("id"), paid=Sum("amount"))
        .order_by("-paid", "account__user__username")
    )
