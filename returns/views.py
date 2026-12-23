"""Return pages and endpoints. A browser (anything that accepts text/html) gets
pages and redirects; other callers get JSON.

Every view is login-protected like the rest of the project.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from delivery.models import DeliveryClaim
from merchant_interface.models import Store
from orders.models import OrderItem
from payments import services as payments_services

from . import services
from .models import ReturnClaim, ReturnRequest


def _ok(**data):
    return JsonResponse({"ok": True, **data})


def _fail(message, status=400):
    return JsonResponse({"ok": False, "error": message}, status=status)


def _wants_html(request):
    return "text/html" in request.headers.get("accept", "")


def _done(request, error, success, to, *args):
    """Browser answer to a form post: flash the outcome and go to a page."""
    if error:
        messages.error(request, error)
    else:
        messages.success(request, success)
    return redirect(to, *args)


def _deny(request, message, status):
    if _wants_html(request):
        messages.error(request, message)
        return redirect("home")
    return _fail(message, status)


def _money(value):
    return None if value is None else str(value)


def serialize_return(ret, *, include_missions=False):
    data = {
        "id": ret.pk,
        "order_id": ret.order_id,
        "store_id": ret.store_id,
        "store": ret.store.name,
        "order_item_id": ret.order_item_id,
        "product": ret.product_name,
        "quantity": ret.quantity,
        "unit_price": _money(ret.unit_price),
        "amount": _money(ret.amount),
        "reason": ret.reason,
        "status": ret.status,
        "status_label": ret.get_status_display(),
        "decision": ret.decision,
        "decision_note": ret.decision_note,
        "refund_amount": _money(ret.refund_amount),
        "pickup_fee": _money(ret.pickup_fee),
        "redelivery_fee": _money(ret.redelivery_fee),
        "created_at": ret.created_at.isoformat(),
        "received_at": ret.received_at.isoformat() if ret.received_at else None,
        "decided_at": ret.decided_at.isoformat() if ret.decided_at else None,
        "completed_at": ret.completed_at.isoformat() if ret.completed_at else None,
    }
    if include_missions:
        data["missions"] = [
            {
                "id": m.pk,
                "kind": m.kind,
                "kind_label": m.get_kind_display(),
                "status": m.status,
                "fee": _money(m.fee),
                "cod_amount": _money(m.cod_amount),
            }
            for m in ret.delivery_missions.order_by("created_at")
        ]
    return data


def serialize_claim(claim):
    return {
        "id": claim.pk,
        "return": serialize_return(claim.return_request),
        "status": claim.status,
        "claimed_at": claim.claimed_at.isoformat(),
        "deadline": claim.deadline.isoformat(),
        "seconds_left": int(claim.time_left.total_seconds()),
        "items_checked": claim.items_checked,
        "fee_earned": _money(claim.fee_earned),
    }


# ---------------------------------------------------------------------------
# Customer
# ---------------------------------------------------------------------------


@login_required
@require_POST
def file_return(request, order_item_id):
    ret, error = services.file_return(
        order_item_id=order_item_id,
        user=request.user,
        quantity=request.POST.get("quantity", 1),
        reason=request.POST.get("reason", ""),
    )
    if _wants_html(request):
        if not error:
            messages.success(request, "Return filed. A courier will collect the item.")
            return redirect("returns:return_detail", ret.pk)
        messages.error(request, error)
        item = OrderItem.objects.filter(
            pk=order_item_id, store_order__order__user=request.user
        ).select_related("store_order").first()
        if item:
            return redirect("past_order", item.store_order.order_id)
        return redirect("orders_history")
    if error:
        return _fail(error)
    return JsonResponse(
        {"ok": True, "return": serialize_return(ret, include_missions=True)}, status=201
    )


@login_required
@require_GET
def my_returns(request):
    returns = ReturnRequest.objects.filter(customer=request.user).select_related("store")
    if _wants_html(request):
        return render(request, "returns/my_returns.html", {"returns": returns})
    return _ok(returns=[serialize_return(r) for r in returns])


@login_required
@require_GET
def return_detail(request, return_id):
    """Visible to the customer who filed it and to members of the store."""
    ret = get_object_or_404(ReturnRequest.objects.select_related("store"), pk=return_id)
    if ret.customer_id != request.user.id and not services.is_store_member(
        request.user, ret.store
    ):
        return _deny(request, "Return not found.", 404)
    data = serialize_return(ret, include_missions=True)
    if ret.customer_id == request.user.id:
        # Only the customer sees the code the courier needs on the way back.
        out = DeliveryClaim.objects.filter(
            mission__return_request=ret, mission__kind="return_dropoff", status="picked_up"
        ).select_related("mission").first()
        data["confirmation_code"] = out.mission.confirmation_code if out else None
    if _wants_html(request):
        return render(
            request,
            "returns/detail.html",
            {
                "ret": ret,
                "is_customer": ret.customer_id == request.user.id,
                "code": data.get("confirmation_code"),
            },
        )
    return _ok(**{"return": data})


@login_required
@require_POST
def cancel_return(request, return_id):
    ret, error = services.cancel_return(return_id=return_id, user=request.user)
    if _wants_html(request):
        return _done(request, error, "Return cancelled.", "returns:my_returns")
    if error:
        return _fail(error)
    return _ok(**{"return": serialize_return(ret)})


# ---------------------------------------------------------------------------
# Store staff
# ---------------------------------------------------------------------------


@login_required
@require_GET
def inspection_pool(request, store_id):
    """The store's return-inspection pool: unclaimed returns plus the
    current user's own active claims."""
    store = get_object_or_404(Store, pk=store_id)
    if not services.eligible_membership(request.user, store):
        return _deny(request, "You don't have permission to inspect returns for this store.", 403)
    services.release_expired_claims(store=store)
    mine = (
        ReturnClaim.objects.filter(
            claimant=request.user, status="claimed", return_request__store=store
        )
        .select_related("return_request", "return_request__store")
        .order_by("deadline")
    )
    available = services.inspection_pool(store, user=request.user)
    if _wants_html(request):
        return render(
            request,
            "returns/pool.html",
            {
                "store": store,
                "available": available,
                "claims": mine,
                "incoming": services.incoming_returns(store),
            },
        )
    return _ok(
        available=[serialize_return(r) for r in available],
        my_active_claims=[serialize_claim(c) for c in mine],
        wallet_balance=_money(payments_services.wallet_balance(request.user)),
        now=timezone.now().isoformat(),
    )


