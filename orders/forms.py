from django import forms
from django.core.exceptions import ValidationError

from users.models import normalize_phone

from .models import Order, StoreOrder

class OrderForm(forms.ModelForm):
    """Enforces real requiredness at checkout even though the Order model
    fields are nullable for testing purposes."""

    shipping_address = forms.CharField(max_length=255, required=True)
    customer_phone = forms.CharField(max_length=20, required=True)
    payment_type = forms.ChoiceField(
        choices=Order.PAYMENT_CHOICES,
        required=True,
        widget=forms.RadioSelect,
    )
    use_wallet = forms.BooleanField(required=False, label="Apply my wallet balance")

    class Meta:
        model = Order
        fields = ["shipping_address", "customer_phone", "payment_type"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer_phone"].widget.attrs.update(
            {"placeholder": "01xxxxxxxxx", "autocomplete": "tel"}
        )
        if not self.is_bound and not self.initial.get("customer_phone"):
            user = getattr(self.instance, "user", None)
            profile = getattr(user, "profile", None)
            if profile and profile.phone:
                self.initial["customer_phone"] = profile.phone

    def clean_shipping_address(self):
        address = (self.cleaned_data.get("shipping_address") or "").strip()
        if not address:
            raise ValidationError("Shipping address is required.")
        return address

    def clean_customer_phone(self):
        return normalize_phone(self.cleaned_data.get("customer_phone"))


class StoreOrderStatusForm(forms.ModelForm):
    """For merchant_interface: transition ONE store's slice of an order.
    This is what bug #7 (unreachable reviews) and merchant order management
    both need — nothing in the current codebase moves an order past
    Pending, so this is the missing status-update path."""

    class Meta:
        model = StoreOrder
        fields = ["status"]

    def clean_status(self):
        status = self.cleaned_data.get("status")
        current = self.instance.status
        allowed_next = {
            "Pending": {"Processing", "Cancelled"},
            "Processing": {"Shipped", "Cancelled"},
            # Past Shipped the delivery app owns the status (pickup ->
            # warehouse -> out for delivery -> delivered); merchants can't
            # skip ahead.
            "Shipped": set(),
            "At Warehouse": set(),
            "Out for Delivery": set(),
            "Delivered": set(),
            "Cancelled": set(),
            "Delivery Failed": set(),
            "Returned to Store": set(),
        }
        if (
            current
            and status
            and status != current
            and status not in allowed_next.get(current, set())
        ):
            raise ValidationError(f"Cannot move status from '{current}' to '{status}'.")
        return status
