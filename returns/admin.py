from django.contrib import admin

from .models import ReturnClaim, ReturnRequest


class ReturnClaimInline(admin.TabularInline):
    model = ReturnClaim
    extra = 0
    can_delete = False
    fields = ("claimant", "status", "claimed_at", "deadline", "finished_at", "fee_earned")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(ReturnRequest)
class ReturnRequestAdmin(admin.ModelAdmin):
    list_display = (
        "id", "order", "store", "customer", "product_name", "quantity",
        "status", "decision", "refund_amount", "created_at",
    )
    list_filter = ("status", "decision", "reason_code", "appeal_outcome", "store")
    search_fields = ("id", "order__id", "customer__email", "product_name")
    # Money and status are driven by the services; don't edit them by hand.
    readonly_fields = [
        f.name for f in ReturnRequest._meta.fields if f.name not in ("reason",)
    ]
    inlines = [ReturnClaimInline]

    def has_add_permission(self, request):
        return False


@admin.register(ReturnClaim)
class ReturnClaimAdmin(admin.ModelAdmin):
    list_display = (
        "id", "return_request", "claimant", "status", "claimed_at",
        "deadline", "items_checked", "fee_earned",
    )
    list_filter = ("status",)
    search_fields = ("claimant__email", "return_request__id")
