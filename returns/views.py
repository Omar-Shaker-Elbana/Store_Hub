"""Backend endpoints for returns. They answer with JSON so they work (and are
testable) before any templates exist; the frontend can consume them as-is or
the views can be switched to render templates later.

Every view is login-protected like the rest of the project.
"""

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from delivery.models import DeliveryClaim
from merchant_interface.models import Store
from payments import services as payments_services

from . import services
from .models import ReturnClaim, ReturnRequest


def _ok(**data):
    return JsonResponse({"ok": True, **data})


def _fail(message, status=400):
    return JsonResponse({"ok": False, "error": message}, status=status)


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
    if error:
        return _fail(error)
    return JsonResponse(
        {"ok": True, "return": serialize_return(ret, include_missions=True)}, status=201
    )


@login_required
@require_GET
def my_returns(request):
    returns = ReturnRequest.objects.filter(customer=request.user).select_related("store")
    return _ok(returns=[serialize_return(r) for r in returns])


@login_required
@require_GET
def return_detail(request, return_id):
    """Visible to the customer who filed it and to members of the store."""
    ret = get_object_or_404(ReturnRequest.objects.select_related("store"), pk=return_id)
    if ret.customer_id != request.user.id and not services.is_store_member(
        request.user, ret.store
    ):
        return _fail("Return not found.", status=404)
    data = serialize_return(ret, include_missions=True)
    if ret.customer_id == request.user.id:
        # Only the customer sees the code the courier needs on the way back.
        out = DeliveryClaim.objects.filter(
            mission__return_request=ret, mission__kind="return_dropoff", status="picked_up"
        ).select_related("mission").first()
        data["confirmation_code"] = out.mission.confirmation_code if out else None
    return _ok(**{"return": data})


@login_required
@require_POST
def cancel_return(request, return_id):
    ret, error = services.cancel_return(return_id=return_id, user=request.user)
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
        return _fail("You don't have permission to inspect returns for this store.", 403)
    services.release_expired_claims(store=store)
    mine = (
        ReturnClaim.objects.filter(
            claimant=request.user, status="claimed", return_request__store=store
        )
        .select_related("return_request", "return_request__store")
        .order_by("deadline")
    )
    return _ok(
        available=[serialize_return(r) for r in services.inspection_pool(store)],
        my_active_claims=[serialize_claim(c) for c in mine],
        wallet_balance=_money(payments_services.wallet_balance(request.user)),
        now=timezone.now().isoformat(),
    )


@login_required
@require_POST
def claim_return(request, store_id, return_id):
    store = get_object_or_404(Store, pk=store_id)
    claim, error = services.claim_return(return_id=return_id, store=store, user=request.user)
    if error:
        return _fail(error)
    return JsonResponse({"ok": True, "claim": serialize_claim(claim)}, status=201)


@login_required
@require_POST
def finish_inspection(request, claim_id):
    decision = request.POST.get("decision", "")
    if decision not in ("accepted", "rejected"):
        return _fail("decision must be 'accepted' or 'rejected'.")
    claim, error = services.finish_inspection(
        claim_id=claim_id,
        user=request.user,
        accepted=decision == "accepted",
        note=request.POST.get("note", ""),
    )
    if error:
        return _fail(error)
    claim.refresh_from_db()
    return _ok(claim=serialize_claim(claim))


@login_required
@require_POST
def release_claim(request, claim_id):
    claim, error = services.release_claim(claim_id=claim_id, user=request.user)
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
        return _fail("You are not a member of this store.", 403)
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
        return _fail("You don't have permission to view this.", 403)
    services.release_expired_claims(store=store)
    returns = ReturnRequest.objects.filter(store=store).select_related("store")
    return _ok(returns=[serialize_return(r) for r in returns])
