"""Customer returns, start to finish.

    file_return            customer files a return -> pickup mission opens
    (delivery app)         courier takes it customer -> merchant
    on_mission_completed   handover confirmed -> inspection joins the store's pool
    claim_return           a store helper/manager claims it (24h, exclusive)
    finish_inspection      verdict:
        accepted -> customer is refunded into their wallet, stock goes back
        rejected -> a mission goes into the delivery pool to take it back to
                    the customer, who is billed the re-delivery fee in cash

Same conventions as fulfillment / delivery: every action returns
``(result, error_message)`` -- exactly one of the two is None.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from delivery import services as delivery_services
from delivery.models import DeliveryClaim, DeliveryMission
from merchant_interface.models import Membership
from notifications.models import Notification
from orders.models import OrderItem
from payments import services as payments_services
from payments.rates import RETURN_PICKUP_CHARGE, RETURN_REDELIVERY_FEE, money, return_check_fee
from products.models import Product

from .models import CLAIM_DURATION, RETURN_WINDOW_DAYS, ReturnClaim, ReturnRequest

logger = logging.getLogger(__name__)

# Membership roles that may inspect returns. Owners are included so a store
# run by one person doesn't leave returns stuck.
STAFF_ROLES = ("owner", "helper", "manager")

OWN_RETURN_ERROR = "You can't inspect your own return."

MAX_REASON_LENGTH = 500


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _notify(recipient, message, sender=None):
    if recipient is not None:
        Notification.objects.create(recipient=recipient, sender=sender, message=message)


def _notify_store(store, message, roles=None, exclude_user=None):
    members = Membership.objects.filter(store=store).select_related("user")
    if roles:
        members = members.filter(role__in=roles)
    for member in members:
        if exclude_user is None or member.user_id != exclude_user.id:
            _notify(member.user, message)


def is_store_member(user, store):
    return user.is_authenticated and Membership.objects.filter(
        user=user, store=store
    ).exists()


def eligible_membership(user, store):
    """The user's Membership at `store` if they may inspect returns there
    (any store role), else None."""
    if not user.is_authenticated:
        return None
    return Membership.objects.filter(
        user=user, store=store, role__in=STAFF_ROLES
    ).first()


def _live_return_mission(return_request, kind):
    return (
        return_request.delivery_missions.filter(kind=kind)
        .exclude(status="cancelled")
        .first()
    )


def spent_quantity(order_item):
    """Units of this order item already in a (non-cancelled) return."""
    return sum(
        order_item.returns.exclude(status="cancelled").values_list("quantity", flat=True)
    )


def returnable_quantity(order_item):
    return max((order_item.quantity or 0) - spent_quantity(order_item), 0)


def window_closed(order):
    if RETURN_WINDOW_DAYS is None or not order.delivered_at:
        return False
    return timezone.now() > order.delivered_at + timedelta(days=RETURN_WINDOW_DAYS)


# ---------------------------------------------------------------------------
# Customer side
# ---------------------------------------------------------------------------


@transaction.atomic
def file_return(*, order_item_id, user, quantity, reason=""):
    """The customer files a return for `quantity` units of one ordered item.
    Opens the customer -> merchant pickup mission in the delivery pool.
    Returns (ReturnRequest, error)."""
    item = (
        OrderItem.objects.select_for_update()
        .select_related("store_order", "store_order__order", "store_order__store", "product")
        .filter(pk=order_item_id)
        .first()
    )
    # Someone else's item looks exactly like a missing one.
    if item is None or item.store_order is None or item.store_order.order.user_id != user.id:
        return None, "Order item not found."

    store_order = item.store_order
    order = store_order.order
    if store_order.status != "Delivered":
        return None, "Only items from delivered orders can be returned."

    if window_closed(order):
        return None, f"The {RETURN_WINDOW_DAYS}-day return window for this order has passed."

    try:
        quantity = int(quantity)
    except (TypeError, ValueError):
        return None, "Enter a valid quantity."
    if quantity < 1:
        return None, "Enter a quantity of at least 1."

    available = returnable_quantity(item)
    if available <= 0:
        return None, "Every unit of this item is already part of a return."
    if quantity > available:
        return None, f"You can return at most {available} of this item."

    if item.price_at_purchase is None or item.price_at_purchase <= 0:
        return None, "This item has no recorded price, so it can't be returned here."

    members = Membership.objects.filter(store=store_order.store, role__in=STAFF_ROLES)
    if members.filter(user=user).exists() and not members.exclude(user=user).exists():
        return None, (
            "You're the only person at this store, so nobody else could inspect "
            "this return."
        )

    reason = (reason or "").strip()
    if len(reason) > MAX_REASON_LENGTH:
        return None, f"Keep the reason under {MAX_REASON_LENGTH} characters."

    ret = ReturnRequest.objects.create(
        order=order,
        store_order=store_order,
        store=store_order.store,
        order_item=item,
        customer=user,
        product_name=(item.product.name if item.product_id else "Item") or "Item",
        unit_price=item.price_at_purchase,
        quantity=quantity,
        reason=reason,
        pickup_fee=RETURN_PICKUP_CHARGE,
    )
    _, error = delivery_services.create_return_pickup_mission(ret)
    if error:  # pragma: no cover - pickup creation has no failure path today
        raise RuntimeError(error)

    _notify(
        user,
        f"Return #{ret.pk} filed: a courier will collect {quantity} x "
        f"{ret.product_name} and take it to {ret.store.name}. Have "
        f"${ret.pickup_fee} in cash ready for the courier.",
    )
    _notify_store(
        ret.store,
        f"A customer is returning {quantity} x {ret.product_name} "
        f"(order #{order.pk}). It will reach you for inspection soon.",
        roles=("owner", "manager"),
        exclude_user=user,
    )
    return ret, None


@transaction.atomic
def cancel_return(*, return_id, user):
    """Customer cancels a return that no courier has collected yet."""
    ret = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
    if ret is None or ret.customer_id != user.id:
        return None, "Return not found."
    if ret.status != "requested":
        return None, "This return can no longer be cancelled."

    mission = _live_return_mission(ret, "return_pickup")
    if mission is not None:
        # Lock the mission and its claims so a courier can't mark the pickup
        # between this check and the cancellation. A claim that was ever
        # picked up counts, even if staff later released it.
        DeliveryMission.objects.select_for_update().get(pk=mission.pk)
        claims = list(DeliveryClaim.objects.select_for_update().filter(mission=mission))
        if any(c.picked_up_at for c in claims):
            return None, "A courier already has the item — it can't be cancelled now."
        delivery_services.cancel_mission(mission, "the customer cancelled the return.")

    ret.status = "cancelled"
    ret.save(update_fields=["status"])
    return ret, None


# ---------------------------------------------------------------------------
# Hooks called by the delivery app
# ---------------------------------------------------------------------------


def on_mission_picked_up(mission, courier):
    """A courier collected a return mission's goods."""
    ret = mission.return_request
    if ret is None:
        return
    if mission.kind == "return_pickup":
        _notify(
            ret.customer,
            f"A courier collected your return #{ret.pk} and is taking it to "
            f"{ret.store.name}.",
            sender=courier,
        )
        # The merchant is the RECEIVER: they read the code out to the courier.
        _notify_store(
            ret.store,
            f"A courier is bringing return #{ret.pk} ({ret.quantity} x "
            f"{ret.product_name}). Handover code for the courier: "
            f"{mission.confirmation_code}",
        )
    else:  # return_dropoff
        _notify(
            ret.customer,
            f"Your rejected return #{ret.pk} is on its way back to you. Have "
            f"${mission.cod_amount} in cash ready for the re-delivery fee and give "
            f"the courier this confirmation code: {mission.confirmation_code}",
            sender=courier,
        )


