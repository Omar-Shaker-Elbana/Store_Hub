from django import forms
from django.db.models import Sum

from delivery.models import StorePickupLocation

from .models import (Membership, MembershipInvitation, Store,
                     SuggestedNiche)


class StoreForm(forms.ModelForm):
    """Store details plus the merchant's courier pickup address/phone.

    `Store` has no address field of its own: the pickup point lives in
    `delivery.StorePickupLocation`, so this form reads and writes it alongside
    the store fields.
    """

    pickup_address = forms.CharField(
        max_length=255,
        required=False,
        label="Pickup address",
        help_text="Where couriers collect your orders to take to the warehouse.",
    )
    pickup_phone = forms.CharField(
        max_length=32,
        required=False,
        label="Pickup phone",
        help_text="A number couriers can call when collecting your orders.",
    )
    pickup_notes = forms.CharField(
        max_length=255,
        required=False,
        label="Pickup notes",
        help_text="Optional directions for couriers (e.g. back entrance).",
    )

    max_staff_salary = forms.DecimalField(
        max_digits=10,
        decimal_places=2,
        min_value=0,
        required=False,
        label="Maximum staff salary ($)",
        help_text="Managers cannot offer a salary above this without owner approval.",
    )
    max_staff_commission = forms.DecimalField(
        max_digits=5,
        decimal_places=2,
        min_value=0,
        max_value=100,
        required=False,
        label="Maximum staff commission (%)",
        help_text="Managers cannot offer a higher per-order commission without owner approval.",
    )

    class Meta:
        model = Store
        fields = [
            "name",
            "description",
            "niche",
            "main_picture",
            "cover_picture",
            "nationality",
            "max_staff_salary",
            "max_staff_commission",
        ]

    def __init__(self, *args, require_name=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["niche"].empty_label = "Select a niche"
        location = (
            StorePickupLocation.objects.filter(store_id=self.instance.pk).first()
            if self.instance and self.instance.pk
            else None
        )
        if location and not self.is_bound:
            self.initial.update(
                pickup_address=location.address,
                pickup_phone=location.phone,
                pickup_notes=location.notes,
            )
        if require_name:
            self.fields["name"].required = True
            self.fields["pickup_address"].required = True
            self.fields["pickup_phone"].required = True

    def clean_pickup_address(self):
        return (self.cleaned_data.get("pickup_address") or "").strip()

    def clean_pickup_phone(self):
        return (self.cleaned_data.get("pickup_phone") or "").strip()

    def clean_max_staff_salary(self):
        value = self.cleaned_data.get("max_staff_salary")
        return value if value is not None else Store._meta.get_field("max_staff_salary").default

    def clean_max_staff_commission(self):
        value = self.cleaned_data.get("max_staff_commission")
        return (
            value
            if value is not None
            else Store._meta.get_field("max_staff_commission").default
        )

    def save(self, commit=True):
        store = super().save(commit=commit)
        if commit and any(
            self.add_prefix(field) in self.data
            for field in ("pickup_address", "pickup_phone", "pickup_notes")
        ):
            address = self.cleaned_data.get("pickup_address") or ""
            if address:
                location, _ = StorePickupLocation.objects.get_or_create(
                    store=store, defaults={"address": address}
                )
                location.address = address
                location.phone = self.cleaned_data.get("pickup_phone") or ""
                location.notes = self.cleaned_data.get("pickup_notes") or ""
                location.save()
            else:
                StorePickupLocation.objects.filter(store=store).delete()
        return store


class MembershipInvitationForm(forms.ModelForm):
    class Meta:
        model = MembershipInvitation
        fields = ["invitee_email", "role", "wage_type", "wage"]

    def __init__(self, *args, inviter_membership=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["invitee_email"].required = True
        # Passed in from the view so an owner invitation can be checked
        # against how much profit share the inviter currently has to give.
        self.inviter_membership = inviter_membership

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get("role")
        wage_type = cleaned_data.get("wage_type")
        wage = cleaned_data.get("wage")

        if role == "owner":
            # Owners are always paid in profit percentage, regardless of
            # what was submitted in the wage_type field.
            cleaned_data["wage_type"] = "percentage"
            if wage is None or wage <= 0:
                self.add_error(
                    "wage", "Enter the profit percentage you want to give."
                )
            elif self.inviter_membership is not None:
                available = self.inviter_membership.wage or 0
                if wage > available:
                    self.add_error(
                        "wage",
                        f"You only own {available}% of this store's profit — "
                        "you can't give away more than that.",
                    )
        elif wage_type == "percentage" and (wage is None or wage > 100):
            self.add_error("wage", "Percentage wage must be between 0 and 100.")

        # Managers may only propose pay within the owner-set ceilings; they
        # also need an owner's approval in the view.
        if (
            self.inviter_membership is not None
            and self.inviter_membership.role == "manager"
            and wage is not None
            and role != "owner"
        ):
            store = self.inviter_membership.store
            if wage_type == "salary" and wage > store.max_staff_salary:
                self.add_error(
                    "wage",
                    f"Salary cannot exceed the owner's limit of "
                    f"${store.max_staff_salary:.2f}. Ask an owner to raise the "
                    "limit or approve a higher salary.",
                )
            elif (
                wage_type == "percentage"
                and wage > store.max_staff_commission
            ):
                self.add_error(
                    "wage",
                    f"Commission cannot exceed the owner's limit of "
                    f"{store.max_staff_commission}%. Ask an owner to approve "
                    "a higher commission.",
                )

        return cleaned_data


class MembershipForm(forms.ModelForm):
    class Meta:
        model = Membership
        fields = ["role", "wage_type", "wage"]

    def __init__(
        self, *args, target_membership=None, requester_membership=None, **kwargs
    ):
        super().__init__(*args, **kwargs)
        # The membership whose role/wage this form is proposing to change —
        # passed explicitly since this form isn't bound to `instance` when
        # used to build a MembershipChangeRequest.
        self.target_membership = target_membership
        # The membership of whoever is submitting this form. Any increase
        # to the target's owner percentage is funded out of this person's
        # own share, not conjured from nowhere.
        self.requester_membership = requester_membership

    def clean(self):
        cleaned_data = super().clean()
        role = cleaned_data.get("role")
        wage_type = cleaned_data.get("wage_type")
        wage = cleaned_data.get("wage")

        if role == "owner":
            # Owners are always paid in profit percentage.
            cleaned_data["wage_type"] = "percentage"
            if wage is None or wage <= 0:
                self.add_error("wage", "Enter the profit percentage for this owner.")
            else:
                current_wage = (
                    (self.target_membership.wage or 0)
                    if self.target_membership
                    and self.target_membership.role == "owner"
                    else 0
                )
                requester_wage = (
                    (self.requester_membership.wage or 0)
                    if self.requester_membership
                    else 0
                )
                increase = wage - current_wage
                if increase > 0 and increase > requester_wage:
                    self.add_error(
                        "wage",
                        f"You only have {requester_wage}% available to give — "
                        f"that's {increase - requester_wage}% short of what "
                        "this would require.",
                    )

                if self.target_membership is not None:
                    # Exclude both the target AND the requester's own
                    # membership — their combined share is a pool that can
                    # be freely reallocated between the two of them. Only
                    # every OTHER owner's share is a fixed floor.
                    exclude_pks = [self.target_membership.pk]
                    if self.requester_membership is not None:
                        exclude_pks.append(self.requester_membership.pk)
                    other_owned = (
                        Membership.objects.filter(
                            store=self.target_membership.store, role="owner", is_active=True
                        )
                        .exclude(pk__in=exclude_pks)
                        .aggregate(total=Sum("wage"))["total"]
                        or 0
                    )
                    if other_owned + wage > 100:
                        self.add_error(
                            "wage",
                            f"Other owners hold {other_owned}% of this "
                            f"store — {wage}% would push the total over 100%.",
                        )
        elif wage_type == "percentage" and (wage is None or wage > 100):
            self.add_error("wage", "Percentage wage must be between 0 and 100.")

        # A manager's proposed raise/promotion stays inside owner-set pay
        # limits and still requires an owner's approval to take effect.
        if (
            self.requester_membership is not None
            and self.requester_membership.role == "manager"
            and wage is not None
            and role != "owner"
        ):
            store = self.requester_membership.store
            if wage_type == "salary" and wage > store.max_staff_salary:
                self.add_error(
                    "wage",
                    f"Salary cannot exceed the owner's limit of "
                    f"${store.max_staff_salary:.2f}. Ask an owner to approve a "
                    "higher salary.",
                )
            elif wage_type == "percentage" and wage > store.max_staff_commission:
                self.add_error(
                    "wage",
                    f"Commission cannot exceed the owner's limit of "
                    f"{store.max_staff_commission}%. Ask an owner to approve "
                    "a higher commission.",
                )

        return cleaned_data


class SuggestNicheForm(forms.ModelForm):
    class Meta:
        model = SuggestedNiche
        fields = ["name"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["name"].required = True

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Please enter a niche name.")
        return name
