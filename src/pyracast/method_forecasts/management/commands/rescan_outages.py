from django.core.exceptions import ValidationError
from django.core.management import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.method_forecasts.operator import operator
from pyracast.method_forecasts.outage_runtime import request_outage_rescan
from pyracast.plants.models import Plant


class Command(BaseCommand):
    help = "Check one plant's outage history again from its first day after a correction."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--reason", required=True)

    def handle(
        self, *args: object, username: str, plant_id: int, reason: str, **options: object
    ) -> None:
        actor = operator(username)
        try:
            first = request_outage_rescan(
                Platform(actor), plant_id, reason=reason, now=timezone.now()
            )
        except Plant.DoesNotExist as error:
            raise CommandError("No active approved plant matches that ID.") from error
        except ValidationError as error:
            raise CommandError(error.messages[0]) from error
        self.stdout.write(f"Queued outage history for plant {plant_id} from {first}.")
