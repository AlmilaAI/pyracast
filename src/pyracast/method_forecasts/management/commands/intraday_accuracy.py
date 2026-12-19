import re
from dataclasses import asdict
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.operator_commands import active_plant, operator

from ...assemble import canonical_json
from ...intraday_reads import intraday_accuracy_report
from ...intraday_scores import report_text
from ...operator import require_market_zone, require_past_days, require_span

MAX_SPAN_DAYS = 92
MIN_LEAD_MINUTES = 60
_NEGATIVE_VALUE = re.compile(r"^-(?:\d+\.?|\d*\.\d+|inf|infinity|nan)$", re.IGNORECASE)


def _parse_tolerance(raw: str | None) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise CommandError(
            "--tolerance-percent must be a finite number between 0 and 100.", returncode=2
        ) from error
    if not value.is_finite() or value < Decimal("0") or value > Decimal("100"):
        raise CommandError(
            "--tolerance-percent must be a finite number between 0 and 100.", returncode=2
        )
    return value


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
        parser._negative_number_matcher = _NEGATIVE_VALUE

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        first, last = options["first_day"], options["last_day"]
        require_span(first, last, max_days=MAX_SPAN_DAYS)
        lead_minutes: int = options["lead_minutes"]
        if lead_minutes < MIN_LEAD_MINUTES:
            raise CommandError(f"--lead-minutes must be at least {MIN_LEAD_MINUTES}.", returncode=2)
        tolerance = _parse_tolerance(options["tolerance_percent"])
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
            canonical_json(asdict(report)) if options["json"] else report_text(report)
        )
