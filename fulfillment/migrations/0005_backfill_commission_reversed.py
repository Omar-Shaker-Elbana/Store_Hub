from django.db import migrations
from django.db.models import Sum


def backfill(apps, schema_editor):
    """Record what earlier returns already took back, so it isn't taken twice."""
    OrderClaim = apps.get_model("fulfillment", "OrderClaim")
    LedgerEntry = apps.get_model("payments", "LedgerEntry")
    for claim in OrderClaim.objects.filter(status="finished").iterator():
        taken = LedgerEntry.objects.filter(
            kind="commission_reversal",
            account__user_id=claim.claimant_id,
            ref__startswith="return:",
            ref__endswith=f":claim:{claim.pk}",
        ).aggregate(total=Sum("amount"))["total"]
        if taken:
            claim.commission_reversed = -taken
            claim.save(update_fields=["commission_reversed"])


class Migration(migrations.Migration):
    dependencies = [
        ("fulfillment", "0004_commission_reversal_tracking"),
        ("payments", "0010_alter_ledgerentry_kind"),
    ]

    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
