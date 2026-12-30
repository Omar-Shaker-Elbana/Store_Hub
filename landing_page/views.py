from django.shortcuts import redirect, render

from payments.rates import PLATFORM_FEE_RATE, percent


def home(request):
    if request.user.is_authenticated:
        return redirect("shopper_interface:home")
    return render(
        request, "landing/index.html", {"commission_percent": percent(PLATFORM_FEE_RATE)}
    )