def on_mission_completed(mission, claim, courier):
    """A return mission's handover was confirmed (runs inside the delivery
    app's complete_claim transaction, after the courier has been paid)."""
    if mission.return_request_id is None:
        return
    ret = ReturnRequest.objects.select_for_update().get(pk=mission.return_request_id)

    if mission.kind == "return_pickup":
        if ret.status != "requested":
            return
        ret.status = "received"
        ret.received_at = timezone.now()
        ret.save(update_fields=["status", "received_at"])
        if claim.cash_collected:
            payments_services.record_return_pickup_fee(ret, mission.cod_amount)
        _notify(
            ret.customer,
            f"{ret.store.name} received your return #{ret.pk} and will inspect it shortly.",
            sender=courier,
        )
        _notify_store(
            ret.store,
            f"Return #{ret.pk} ({ret.quantity} x {ret.product_name}) arrived and is "
            "waiting in the return-inspection pool.",
            roles=STAFF_ROLES,
        )
        return

    # return_dropoff: the rejected item is back with the customer.
    if ret.status != "rejected":
        return
    ret.status = "returned"
    ret.completed_at = timezone.now()
    ret.save(update_fields=["status", "completed_at"])
    if claim.cash_collected:
        payments_services.record_return_redelivery_fee(ret, mission.cod_amount)
    _notify(
        ret.customer,
        f"Your return #{ret.pk} was delivered back to you.",
        sender=courier,
    )


# ---------------------------------------------------------------------------
# Store side: the inspection work pool
# ---------------------------------------------------------------------------


def release_expired_claims(store=None):
    """Put any inspection whose 24h window passed back in the pool. Called at
    the top of each action/view (no scheduler in this project) and by the
    release_expired_return_claims command."""
    qs = ReturnClaim.objects.filter(status="claimed", deadline__lte=timezone.now())
    if store is not None:
        qs = qs.filter(return_request__store=store)
    return qs.update(status="expired")


def get_active_claim(ret):
    return ret.claims.filter(status="claimed").first()


def inspection_pool(store, user=None):
    """Returns that reached the store and nobody is inspecting right now.
    Pass `user` to leave out returns they filed themselves."""
    qs = (
        ReturnRequest.objects.filter(store=store, status="received")
        .exclude(claims__status="claimed")
        .select_related("order", "customer")
        .order_by("received_at")
    )
    return qs.exclude(customer=user) if user else qs


