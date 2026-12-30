from django.contrib import admin, messages

from . import services
from .models import (
    CustomerFailureConfirmation,
    DeliveryClaim,
    DeliveryContactAttempt,
    DeliveryFailure,
    DeliveryMission,
    StorePickupLocation,
)


@admin.register(StorePickupLocation)
class StorePickupLocationAdmin(admin.ModelAdmin):
    list_display = ("store", "address", "phone")
    search_fields = ("store__name", "address")


class DeliveryClaimInline(admin.TabularInline):
    model = DeliveryClaim
    extra = 0
    can_delete = False
    fields = ("courier", "status", "claimed_at", "deadline", "picked_up_at", "finished_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(DeliveryMission)
class DeliveryMissionAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "status", "order", "store_order", "return_request", "fee", "cod_amount", "created_at")
    list_filter = ("kind", "status")
    search_fields = ("order__id",)
    inlines = [DeliveryClaimInline]
    # Issue 19: the shopper's phone is only visible to the courier who holds
    # the mission, never in staff/admin screens.
    exclude = ("customer_phone",)


@admin.action(description="Return selected claims to the work pool")
def return_to_pool(modeladmin, request, queryset):
    released = 0
    for claim_id in queryset.values_list("id", flat=True):
        claim, _ = services.force_release_claim(claim_id=claim_id, staff_user=request.user)
        released += 1 if claim else 0
    modeladmin.message_user(request, f"{released} claim(s) returned to the pool.", messages.SUCCESS)


@admin.register(DeliveryClaim)
class DeliveryClaimAdmin(admin.ModelAdmin):
    list_display = (
        "id", "mission", "courier", "status", "claimed_at", "deadline",
        "picked_up_at", "flagged_overdue_at", "fee_earned",
    )
    list_filter = ("status", "mission__kind")
    search_fields = ("courier__email", "courier__username", "mission__order__id")
    actions = [return_to_pool]


@admin.action(description="Don't count these refusals against the customer")
def forgive(modeladmin, request, queryset):
    count = queryset.update(forgiven=True)
    modeladmin.message_user(request, f"{count} failure(s) forgiven.", messages.SUCCESS)


@admin.register(DeliveryFailure)
class DeliveryFailureAdmin(admin.ModelAdmin):
    list_display = (
        "order", "customer", "courier", "reason", "evidence",
        "dispute_status", "forgiven", "created_at",
    )
    list_filter = ("reason", "evidence", "dispute_status", "forgiven")
    search_fields = ("order__id", "customer__email", "customer__username")
    readonly_fields = (
        "order", "customer", "courier", "reason", "evidence", "note",
        "forgiven", "dispute_status", "dispute_note", "dispute_decided_by",
        "dispute_decided_at", "dispute_response", "created_at",
    )
    actions = [forgive]

    def has_add_permission(self, request):
        return False


@admin.register(DeliveryContactAttempt)
class DeliveryContactAttemptAdmin(admin.ModelAdmin):
    list_display = ("claim", "courier", "method", "note", "created_at")
    list_filter = ("method",)
    readonly_fields = ("claim", "failure", "courier", "method", "note", "created_at")

    def has_add_permission(self, request):
        return False


@admin.register(CustomerFailureConfirmation)
class CustomerFailureConfirmationAdmin(admin.ModelAdmin):
    list_display = ("order", "customer", "note", "created_at")
    readonly_fields = ("order", "customer", "note", "created_at")

    def has_add_permission(self, request):
        return False
