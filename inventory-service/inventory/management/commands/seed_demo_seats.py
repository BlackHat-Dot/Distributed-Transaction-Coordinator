from datetime import datetime
from decimal import Decimal
import zoneinfo
from django.core.management.base import BaseCommand
from inventory.models import Event, Seat


class Command(BaseCommand):
    # Describes this command in Django's manage.py help output.
    help = "Seeds demo event and seats for testing and development."

    def handle(self, *args, **options):
        # Reuses the existing event so rerunning the command does not create duplicate demo events.
        event = Event.objects.first()
        if not event:
            # Creates the sample event only when the database has no event yet.
            event = Event.objects.create(
                name='Coldplay: Music of the Spheres World Tour',
                venue='Grand Arena Stadium',
                starts_at=datetime(2026, 11, 15, 19, 30, tzinfo=zoneinfo.ZoneInfo("Asia/Kolkata")),
            )

            self.stdout.write(f"Created event: {event.name}")

        # Collects only missing coordinates before writing them in one database batch.
        seats_to_create = []
        for r, price in [('A', Decimal("750.00")), ('B', Decimal("500.00")), ('C', Decimal("350.00"))]:
            for num in range(1, 11):
                # Skips existing event/row/number coordinates so the seed command is safe to rerun.
                if not Seat.objects.filter(event=event, row=r, seat_number=str(num)).exists():
                    seats_to_create.append(
                        Seat(event=event, row=r, seat_number=str(num), price=price, status=Seat.Status.AVAILABLE)
                    )

        if seats_to_create:
            # Inserts all newly prepared seats together to reduce database round trips.
            Seat.objects.bulk_create(seats_to_create)
            self.stdout.write(self.style.SUCCESS(f"Created {len(seats_to_create)} demo seats."))
        else:
            self.stdout.write("Demo seats already exist.")
