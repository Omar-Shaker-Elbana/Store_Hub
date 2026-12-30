from datetime import date

from django.db import migrations


def backfill_terms(apps, schema_editor):
    Membership = apps.get_model("merchant_interface", "Membership")
    MembershipTerm = apps.get_model("merchant_interface", "MembershipTerm")
    for membership in Membership.objects.all():
        if MembershipTerm.objects.filter(membership=membership).exists():
            continue
        MembershipTerm.objects.create(
            membership=membership,
            role=membership.role,
            wage_type=membership.wage_type,
            wage=membership.wage,
            effective_from=membership.join_date or date.min,
            effective_to=None if membership.is_active else membership.end_date,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("merchant_interface", "0017_membership_terms"),
    ]

    operations = [
        migrations.RunPython(backfill_terms, migrations.RunPython.noop),
    ]
