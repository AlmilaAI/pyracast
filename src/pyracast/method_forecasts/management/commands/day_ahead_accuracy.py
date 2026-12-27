from dataclasses import asdict
from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.operator_commands import active_plant, operator

from ...as_issued_reads import as_issued_report
from ...as_issued_scores import report_text
from ...assemble import canonical_json
from ...operator import require_market_zone, require_past_days, require_span

MAX_SPAN_DAYS = 92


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
        require_span(first, last, max_days=MAX_SPAN_DAYS)
        now = timezone.now()
        try:
            with read_snapshot():
                plant = active_plant(options["plant_id"])
                require_market_zone(plant)
                require_past_days(last, plant, now)
                report = as_issued_report(plant, first, last, now)
        except LookupError as error:
            raise CommandError(str(error), returncode=2) from None
        self.stdout.write(
            canonical_json(asdict(report)) if options["json"] else report_text(report)
        )
