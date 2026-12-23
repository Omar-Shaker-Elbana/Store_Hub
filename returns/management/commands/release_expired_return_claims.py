from django.core.management.base import BaseCommand

from returns import services


class Command(BaseCommand):
    help = (
        "Put every return-inspection claim past its 24h deadline back in its "
        "store's pool. Optional: the views do this on their own when opened."
    )

    def handle(self, *args, **options):
        released = services.release_expired_claims()
        self.stdout.write(self.style.SUCCESS(f"Released {released} expired claim(s)."))
