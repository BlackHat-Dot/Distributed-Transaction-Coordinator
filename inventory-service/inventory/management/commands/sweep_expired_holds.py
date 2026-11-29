from django.core.management.base import BaseCommand
from inventory.views import reclaim_expired_holds


class Command(BaseCommand):
    # Describes the task in Django's manage.py help output.
    help = "Sweeps expired and abandoned seat holds and marks them as AVAILABLE in PostgreSQL."

    def handle(self, *args, **options):
        from inventory.middleware import set_correlation_id
        # Tags logs from this management command as background-worker activity.
        set_correlation_id("bgworker")

        # Uses the shared reclamation routine so scheduled sweeps follow the same locking and audit rules as service operations.
        reclaimed, released = reclaim_expired_holds()

        # Avoids a success message with misleading counts when no expired holds were found.
        if not reclaimed:
            self.stdout.write("No expired holds found.")
            return

        # Reports both reclaimed seats and their corresponding released reservation journal rows.
        self.stdout.write(
            self.style.SUCCESS(
                f"Swept {reclaimed} expired seat hold(s), released {released} reservation(s)."
            )
        )
