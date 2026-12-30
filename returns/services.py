"""Customer returns, start to finish.

    file_return            customer files a return with a reason -> pickup
                           mission opens (free for the customer if they say
                           the item was at fault, else cash at pickup)
    (delivery app)         courier takes it customer -> merchant
    on_mission_completed   handover confirmed -> inspection joins the store's pool
    claim_return           a store helper/manager claims it (24h, exclusive)
    finish_inspection      verdict:
        accepted -> customer is refunded into their wallet. On a fault claim
                    the inspector also says whether the item really was at
                    fault: yes, the store pays the trip; no, the trip fee
                    comes out of the refund
        rejected -> the store holds the item for APPEAL_WINDOW, then a
                    courier takes it back and the customer pays in cash
    file_appeal            customer asks the platform to decide instead
    decide_appeal          a superuser upholds or overturns the store

Same conventions as fulfillment / delivery: every action returns
``(result, error_message)`` -- exactly one of the two is None.
"""

import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.formats import date_format

from delivery import services as delivery_services
from delivery.models import DeliveryClaim, DeliveryMission
from merchant_interface.models import Membership
from notifications.models import Notification
from orders.models import OrderItem
from payments import services as payments_services
from payments.rates import RETURN_PICKUP_CHARGE, RETURN_REDELIVERY_FEE, money, return_check_fee
from products.models import Product

from .models import (
    APPEAL_WINDOW,
    CLAIM_DURATION,
    RETURN_WINDOW_DAYS,
    ReturnClaim,
    ReturnRequest,
)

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
    members = Membership.objects.filter(store=store, is_active=True).select_related("user")
    if roles:
        members = members.filter(role__in=roles)
    for member in members:
        if exclude_user is None or member.user_id != exclude_user.id:
            _notify(member.user, message)


def is_store_member(user, store):
    return user.is_authenticated and Membership.objects.filter(
        user=user, store=store, is_active=True
    ).exists()


