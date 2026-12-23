from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.operator_commands import active_plant, operator

from ...as_issued_scores import report_fields
from ...assemble import canonical_json
from ...intraday_reads import intraday_accuracy_report
from ...intraday_scores import report_text
from ...operator import require_market_zone, require_past_days, require_span, tolerance_percent

MAX_SPAN_DAYS = 92
MIN_LEAD_MINUTES = 60


class Command(BaseCommand):
    help = (
        "Score committed shadow issues paired against morning issues on common post-lead "
        "hours; read-only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--from", dest="first_day", required=True, type=date.fromisoformat)
        parser.add_argument("--to", dest="last_day", required=True, type=date.fromisoformat)
        parser.add_argument("--lead-minutes", type=int, default=MIN_LEAD_MINUTES)
        parser.add_argument("--tolerance-percent", type=str, default=None)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        first, last = options["first_day"], options["last_day"]
        require_span(first, last, max_days=MAX_SPAN_DAYS)
        lead_minutes: int = options["lead_minutes"]
        if lead_minutes < MIN_LEAD_MINUTES:
            raise CommandError(f"--lead-minutes must be at least {MIN_LEAD_MINUTES}.", returncode=2)
        raw_tolerance: str | None = options["tolerance_percent"]
        tolerance = None if raw_tolerance is None else tolerance_percent(raw_tolerance)
        now = timezone.now()
        with read_snapshot():
            plant = active_plant(options["plant_id"])
            require_market_zone(plant)
            require_past_days(last, plant, now)
            report = intraday_accuracy_report(
                plant,
                first,
                last,
                now,
                lead_minutes=lead_minutes,
                tolerance_percent=tolerance,
            )
        self.stdout.write(
            canonical_json(report_fields(report)) if options["json"] else report_text(report)
        )
