"""All money movement goes through this module.

Lock order is always platform -> store treasury -> user wallet, so two
payouts running at the same time can never deadlock each other.
"""

import calendar
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from fulfillment.models import OrderClaim
from merchant_interface.models import Membership
from orders.models import Order, StoreOrder
from returns.models import RETURN_WINDOW_DAYS, ReturnRequest

from .models import Account, LedgerEntry, OrderSettlement, PayrollRun
from .rates import (
    CENT,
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
    return _post(
        wallet,
        amount,
        "delivery_trip",
        label,
        order_id=mission.order_id,
        ref=ref,
    )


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
    return _post(
        wallet,
        amount,
        "packing",
        f"Packed order #{order_id}",
        order_id=order_id,
        ref=ref,
    )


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
    return _post(
        wallet,
        amount,
        "return_check",
        f"Checked {return_claim.items_checked} returned item(s) — return #{request.pk}",
        order_id=request.order_id,
        store_id=request.store_id,
        ref=ref,
    )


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
    return _post(
        wallet,
        gross,
        "return_refund",
        f"Refund for returned {return_request.product_name} "
        f"(x{return_request.quantity}) — order #{order_id}",
        order_id=order_id,
        store_id=store_id,
        ref=ref,
    )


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
        commission out of that rest.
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
            membership = claim.membership
            if membership.wage_type != "percentage" or not membership.wage:
                continue
            commission = min(money(net * membership.wage / Decimal("100")), treasury.balance)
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
                f"{membership.wage}% commission on order #{order.pk} at {store}",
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
    salaried = Membership.objects.select_related("user").filter(
        store=store, wage_type="salary", role__in=SALARIED_ROLES, wage__gt=0
    )
    for membership in salaried.order_by("join_date", "pk"):
        amount = _salary_for_month(membership, period)
        if amount:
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
    owners = Membership.objects.select_related("user").filter(
        store=store, role="owner", wage_type="percentage", wage__gt=0
    )
    for membership in owners.order_by("pk"):
        share = (pool * membership.wage / Decimal("100")).quantize(CENT, rounding=ROUND_DOWN)
        share = min(share, pool - distributed)
        if share <= 0:
            continue
        wallet = _lock(user_account(membership.user))
        ref = f"payroll:{store.pk}:{period:%Y-%m}:{membership.pk}"
        _post(
            treasury,
            -share,
            "profit_share",
            f"{label} profit share to {membership.user} ({membership.wage}%)",
            store_id=store.pk,
            ref=ref,
        )
        _post(
            wallet,
            share,
            "profit_share",
            f"{label} profit share ({membership.wage}%) at {store}",
            store_id=store.pk,
            ref=ref,
        )
        distributed += share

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

    Nothing in this project runs a scheduler, so (like the claim-expiry
    helpers) this is called opportunistically when a wallet or the platform
    page is opened. `python manage.py run_payroll` does the same from cron.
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
    """Early close: pay everything up to the *current* month right now, from
    cleared money only. A month whose salaries are waiting on held money is
    skipped and paid later. Returns how many stores had the current month paid."""
    this_month = (now or timezone.now()).date().replace(day=1)
    close_due_payrolls(stores=stores, now=now)
    ran = 0
    for account in _store_accounts(stores):
        months = _unpaid_months(account)
        # A store with no sales yet has no unpaid months; still record one.
        month = next(months, this_month)
        while month <= this_month:
            if not run_payroll(account.store, month, now=now):
                break
            if month == this_month:
                ran += 1
                break
            month = next(months)
    return ran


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


@transaction.atomic
def withdraw(user, raw_amount):
    """Take money out of a wallet. Only ever subtracts what was asked, and
    never more than the available balance. Returns the ledger entry."""
    amount = parse_amount(raw_amount)
    wallet = _lock(user_account(user))
    if amount > wallet.balance:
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
