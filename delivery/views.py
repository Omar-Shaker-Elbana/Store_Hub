from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone

from orders.models import Order
from returns.models import ReturnDeliveryFailure

from . import services
from .models import (
    CASH_KINDS,
    FAILURE_DISPUTE_WINDOW,
    FAIL_PROOF_CONTACT_ATTEMPTS,
    FAIL_PROOF_MIN_MINUTES,
    MAX_RETURN_PICKUP_RESCHEDULES,
    CustomerFailureConfirmation,
    DeliveryClaim,
    DeliveryContactAttempt,
    DeliveryFailure,
    DeliveryMission,
)


def courier_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not services.is_courier(request.user):
            messages.error(
                request, "Only registered delivery partners can use the work pool."
            )
            return redirect("home")
        return view(request, *args, **kwargs)

    return wrapper


def staff_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


@courier_required
def work_pool(request):
    """Courier dashboard: unclaimed missions anyone on the delivery team can
    take, plus the current user's own active claims."""
    services.release_expired_claims()

    kind = request.GET.get("kind")
    available_missions = (
        services.open_missions(kind)
        .select_related("order", "warehouse", "store_order__store")
        .order_by("created_at")
    )
    my_active_claims = (
        DeliveryClaim.objects.filter(
            courier=request.user, status__in=DeliveryClaim.ACTIVE_STATUSES
        )
        .select_related("mission", "mission__order")
        .order_by("deadline")
    )
    context = {
        "available_missions": available_missions,
        "my_active_claims": my_active_claims,
        "kind": kind,
        "now": timezone.now(),
    }
    return render(request, "delivery/work_pool.html", context)


@courier_required
def claim_mission(request, mission_id):
    if request.method != "POST":
        return redirect("delivery:work_pool")

    claim, error = services.claim_mission(mission_id=mission_id, user=request.user)
    if error:
        messages.error(request, error)
        return redirect("delivery:work_pool")

    messages.success(request, "Mission claimed — you have 24 hours to finish it.")
    return redirect("delivery:claim_detail", claim_id=claim.id)


@login_required
def claim_detail(request, claim_id):
    claim = get_object_or_404(
        DeliveryClaim.objects.select_related(
            "mission", "mission__order", "mission__warehouse", "courier"
        ),
        id=claim_id,
    )
    is_holder = claim.courier_id == request.user.id
    if not is_holder and not request.user.is_staff:
        messages.error(request, "You don't have permission to view this mission.")
        return redirect("home")

    if claim.is_expired:
        services.release_expired_claims()
        claim.refresh_from_db()

    mission = claim.mission
    # Issue 19: the checkout phone is private to the courier who holds the
    # mission. Never expose it to staff, non-holders, or the work pool.
    holder_phone = (
        mission.customer_phone
        if is_holder and claim.is_active and mission.customer_phone
        else None
    )
    attempts = list(
        DeliveryContactAttempt.objects.filter(claim=claim).order_by("created_at")
    )
    context = {
        "claim": claim,
        "mission": mission,
        "can_act": is_holder and claim.is_active,
        "needs_cash": mission.kind in CASH_KINDS and mission.cod_amount > 0,
        "customer_phone": holder_phone,
        "contact_attempts": attempts,
        "contact_attempts_needed": FAIL_PROOF_CONTACT_ATTEMPTS,
        "min_proof_minutes": FAIL_PROOF_MIN_MINUTES,
        "customer_confirmed": CustomerFailureConfirmation.objects.filter(
            order_id=mission.order_id
        ).exists(),
        "return_failure_reasons": (
            ReturnDeliveryFailure.PICKUP_REASON_CHOICES
            if mission.kind == "return_pickup"
            else ReturnDeliveryFailure.REDELIVERY_REASON_CHOICES
        ),
        "max_return_reschedules": MAX_RETURN_PICKUP_RESCHEDULES,
        "now": timezone.now(),
    }
    return render(request, "delivery/claim_detail.html", context)


