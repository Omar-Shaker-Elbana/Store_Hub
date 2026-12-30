import uuid
from datetime import timedelta

from django.db import migrations, models
from django.utils import timezone


def populate_tokens_and_expiry(apps, schema_editor):
    MembershipInvitation = apps.get_model("merchant_interface", "MembershipInvitation")
    now = timezone.now()
    for invitation in MembershipInvitation.objects.all():
        changed = False
        if not invitation.token:
            invitation.token = uuid.uuid4()
            changed = True
        if not invitation.expires_at:
            invitation.expires_at = (invitation.sent_at or now) + timedelta(days=7)
            changed = True
        if changed:
            invitation.save(update_fields=["token", "expires_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("merchant_interface", "0014_membershipchangerequest_owner_approved_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="membershipinvitation",
            name="expires_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="membershipinvitation",
            name="token",
            field=models.UUIDField(default=uuid.uuid4, editable=False, null=True),
        ),
        migrations.RunPython(populate_tokens_and_expiry, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="membershipinvitation",
            name="token",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
