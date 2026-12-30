"""Issue 25: legacy products with a blank/null/zero selling price cannot satisfy
the new required positive price, so hide them from sale and give them a valid
placeholder price before the schema tightens."""

from decimal import Decimal

from django.db import migrations, models


def fix_blank_prices(apps, schema_editor):
    Product = apps.get_model("products", "Product")
    Product.objects.filter(
        models.Q(selling_price__isnull=True) | models.Q(selling_price__lte=0)
    ).update(selling_price=Decimal("0.01"), is_active=False)


class Migration(migrations.Migration):
    dependencies = [
        ("products", "0008_remove_category_unique_category_per_parent_and_more"),
    ]

    operations = [
        migrations.RunPython(fix_blank_prices, migrations.RunPython.noop),
    ]
