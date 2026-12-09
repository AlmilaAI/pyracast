from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.operator_commands import active_plant, operator

from ...assemble import canonical_json
from ...outage_shadow import evaluate_outage_shadow


class Command(BaseCommand):
    help = "Evaluate a paired, read-only trial of outage-aware day-ahead meter history."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", type=int, required=True)
        parser.add_argument("--from", dest="first_day", type=date.fromisoformat, required=True)
        parser.add_argument("--to", dest="last_day", type=date.fromisoformat)

    def handle(self, *args: Any, **options: Any) -> None:
        with read_snapshot():
            operator(options["username"])
            plant = active_plant(options["plant_id"])
            first = options["first_day"]
            try:
                result = evaluate_outage_shadow(
                    plant, first, options["last_day"] or first, timezone.now()
                )
            except ValueError as error:
                raise CommandError(str(error), returncode=2) from error
        self.stdout.write(canonical_json(result))
