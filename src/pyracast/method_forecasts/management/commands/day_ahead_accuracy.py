from dataclasses import asdict
from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.operator_commands import active_plant, operator
from pyracast.plants.models import Plant
from pyracast.plants.production import plant_today, production_timezone

from ...as_issued_reads import as_issued_report
from ...as_issued_scores import report_text
from ...assemble import canonical_json

MAX_SPAN_DAYS = 92


def _refuse(message: str) -> CommandError:
    return CommandError(message, returncode=2)


def _require_market_zone(plant: Plant) -> None:
    if {plant.region.timezone, production_timezone(plant)} != {MARKET_ZONE.key}:
        raise _refuse(
            f"The day-ahead decision time is defined only for plants in {MARKET_ZONE.key}."
        )


class Command(BaseCommand):
    help = (
        "Score the day-ahead forecasts a plant had at its decision time against the meters "
        "and its plan; read-only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--from", dest="first_day", required=True, type=date.fromisoformat)
        parser.add_argument("--to", dest="last_day", required=True, type=date.fromisoformat)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        first, last = options["first_day"], options["last_day"]
        if first > last:
            raise _refuse("--from must not be after --to.")
        if (last - first).days + 1 > MAX_SPAN_DAYS:
            raise _refuse(f"The span must be between 1 and {MAX_SPAN_DAYS} days.")
        now = timezone.now()
        with read_snapshot():
            plant = active_plant(options["plant_id"])
            _require_market_zone(plant)
            if last >= plant_today(plant, now):
                raise _refuse("Choose days before today.")
            report = as_issued_report(plant, first, last, now)
        self.stdout.write(
            canonical_json(asdict(report)) if options["json"] else report_text(report)
        )
