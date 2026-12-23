from decimal import Decimal

from django.db import migrations, models

import payments.rates


def backfill_delivery_fee(apps, schema_editor):
    """Orders placed before the flat fee keep what they were quoted:
    $20 x (stores + 1) + $10, or what was actually collected if settled."""
    Order = apps.get_model("orders", "Order")
    OrderSettlement = apps.get_model("payments", "OrderSettlement")
    settled = dict(OrderSettlement.objects.values_list("order_id", "shipping_fee"))
    for order in Order.objects.filter(delivery_fee__isnull=True).iterator():
        fee = settled.get(order.pk)
        if fee is None:
            stores = order.store_orders.exclude(status="Cancelled").count()
            if not stores:
                continue
            fee = Decimal("20.00") * (stores + 1) + Decimal("10.00")
        order.delivery_fee = fee
        order.save(update_fields=["delivery_fee"])


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0014_alter_order_status_alter_storeorder_status"),
        ("payments", "0003_account_debt_alter_ledgerentry_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="order",
            name="delivery_fee",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        # Added with the old 1% so existing sales are stamped with it...
        migrations.AddField(
            model_name="storeorder",
            name="commission_rate",
            field=models.DecimalField(decimal_places=4, default=Decimal("0.01"), max_digits=5),
        ),
        # ...then new sales take today's rate.
        migrations.AlterField(
            model_name="storeorder",
            name="commission_rate",
            field=models.DecimalField(
                decimal_places=4, default=payments.rates.default_commission_rate, max_digits=5
            ),
        ),
        migrations.RunPython(backfill_delivery_fee, migrations.RunPython.noop),
    ]
