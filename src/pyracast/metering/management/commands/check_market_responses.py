from datetime import date, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.epias import EpiasCredentialsError
from pyracast.operator_commands import active_plant, operator

from ...market_checks import (
    Line,
    MarketBusyError,
    MarketSession,
    Periods,
    busy,
    check_responses,
    enabled_connection,
    local_midnight,
    refuse,
    sign_in_first,
)


def _month(value: str) -> date:
    return datetime.strptime(value, "%Y-%m").date()


class Command(BaseCommand):
    help = (
        "Read a plant's market answers through the collection path and compare them with what "
        "is stored; read-only, prints counts only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--realtime-day", type=date.fromisoformat)
        parser.add_argument("--plan-day", type=date.fromisoformat)
        parser.add_argument("--settlement-month", type=_month)
        parser.add_argument(
            "--stored-before",
            type=date.fromisoformat,
            help="Compare only with what was stored before this market-zone day.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        actor = operator(options["username"])
        plant = active_plant(options["plant_id"])
        connection = enabled_connection(plant)
        try:
            session = MarketSession(actor, plant, connection)
        except EpiasCredentialsError:
            raise refuse("Market credentials are not configured.") from None
        stored_before = options["stored_before"]
        periods = Periods(
            options["realtime_day"],
            options["plan_day"],
            options["settlement_month"],
            None if stored_before is None else local_midnight(stored_before),
        )
        lines: list[Line] = []
        try:
            check_responses(session, plant, connection, periods, lines)
        except MarketBusyError:
            self._write(session, lines)
            raise busy() from None
        self._write(session, lines)
        if not all(line.passed for line in lines):
            raise CommandError(
                "Some market answers differ from what the collection reads.", returncode=1
            )

    def _write(self, session: MarketSession, lines: list[Line]) -> None:
        for line in sign_in_first(session, lines):
            self.stdout.write(line.text())
