from django.core.management.base import BaseCommand
from django.db import transaction

from orders.models import Order
from payments import services


class Command(BaseCommand):
    help = "One-off repair for orders affected by the wallet bugs."

    @transaction.atomic
    def handle(self, *args, **options):
        # Delivered orders where the wallet amount was counted twice.
        platform = services._lock(services.platform_account())
        for order in Order.objects.filter(wallet_applied__gt=0, settlement__isnull=False):
            ref = f"checkout_wallet:{order.pk}"
            if services._already_paid(platform, "checkout_wallet_settled", ref):
                continue
            services._post(platform, -order.wallet_applied, "checkout_wallet_settled",
                           f"Repair: wallet payment used for order #{order.pk}",
                           order_id=order.pk, ref=ref)
            self.stdout.write(f"Order #{order.pk}: removed double count")

        # Failed deliveries where the shopper never got the wallet money back.
        for order in Order.objects.filter(wallet_applied__gt=0, status="Delivery Failed"):
            services.refund_wallet_applied(order)
            self.stdout.write(f"Order #{order.pk}: wallet refunded")
