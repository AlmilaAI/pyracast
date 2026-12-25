from django.core.management import BaseCommand, CommandParser
from django.utils import timezone

from pyracast.orchestration.restore_hold import describe_hold, hold_after_restore


class Command(BaseCommand):
    help = (
        "Hold mail and scheduled work in a restored database and end every session. The restore "
        "helper runs it before any process starts."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--archive", required=True)

    def handle(self, *args: object, archive: str, **options: object) -> None:
        held = hold_after_restore(archive, timezone.now())
        if held.inherited:
            self.stdout.write("The archive already held a hold; it stands with a new recovery id.")
        self.stdout.write("\n".join(describe_hold(held.hold)))
        if held.turned_on:
            self.stdout.write("Plants whose forecasts were off and are on again (id, name):")
            for region in held.turned_on:
                self.stdout.write(f"  {region.pk} {region.tenant.name}: {region.name}")
