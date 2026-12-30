from functools import wraps

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.shortcuts import redirect, render
from django.utils import timezone

from returns.models import ReturnRequest

from . import services
from .models import OrderSettlement, PayrollRun


def superuser_required(view):
    """Website staff only. Anonymous visitors are sent to log in; anyone
    else who is not a superuser gets a 403."""

    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


def _profile_flag(user, flag):
    profile = getattr(user, "profile", None)
    return bool(profile and getattr(profile, flag, False))


@login_required
def wallet(request):
    """Every member's wallet: available balance, what they have earned and
    withdrawn, a withdraw form, and the full money history.

    Read-only with respect to payroll (30): salaries/profit shares are paid by
    the scheduled `run_payroll` job, never as a side effect of a GET request.
    """
    account = services.user_account(request.user)
    totals = services.wallet_totals(account)
    entries = account.entries.select_related("order", "store")
    page = Paginator(entries, 20).get_page(request.GET.get("page"))

    context = {
        "account": account,
        "totals": totals,
        "page_obj": page,
        "is_courier": _profile_flag(request.user, "is_delivery_person"),
        "is_warehouse": _profile_flag(request.user, "is_warehouse_staff"),
        "cash": services.courier_cash(request.user),
        "available_to_withdraw": services.available_to_withdraw(request.user),
        "cash_limit": services.courier_cash_limit(),
    }
    return render(request, "payments/wallet.html", context)


@login_required
def withdraw(request):
    if request.method != "POST":
        return redirect("payments:wallet")
    try:
        entry = services.withdraw(request.user, request.POST.get("amount", ""))
    except services.WalletError as error:
        messages.error(request, str(error))
    else:
        messages.success(request, f"Withdrew ${-entry.amount:.2f} from your wallet.")
    return redirect("payments:wallet")


@superuser_required
def platform(request):
    """The website's own account: the commission it earns, the delivery
    fees, what it pays couriers and warehouse workers, and its balance.

    Read-only (30): payroll is run by the scheduled `run_payroll` job.
    """
    summary = services.platform_summary()
    month_start = summary["month_start"]
    context = {
        "summary": summary,
        "settlements": OrderSettlement.objects.select_related("order", "order__user")[:25],
        "entries": summary["account"].entries.select_related("order", "store")[:30],
        "warehouse_month": services.warehouse_worker_payouts(since=month_start),
        "warehouse_total": services.warehouse_worker_payouts(),
        "recent_payrolls": PayrollRun.objects.select_related("store")[:10],
        "now": timezone.now(),
        "pending_appeals": ReturnRequest.objects.filter(
            appealed_at__isnull=False, appeal_outcome=""
        ).count(),
    }
    return render(request, "payments/platform.html", context)


@superuser_required
def courier_cash(request):
    """Platform page: how much shopper cash each courier holds, and remittances."""
    if request.method == "POST":
        try:
            courier = get_user_model().objects.get(pk=request.POST.get("courier_id"))
            remittance = services.record_remittance(
                courier,
                request.POST.get("amount", ""),
                note=request.POST.get("note", ""),
                recorded_by=request.user,
            )
        except (get_user_model().DoesNotExist, ValueError, TypeError):
            messages.error(request, "Choose a courier to record a remittance for.")
        except services.WalletError as error:
            messages.error(request, str(error))
        else:
            messages.success(
                request,
                f"Recorded ${remittance.amount:.2f} remitted by {remittance.courier}.",
            )
        return redirect("payments:courier_cash")
    context = services.courier_cash_summary()
    context["pending_appeals"] = ReturnRequest.objects.filter(
        appealed_at__isnull=False, appeal_outcome=""
    ).count()
    return render(request, "payments/courier_cash.html", context)


@superuser_required
def run_payroll_now(request):
    if request.method != "POST":
        return redirect("payments:platform")
    ran = services.run_payroll_now()
    if ran:
        messages.success(request, f"Payroll paid for {ran} store(s) for the current month.")
    else:
        messages.info(
            request,
            "Nothing paid: each store's current month is already paid or still "
            "waiting for held earnings to clear.",
        )
    return redirect("payments:platform")