def eligible_membership(user, store):
    """The user's Membership at `store` if they may inspect returns there
    (any store role), else None."""
    if not user.is_authenticated:
        return None
    return Membership.objects.filter(
        user=user, store=store, role__in=STAFF_ROLES, is_active=True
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
def file_return(*, order_item_id, user, quantity, reason="", reason_code="changed_mind"):
    """The customer files a return for `quantity` units of one ordered item.
    Opens the customer -> merchant pickup mission in the delivery pool.
    Returns (ReturnRequest, error)."""
    item = (
        OrderItem.objects.select_for_update(of=("self",))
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

    members = Membership.objects.filter(store=store_order.store, role__in=STAFF_ROLES, is_active=True)
    if members.filter(user=user).exists() and not members.exclude(user=user).exists():
        return None, (
            "You're the only person at this store, so nobody else could inspect "
            "this return."
        )

    if reason_code not in dict(ReturnRequest.REASON_CHOICES):
        return None, "Choose why you're returning it."
    at_fault = reason_code in ReturnRequest.SELLER_FAULT_REASONS
    reason = (reason or "").strip()
    if len(reason) > MAX_REASON_LENGTH:
        return None, f"Keep the reason under {MAX_REASON_LENGTH} characters."
    if at_fault and not reason:
        return None, "Describe what's wrong with the item."

    ret = ReturnRequest.objects.create(
        order=order,
        store_order=store_order,
        store=store_order.store,
        order_item=item,
        customer=user,
        product_name=(item.product.name if item.product_id else "Item") or "Item",
        unit_price=item.price_at_purchase,
        quantity=quantity,
        reason_code=reason_code,
        reason=reason,
        pickup_fee=money(0) if at_fault else RETURN_PICKUP_CHARGE,
    )
    _, error = delivery_services.create_return_pickup_mission(ret)
    if error:  # pragma: no cover - pickup creation has no failure path today
        raise RuntimeError(error)

    pay = (
        "There's nothing to pay at pickup."
        if at_fault
        else f"Have ${ret.pickup_fee} in cash ready for the courier."
    )
    _notify(
        user,
        f"Return #{ret.pk} filed: a courier will collect {quantity} x "
        f"{ret.product_name} and take it to {ret.store.name}. {pay}",
    )
    _notify_store(
        ret.store,
        f"A customer is returning {quantity} x {ret.product_name} "
        f"(order #{order.pk}, reason: {ret.get_reason_code_display()}). It will "
        "reach you for inspection soon.",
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
    if mission.kind == "return_to_store":
        _notify_store(
            ret.store,
            f"A failed redelivery of return #{ret.pk} ({ret.quantity} x "
            f"{ret.product_name}) is coming back to your store. Handover code "
            f"for the courier: {mission.confirmation_code}",
            roles=STAFF_ROLES,
        )
    elif mission.kind == "return_pickup":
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

    if mission.kind == "return_to_store":
        if ret.status not in ("rejected", "appealed"):
            return
        ret.status = "returned_to_store"
        ret.completed_at = timezone.now()
        ret.save(update_fields=["status", "completed_at"])
        _notify(
            ret.customer,
            f"Your rejected return #{ret.pk} is back at {ret.store.name}. "
            "The re-delivery fee was waived and the store owns the item.",
            sender=courier,
        )
        _notify_store(
            ret.store,
            f"Return #{ret.pk} is back at your store after a failed redelivery. "
            "Your store owns the item and decides whether to restock it; the "
            "customer was not charged the re-delivery fee.",
            roles=STAFF_ROLES,
        )
        return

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


def _restock_product(product, quantity):
    """Put returned units of a known product back on the shelf."""
    if not product or not quantity:
        return
    product.current_stock = (product.current_stock or 0) + quantity
    product.sold = max((product.sold or 0) - quantity, 0)
    product.save(update_fields=["current_stock", "sold", "last_updated"])


def _restock(item, quantity):
    """Good returned units go back on the shelf (mirrors what a cancelled
    order does: stock back up, sold back down)."""
    if not item or not item.product_id or not quantity:
        return
    product = Product.objects.select_for_update().get(pk=item.product_id)
    _restock_product(product, quantity)


@transaction.atomic
def finish_inspection(
    *,
    claim_id,
    user,
    accepted,
    note="",
    no_fault=False,
    received_product_id=None,
    received_product_name="",
    received_quantity=None,
):
    """Record the merchant's verdict.

    The inspector is paid RETURN_CHECK_FEE_PER_ITEM per returned unit either
    way. Accepted: refund the customer (wallet) and restock. On a fault claim,
    accepting means the store pays the return trip, unless `no_fault` says the
    item was fine, in which case it comes out of the refund. Rejected: a note
    is required, and the trip back opens once the appeal window has passed.

    Wrong-item returns never auto-restock the ordered product; the inspector
    records what actually came back and that recorded product is adjusted.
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
    if accepted and no_fault and not note:
        return None, "Tell the customer why you found nothing wrong with the item."

    ret = ReturnRequest.objects.select_for_update().select_related(
        "store", "customer", "order_item"
    ).get(pk=claim.return_request_id)
    if ret.status != "received":
        return None, "This return is no longer waiting for inspection."
    if ret.customer_id == user.id:
        return None, OWN_RETURN_ERROR
    if accepted and no_fault and not ret.claims_seller_fault:
        return None, "This customer didn't say the item was at fault."

    # Validate wrong-item received stock before recording any payout/refund.
    received_product = None
    received_qty = None
    if accepted and ret.reason_code == "wrong_item":
        # Wrong item: never restock the ordered product automatically.
        # The inspector records what actually came back and adjusts that stock.
        raw_product = received_product_id
        if raw_product in (None, "", "0"):
            received_product = None
        else:
            try:
                received_product_id_int = int(raw_product)
            except (TypeError, ValueError):
                return None, "Choose the product that was received back."
            received_product = (
                Product.objects.select_for_update()
                .filter(pk=received_product_id_int, store_id=ret.store_id, is_active=True)
                .first()
            )
            if received_product is None:
                return None, "Choose a product from this store that was received back."
        try:
            received_qty = int(received_quantity) if received_quantity not in (None, "") else ret.quantity
        except (TypeError, ValueError):
            return None, "Enter a valid received quantity."
        if received_qty < 1:
            return None, "Received quantity must be at least 1."
        ret.received_product = received_product
        ret.received_product_name = (
            received_product.name if received_product else (received_product_name or "").strip()
        )
        ret.received_quantity = received_qty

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
        _refund(ret, seller_at_fault=ret.claims_seller_fault and not no_fault, now=now)

        restocked_note = ""
        if ret.reason_code == "wrong_item":
            if received_product is not None:
                _restock_product(received_product, received_qty)
                restocked_note = (
                    f" The received item recorded was {received_product.name} "
                    f"(x{received_qty}) and its stock was adjusted."
                )
            else:
                restocked_note = (
                    " The ordered product was not restocked automatically because the "
                    "wrong item was returned; no stock was adjusted."
                )
        elif not (ret.seller_at_fault and ret.reason_code == "damaged"):
            _restock(ret.order_item, ret.quantity)

        message = (
            f"Your return #{ret.pk} was accepted: ${ret.refund_amount} was added "
            "to your wallet." + restocked_note
        )
        if ret.fee_deducted:
            ret.appeal_deadline = now + APPEAL_WINDOW
            ret.save(update_fields=["appeal_deadline", "received_product", "received_product_name", "received_quantity"])
            message += (
                f" The store found nothing wrong ({note}), so the "
                f"${ret.fee_deducted} return trip came out of your refund. You can "
                f"appeal until {_when(ret.appeal_deadline)}."
            )
        else:
            ret.save(update_fields=["received_product", "received_product_name", "received_quantity"])
        ret.order.refresh_from_db()
        if ret.order.delivery_fee_refunded > 0:
            message += (
                f" Every item was returned for seller fault, so the "
                f"${ret.order.delivery_fee_refunded} delivery fee was refunded "
                "to your wallet too."
            )
        _notify(ret.customer, message, sender=user)
    else:
        ret.decision = "rejected"
        ret.status = "rejected"
        ret.seller_at_fault = False
        # A fault claim was collected for free, so that trip is billed now too.
        ret.redelivery_fee = RETURN_REDELIVERY_FEE + (
            RETURN_PICKUP_CHARGE if ret.claims_seller_fault else 0
        )
        ret.appeal_deadline = now + APPEAL_WINDOW
        ret.save()
        delivery_services.create_return_dropoff_mission(
            ret, available_at=ret.appeal_deadline
        )
        _notify(
            ret.customer,
            f"Your return #{ret.pk} was rejected: {note} You can appeal to "
            f"StoreHub until {_when(ret.appeal_deadline)}. Otherwise the item is "
            f"sent back and you pay ${ret.redelivery_fee} in cash when the "
            "courier arrives.",
            sender=user,
        )
    return claim, None


# ---------------------------------------------------------------------------
# Appeals to the platform
# ---------------------------------------------------------------------------


def _when(moment):
    return date_format(timezone.localtime(moment), "M j, H:i")


def _refund(ret, *, seller_at_fault, now):
    """Refund an accepted return and put the return trip's cost on whoever is
    responsible. Changes and saves `ret`."""
    ret.status = "refunded"
    ret.seller_at_fault = seller_at_fault
    ret.completed_at = now
    ret.save()
    payments_services.refund_return(ret)
    # Only a fault claim leaves the trip unpaid; a change of mind paid cash.
    if ret.claims_seller_fault:
        if seller_at_fault:
            payments_services.charge_store_return_trip(ret)
        else:
            ret.fee_deducted = payments_services.deduct_return_trip_fee(ret)
    ret.refund_amount = money(ret.amount) - ret.fee_deducted
    ret.save(update_fields=["fee_deducted", "refund_amount"])
    if seller_at_fault and _every_unit_returned_for_seller_fault(ret):
        payments_services.refund_delivery_fee(ret.order)


def _every_unit_returned_for_seller_fault(ret):
    """True once every ordered unit is covered by an accepted seller-fault
    return, so the delivery fee refund rule (21) applies."""
    ordered = sum(
        item.quantity or 0
        for item in OrderItem.objects.filter(store_order__order_id=ret.order_id).exclude(
            store_order__status="Cancelled"
        )
    )
    returned = (
        ReturnRequest.objects.filter(
            order_id=ret.order_id, status="refunded", seller_at_fault=True
        ).aggregate(total=Sum("quantity"))["total"]
        or 0
    )
    return ordered > 0 and returned >= ordered


@transaction.atomic
def file_appeal(*, return_id, user, note=""):
    """The customer disputes a rejection, or a fee taken from their refund."""
    ret = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
    if ret is None or ret.customer_id != user.id:
        return None, "Return not found."
    if not ret.can_appeal:
        return None, "This decision can't be appealed."
    note = (note or "").strip()
    if not note:
        return None, "Tell us why you disagree."
    if len(note) > MAX_REASON_LENGTH:
        return None, f"Keep your appeal under {MAX_REASON_LENGTH} characters."

    if ret.status == "rejected":
        # The item stays at the store until the platform has decided.
        mission = _live_return_mission(ret, "return_dropoff")
        if mission is not None:
            delivery_services.cancel_mission(mission, "the customer appealed.")
        ret.status = "appealed"
    ret.appeal_note = note
    ret.appealed_at = timezone.now()
    ret.save(update_fields=["status", "appeal_note", "appealed_at"])

    for admin in get_user_model().objects.filter(is_superuser=True, is_active=True):
        _notify(admin, f"Return #{ret.pk} was appealed and needs a decision.")
    _notify_store(
        ret.store,
        f"The customer appealed your decision on return #{ret.pk}. Keep the item "
        "until StoreHub decides.",
        roles=("owner", "manager"),
    )
    return ret, None


@transaction.atomic
def waive_appeal(*, return_id, user):
    """The customer accepts a rejection, so the item can come back right away."""
    ret = ReturnRequest.objects.select_for_update().filter(pk=return_id).first()
    if ret is None or ret.customer_id != user.id:
        return None, "Return not found."
    if ret.status != "rejected" or not ret.can_appeal:
        return None, "There's no appeal to give up on this return."
    ret.appeal_deadline = timezone.now()
    ret.save(update_fields=["appeal_deadline"])
    ret.delivery_missions.filter(kind="return_dropoff", status="open").update(
        available_at=ret.appeal_deadline
    )
    return ret, None


def appeal_options(ret):
    """The rulings open to the platform on a pending appeal: (value, label)."""
    if ret.status == "refunded":  # only the deducted trip fee is in dispute
        return [
            ("uphold", "Keep the store's decision"),
            ("refund_store_fault", "Item was at fault: store pays the trip"),
        ]
    options = [("uphold", "Keep the rejection")]
    if ret.claims_seller_fault:
        options += [
            ("refund_store_fault", "Refund, store at fault"),
            ("refund", "Refund, customer pays the trip"),
        ]
    else:
        options.append(("refund", "Refund the customer"))
    return options


def can_decide_appeal(user, ret):
    """Platform staff who have no stake in the return."""
    return (
        user.is_superuser
        and ret.customer_id != user.id
        and not is_store_member(user, ret.store)
    )


@transaction.atomic
def decide_appeal(*, return_id, user, ruling, response=""):
    """The platform's final word on an appeal."""
    ret = (
        ReturnRequest.objects.select_for_update()
        .select_related("store", "customer", "order_item")
        .filter(pk=return_id)
        .first()
    )
    if ret is None:
        return None, "Return not found."
    if not can_decide_appeal(user, ret):
        return None, "You can't decide this appeal."
    if not ret.appeal_pending:
        return None, "There's no appeal waiting on this return."
    if ruling not in dict(appeal_options(ret)):
        return None, "Choose a ruling."
    response = (response or "").strip()
    if not response:
        return None, "Explain the ruling to both sides."
    if len(response) > 500:
        return None, "Keep the explanation under 500 characters."

    now = timezone.now()
    ret.appeal_outcome = "upheld" if ruling == "uphold" else "overturned"
    ret.appeal_response = response
    ret.appeal_decided_by = user
    ret.appeal_decided_at = now
    ret.save(
        update_fields=[
            "appeal_outcome",
            "appeal_response",
            "appeal_decided_by",
            "appeal_decided_at",
        ]
    )
    store_news = f"StoreHub decided the appeal on return #{ret.pk}: {response}"

    if ret.status == "appealed":
        if ruling == "uphold":
            ret.status = "rejected"
            ret.save(update_fields=["status"])
            delivery_services.create_return_dropoff_mission(ret)
            store_news += " Your rejection stands; a courier will collect the item."
        else:
            _refund(ret, seller_at_fault=ruling == "refund_store_fault", now=now)
            # Not restocked automatically: the store said it couldn't take it.
            store_news += (
                " The customer was refunded. The item is yours; add it back to "
                "your stock if it can be sold."
            )
    elif ruling == "refund_store_fault":
        payments_services.give_back_return_trip_fee(ret)
        payments_services.charge_store_return_trip(ret)
        ret.seller_at_fault = True
        ret.fee_deducted = money(0)
        ret.refund_amount = money(ret.amount)
        ret.save(update_fields=["seller_at_fault", "fee_deducted", "refund_amount"])
        store_news += " You were charged for the return trip."
        if ret.reason_code == "damaged":
            store_news += " Take the damaged item off your stock count."

    verdict = (
        "was turned down" if ruling == "uphold" else "was decided in your favour"
    )
    message = f"Your appeal on return #{ret.pk} {verdict}: {response}"
    if ruling == "uphold" and ret.status == "rejected":
        message += (
            f" The item is coming back; have ${ret.redelivery_fee} in cash ready."
        )
    _notify(ret.customer, message)
    _notify_store(ret.store, store_news, roles=("owner", "manager"))
    return ret, None
