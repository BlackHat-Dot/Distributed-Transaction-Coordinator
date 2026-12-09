from django.core.management.base import BaseCommand, CommandError

from coordinator.ticket_views import issue_staff_gate_key


class Command(BaseCommand):
    help = "Issue a server-signed gate scanner key for a staff member."

    def add_arguments(self, parser):
        parser.add_argument("staff_name", type=str, help="Staff identifier (alphanumeric, '.', '_', '-').")

    def handle(self, *args, **options):
        try:
            key = issue_staff_gate_key(options["staff_name"])
        except Exception as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(key)
