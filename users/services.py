"""Account lifecycle helpers (31): users with financial history are never
deleted — they are deactivated and their personal details anonymised, while
their wallet and append-only ledger rows stay intact."""

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models.deletion import ProtectedError

User = get_user_model()


def has_financial_history(user):
    """True when deleting `user` would erase or break money records."""
    from orders.models import Order
    from payments.models import (
        Account,
        CourierCash,
        CourierCashEntry,
        CourierRemittance,
    )
    from returns.models import ReturnRequest

    if Account.objects.filter(user=user).exists():
        return True
    if CourierCash.objects.filter(courier=user).exists():
        return True
    if CourierCashEntry.objects.filter(courier=user).exists():
        return True
    if CourierRemittance.objects.filter(courier=user).exists():
        return True
    if Order.objects.filter(user=user).exists():
        return True
    if ReturnRequest.objects.filter(customer=user).exists():
        return True
    return False


@transaction.atomic
def deactivate_and_anonymize_user(user):
    """Deactivate `user`, scrub identifying fields, and keep financial rows.

    Wallet `Account` and `LedgerEntry` rows keep their foreign keys to this
    user, so balances and history stay intact while personal data is removed.
    """
    from merchant_interface.models import Membership

    locked = User.objects.select_for_update().get(pk=user.pk)
    locked.username = f"deactivated-user-{locked.pk}"
    locked.email = f"deactivated-{locked.pk}@users.invalid"
    locked.first_name = ""
    locked.last_name = ""
    locked.is_active = False
    locked.is_staff = False
    locked.is_superuser = False
    locked.set_unusable_password()
    locked.save(
        update_fields=[
            "username",
            "email",
            "first_name",
            "last_name",
            "is_active",
            "is_staff",
            "is_superuser",
            "password",
        ]
    )

    profile = getattr(locked, "profile", None)
    if profile is not None:
        profile.phone = None
        profile.address1 = None
        profile.address2 = None
        profile.address3 = None
        profile.country = None
        profile.birthday = None
        profile.gender = None
        profile.picture = None
        profile.is_merchant = False
        profile.is_delivery_person = False
        profile.is_warehouse_staff = False
        profile.save(
            update_fields=[
                "phone",
                "address1",
                "address2",
                "address3",
                "country",
                "birthday",
                "gender",
                "picture",
                "is_merchant",
                "is_delivery_person",
                "is_warehouse_staff",
            ]
        )

    Membership.objects.filter(user=locked).update(is_active=False)

    # Remove allauth login email records and social tokens so personal data
    # isn't retained and the original email can be registered again.
    from allauth.account.models import EmailAddress
    from allauth.socialaccount.models import SocialAccount

    EmailAddress.objects.filter(user=locked).delete()
    SocialAccount.objects.filter(user=locked).delete()
    return locked


def delete_or_anonymize_user(user):
    """Hard-delete a user with no financial footprint; otherwise deactivate
    and anonymise them. Returns True if hard-deleted, False if anonymised."""
    if has_financial_history(user):
        deactivate_and_anonymize_user(user)
        return False
    try:
        with transaction.atomic():
            user.delete()
    except ProtectedError:
        # Another protected financial relation blocked the hard delete.
        deactivate_and_anonymize_user(user)
        return False
    return True
