from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    """Retired. The committee is managed in MLAI Chat, Admin → Users and teams.

    It used to force a hard-coded roster onto ``PointsAdmin``: it demoted
    admins to committee and deactivated anyone added in the app, wiping their
    teams. The roster, and the personal details it held, are gone from the
    repository.
    """

    help = "Retired: manage the committee in Admin → Users and teams."

    def add_arguments(self, parser):
        # Accepted so an old invocation gets the retirement message, not a usage error.
        parser.add_argument("--apply", action="store_true", default=False)

    def handle(self, *args, **options):
        raise CommandError("Retired: manage the committee in Admin → Users and teams.")
