import json
from dataclasses import asdict
from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.epias import TIMEZONE
from pyracast.metering.market_coverage import FIRST_MONTH, market_coverage


def _month(value: str) -> date:
    try:
        month = date.fromisoformat(f"{value}-01")
        if month.strftime("%Y-%m") == value:
            return month
    except ValueError:
        pass
    raise CommandError("Specify each month as YYYY-MM.")


class Command(BaseCommand):
    help = (
        "Report stored market hours by Istanbul month. Expected hours cover the entire month. "
        "Missing days include only finished days with fewer than 24 complete hours."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--from-month", default=FIRST_MONTH.strftime("%Y-%m"))
        parser.add_argument("--to-month", help="Last month, inclusive (default: current month).")
        parser.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        today = timezone.now().astimezone(TIMEZONE).date()
        first = _month(options["from_month"])
        last = today.replace(day=1) if options["to_month"] is None else _month(options["to_month"])
        try:
            reports = market_coverage(first, last, today=today)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        rows = [asdict(report) for report in reports]
        for row in rows:
            if row["last_observed_at"] is not None:
                row["last_observed_at"] = row["last_observed_at"].isoformat()
        if options["json"]:
            self.stdout.write(json.dumps(rows))
            return

        self.stdout.write("\t".join(rows[0]))
        for row in rows:
            row["missing_days"] = ",".join(row["missing_days"]) or "-"
            self.stdout.write(
                "\t".join(str(value) if value is not None else "-" for value in row.values())
            )