@courier_required
def pick_up_claim(request, claim_id):
    if request.method != "POST":
        return redirect("delivery:claim_detail", claim_id=claim_id)
    claim, error = services.mark_picked_up(claim_id=claim_id, user=request.user)
    if error:
        messages.error(request, error)
    else:
        messages.success(request, "Marked as picked up — the clock keeps running.")
    return redirect("delivery:claim_detail", claim_id=claim_id)


@courier_required
def complete_claim(request, claim_id):
    if request.method != "POST":
        return redirect("delivery:claim_detail", claim_id=claim_id)
    claim, error = services.complete_claim(
        claim_id=claim_id,
        user=request.user,
        code=request.POST.get("code", ""),
        cash_collected=request.POST.get("cash_collected") == "on",
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(request, "Handover confirmed — your wallet was credited.")
    return redirect("delivery:claim_detail", claim_id=claim_id)


@courier_required
def log_contact_attempt(request, claim_id):
    if request.method != "POST":
        return redirect("delivery:claim_detail", claim_id=claim_id)
    attempt, error = services.log_contact_attempt(
        claim_id=claim_id,
        user=request.user,
        method=request.POST.get("method", ""),
        note=request.POST.get("note", ""),
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(request, "Contact attempt logged.")
    return redirect("delivery:claim_detail", claim_id=claim_id)


@courier_required
def fail_claim(request, claim_id):
    if request.method != "POST":
        return redirect("delivery:claim_detail", claim_id=claim_id)
    claim = DeliveryClaim.objects.filter(id=claim_id).first()
    if claim and claim.mission.kind in ("return_pickup", "return_dropoff"):
        _, error = services.report_return_failure(
            claim_id=claim_id,
            user=request.user,
            reason=request.POST.get("reason", ""),
            note=request.POST.get("note", ""),
        )
    else:
        _, error = services.fail_delivery(
            claim_id=claim_id,
            user=request.user,
            reason=request.POST.get("reason", ""),
            note=request.POST.get("note", ""),
            evidence=request.POST.get("evidence") or None,
        )
    if error:
        messages.error(request, error)
        return redirect("delivery:claim_detail", claim_id=claim_id)
    messages.success(
        request, "Failure reported. Take the parcel back to the store(s)."
    )
    return redirect("delivery:work_pool")


@courier_required
def release_claim(request, claim_id):
    if request.method != "POST":
        return redirect("delivery:claim_detail", claim_id=claim_id)
    claim, error = services.release_claim(claim_id=claim_id, user=request.user)
    if error:
        messages.error(request, error)
        return redirect("delivery:claim_detail", claim_id=claim_id)
    messages.success(request, "Mission released back to the pool.")
    return redirect("delivery:work_pool")


@login_required
def order_tracking(request, order_id):
    """Shopper-facing progress for one of their own orders. The dropoff
    confirmation code is only revealed once the courier is on the way."""
    order = get_object_or_404(
        Order.objects.prefetch_related("store_orders__store", "store_orders__delivery_person"),
        pk=order_id,
        user=request.user,
    )
    # Return trips are tracked on the return itself, not on the order.
    missions = DeliveryMission.objects.filter(
        order=order, kind__in=("pickup", "dropoff")
    ).order_by("created_at")
    out_claim = (
        DeliveryClaim.objects.filter(
            mission__order=order, mission__kind="dropoff", status="picked_up"
        )
        .select_related("mission", "courier")
        .first()
    )
    context = {
        "order": order,
        "missions": missions,
        "dropoff_claim": out_claim,
        "confirmation_code": out_claim.mission.confirmation_code if out_claim else None,
        "delivery_failure": DeliveryFailure.objects.filter(order=order).first(),
        "failure_confirmation": CustomerFailureConfirmation.objects.filter(
            order=order
        ).first(),
        "dispute_window_days": FAILURE_DISPUTE_WINDOW.days,
    }
    return render(request, "delivery/order_tracking.html", context)


@login_required
def confirm_failure(request, order_id):
    """Shopper confirms a failed delivery so the courier has proof (16)."""
    if request.method != "POST":
        return redirect("delivery:order_tracking", order_id=order_id)
    _, error = services.confirm_failure(
        order_id=order_id,
        user=request.user,
        note=request.POST.get("note", ""),
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(
            request, "Thanks — the courier can now report the failed delivery."
        )
    return redirect("delivery:order_tracking", order_id=order_id)


@login_required
def dispute_failure(request, order_id):
    """Shopper disputes a courier's failed-delivery report (16)."""
    if request.method != "POST":
        return redirect("delivery:order_tracking", order_id=order_id)
    _, error = services.dispute_failure(
        order_id=order_id,
        user=request.user,
        note=request.POST.get("note", ""),
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(
            request,
            "Dispute filed. This refusal won't count against cash on delivery "
            "until StoreHub staff decides.",
        )
    return redirect("delivery:order_tracking", order_id=order_id)


@staff_required
def decide_failure_dispute(request, failure_id):
    if request.method != "POST":
        return redirect("admin:delivery_deliveryfailure_changelist")
    failure, error = services.decide_failure_dispute(
        failure_id=failure_id,
        staff_user=request.user,
        ruling=request.POST.get("ruling", ""),
        response=request.POST.get("response", ""),
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(
            request, f"Dispute {failure.dispute_status}: customer and courier notified."
        )
    return redirect("delivery:failure_rates")


@staff_required
def failure_rates(request):
    """Staff dashboard: couriers with unusual failed-delivery rates (16) and
   pending customer disputes."""
    services.release_expired_claims()
    rows = services.courier_failure_rates()
    disputes = DeliveryFailure.objects.filter(dispute_status="disputed").select_related(
        "order", "customer", "courier"
    )
    return render(
        request,
        "delivery/failure_rates.html",
        {
            "rows": rows,
            "flagged_rows": [row for row in rows if row["unusual"]],
            "disputes": disputes,
            "min_missions": 3,
            "threshold_percent": 30,
        },
    )


@staff_required
def blocked_orders(request):
    """Staff alert listing every order blocked by a missing warehouse (27)."""
    blocked = services.blocked_orders_without_warehouse()
    return render(
        request,
        "delivery/blocked_orders.html",
        {
            "blocked": blocked,
            "alert": services.warehouse_blocked_alert_message(blocked),
        },
    )


@staff_required
def overdue_claims(request):
    """Staff dashboard: picked-up claims that passed their deadline (17)."""
    services.release_expired_claims()
    claims = (
        DeliveryClaim.objects.filter(
            status="picked_up", deadline__lte=timezone.now()
        )
        .select_related("mission", "mission__order", "courier")
        .order_by("deadline")
    )
    return render(request, "delivery/overdue_claims.html", {"claims": claims})


@staff_required
def reassign_claim(request, claim_id):
    """Staff reassigns an overdue picked-up parcel after confirming where it
    is (17)."""
    if request.method != "POST":
        return redirect("delivery:overdue_claims")
    courier_id = (request.POST.get("new_courier") or "").strip()
    new_courier = None
    if courier_id:
        from django.contrib.auth import get_user_model

        new_courier = get_user_model().objects.filter(pk=courier_id).first()
        if new_courier is None:
            messages.error(request, "That courier was not found.")
            return redirect("delivery:overdue_claims")
    _, error = services.reassign_picked_up_claim(
        claim_id=claim_id,
        staff_user=request.user,
        parcel_location=request.POST.get("parcel_location", ""),
        new_courier=new_courier,
    )
    if error:
        messages.error(request, error)
    else:
        messages.success(
            request, "Parcel location recorded and mission reassigned."
        )
    return redirect("delivery:overdue_claims")