@login_required
@require_POST
def claim_return(request, store_id, return_id):
    store = get_object_or_404(Store, pk=store_id)
    claim, error = services.claim_return(return_id=return_id, store=store, user=request.user)
    if _wants_html(request):
        return _done(request, error, "Claimed. You have 24 hours to inspect it.",
                     "returns:inspection_pool", store.pk)
    if error:
        return _fail(error)
    return JsonResponse({"ok": True, "claim": serialize_claim(claim)}, status=201)


@login_required
@require_POST
def finish_inspection(request, claim_id):
    decision = request.POST.get("decision", "")
    store_id = (
        ReturnClaim.objects.filter(pk=claim_id, claimant=request.user)
        .values_list("return_request__store_id", flat=True)
        .first()
    )
    back = ("returns:inspection_pool", store_id) if store_id else ("home",)
    if decision not in ("accepted", "rejected"):
        if _wants_html(request):
            return _done(request, "Choose accept or reject.", "", *back)
        return _fail("decision must be 'accepted' or 'rejected'.")
    claim, error = services.finish_inspection(
        claim_id=claim_id,
        user=request.user,
        accepted=decision == "accepted",
        note=request.POST.get("note", ""),
    )
    if _wants_html(request):
        return _done(request, error, "Inspection recorded.", *back)
    if error:
        return _fail(error)
    claim.refresh_from_db()
    return _ok(claim=serialize_claim(claim))


@login_required
@require_POST
def release_claim(request, claim_id):
    claim, error = services.release_claim(claim_id=claim_id, user=request.user)
    if _wants_html(request):
        if error:
            return _done(request, error, "", "home")
        return _done(request, None, "Released back to the pool.",
                     "returns:inspection_pool", claim.return_request.store_id)
    if error:
        return _fail(error)
    return _ok(claim=serialize_claim(claim))


@login_required
@require_GET
def incoming(request, store_id):
    """Returns a courier is carrying to the store right now, with the code the
    store reads out to the courier at the handover. Any store member can see it."""
    store = get_object_or_404(Store, pk=store_id)
    if not services.is_store_member(request.user, store):
        return _deny(request, "You are not a member of this store.", 403)
    if _wants_html(request):
        return redirect("returns:inspection_pool", store.pk)
    return _ok(
        incoming=[
            {
                "return": serialize_return(row["return_request"]),
                "courier": str(row["courier"]),
                "confirmation_code": row["confirmation_code"],
            }
            for row in services.incoming_returns(store)
        ]
    )


@login_required
@require_GET
def store_returns(request, store_id):
    """Owner/manager oversight: every return for the store."""
    store = get_object_or_404(Store, pk=store_id)
    from merchant_interface.models import Membership

    membership = Membership.objects.filter(user=request.user, store=store).first()
    if not membership or membership.role not in ("owner", "manager"):
        return _deny(request, "You don't have permission to view this.", 403)
    services.release_expired_claims(store=store)
    returns = ReturnRequest.objects.filter(store=store).select_related("store")
    if _wants_html(request):
        return render(request, "returns/store_returns.html",
                      {"store": store, "returns": returns})
    return _ok(returns=[serialize_return(r) for r in returns])
