from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin

from .models import Profile, UserSettings
from .services import delete_or_anonymize_user, has_financial_history

# Register your models here.

admin.site.register(Profile)
admin.site.register(UserSettings)

User = get_user_model()


class ProtectedUserAdmin(DjangoUserAdmin):
    """Users with financial history are deactivated/anonymised instead of
    deleted, so wallet balances and ledger rows are never lost (31)."""

    actions = ["delete_selected", "deactivate_and_anonymize_selected"]

    @admin.action(description="Deactivate and anonymise selected users")
    def deactivate_and_anonymize_selected(self, request, queryset):
        from .services import deactivate_and_anonymize_user

        count = 0
        for user in queryset:
            deactivate_and_anonymize_user(user)
            count += 1
        self.message_user(
            request, f"{count} user(s) deactivated and anonymised.", level=messages.INFO
        )

    def get_deleted_objects(self, objs, request):
        # Wallet Account.user is PROTECT on purpose (so ORM deletes can never
        # erase financial history). For the admin confirmation view, only
        # show/validate the users that will actually be hard-deleted; users
        # with financial history go through our anonymisation hook instead.
        hard_delete_qs = User.objects.filter(
            pk__in=[
                user.pk
                for user in objs
                if user.pk is not None and not has_financial_history(user)
            ]
        )
        return super().get_deleted_objects(hard_delete_qs, request)

    def delete_model(self, request, obj):
        deleted = delete_or_anonymize_user(obj)
        if not deleted:
            self.message_user(
                request,
                "This user has financial history and was deactivated and anonymised instead of deleted.",
                level=messages.WARNING,
            )

    def delete_queryset(self, request, queryset):
        deleted = 0
        anonymized = 0
        for user in queryset:
            if delete_or_anonymize_user(user):
                deleted += 1
            else:
                anonymized += 1
        parts = []
        if deleted:
            parts.append(f"{deleted} user(s) deleted")
        if anonymized:
            parts.append(
                f"{anonymized} user(s) with financial history deactivated and anonymised"
            )
        if parts:
            self.message_user(request, "; ".join(parts) + ".", level=messages.INFO)


try:
    admin.site.unregister(User)
except admin.sites.NotRegistered:
    pass
admin.site.register(User, ProtectedUserAdmin)