def incoming_returns(store):
    """Returns a courier is carrying to this store right now, with the
    handover code the store must read out to them."""
    claims = (
        DeliveryClaim.objects.filter(
            mission__kind="return_pickup",
            mission__return_request__store=store,
            status="picked_up",
        )
        .select_related("mission", "mission__return_request", "courier")
        .order_by("picked_up_at")
    )
    return [
        {
            "return_request": claim.mission.return_request,
            "claim": claim,
            "courier": claim.courier,
            "confirmation_code": claim.mission.confirmation_code,
        }
        for claim in claims
    ]


@transaction.atomic
def claim_return(*, return_id, store, user):
    release_expired_claims(store=store)

    membership = eligible_membership(user, store)
    if not membership:
        return None, "You don't have permission to inspect returns for this store."

    ret = (
        ReturnRequest.objects.select_for_update().filter(pk=return_id, store=store).first()
    )
    if not ret:
        return None, "Return not found."
    if ret.status != "received":
        return None, "This return is no longer available to inspect."
    if ret.customer_id == user.id:
        return None, OWN_RETURN_ERROR
    if get_active_claim(ret):
        return None, "Someone else just claimed this return."

    claim = ReturnClaim.objects.create(
        return_request=ret,
        membership=membership,
        claimant=user,
        deadline=timezone.now() + CLAIM_DURATION,
    )
    return claim, None


@transaction.atomic
def release_claim(*, claim_id, user):
    """Hand an inspection back before the 24h deadline."""
    claim = ReturnClaim.objects.select_for_update().filter(pk=claim_id).first()
    if not claim:
        return None, "Claim not found."
    if claim.claimant_id != user.id:
        return None, "Only the person who claimed this return can release it."
    if claim.status != "claimed":
        return None, "This claim is no longer active."
    claim.status = "released"
    claim.save(update_fields=["status"])
    return claim, None


def _restock(item, quantity):
    """Good returned units go back on the shelf (mirrors what a cancelled
    order does: stock back up, sold back down)."""
    if not item.product_id:
        return
    product = Product.objects.select_for_update().get(pk=item.product_id)
    product.current_stock = (product.current_stock or 0) + quantity
    product.sold = max((product.sold or 0) - quantity, 0)
    product.save()


@transaction.atomic
def finish_inspection(*, claim_id, user, accepted, note=""):
    """Record the merchant's verdict.

    The inspector is paid RETURN_CHECK_FEE_PER_ITEM per returned unit either
    way. Accepted: refund the customer (wallet) and restock. Rejected: a note
    is required, and a return_dropoff mission opens in the delivery pool.
    """
    claim = (
        ReturnClaim.objects.select_for_update()
        .select_related("return_request")
        .filter(pk=claim_id)
        .first()
    )
    if not claim:
        return None, "Claim not found."
    if claim.claimant_id != user.id:
        return None, "Only the person who claimed this return can finish it."
    if claim.status != "claimed":
        return None, "This claim is no longer active."
    if claim.is_expired:
        claim.status = "expired"
        claim.save(update_fields=["status"])
        return None, "Your 24-hour window on this return expired — it's back in the pool."

    note = (note or "").strip()
    if len(note) > 500:
        return None, "Keep the note under 500 characters."
    if not accepted and not note:
        return None, "Tell the customer why the return was rejected."

    ret = ReturnRequest.objects.select_for_update().select_related(
        "store", "customer", "order_item"
    ).get(pk=claim.return_request_id)
    if ret.status != "received":
        return None, "This return is no longer waiting for inspection."
    if ret.customer_id == user.id:
        return None, OWN_RETURN_ERROR

    now = timezone.now()
    claim.status = "finished"
    claim.finished_at = now
    claim.items_checked = ret.quantity
    claim.fee_earned = return_check_fee(ret.quantity)
    claim.save(update_fields=["status", "finished_at", "items_checked", "fee_earned"])
    payments_services.pay_inspector(claim)

    ret.inspected_by = user
    ret.decided_at = now
    ret.decision_note = note
    if accepted:
        ret.decision = "accepted"
        ret.status = "refunded"
        ret.refund_amount = money(ret.amount)
        ret.completed_at = now
        ret.save()
        payments_services.refund_return(ret)
        _restock(ret.order_item, ret.quantity)
        _notify(
            ret.customer,
            f"Your return #{ret.pk} was accepted: ${ret.refund_amount} was added "
            "to your wallet.",
            sender=user,
        )
    else:
        ret.decision = "rejected"
        ret.status = "rejected"
        ret.redelivery_fee = RETURN_REDELIVERY_FEE
        ret.save()
        delivery_services.create_return_dropoff_mission(ret)
        _notify(
            ret.customer,
            f"Your return #{ret.pk} was rejected: {note} The item is being sent "
            f"back to you; you'll pay a ${ret.redelivery_fee} re-delivery fee in "
            "cash when the courier arrives.",
            sender=user,
        )
    return claim, None
