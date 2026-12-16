from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from pyracast.epias import EpiasCredentialsError
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.operator_commands import active_plant, operator

from ...market_checks import (
    MarketBusyError,
    MarketSession,
    busy,
    enabled_connection,
    refuse,
    settlement_corrections,
)


class Command(BaseCommand):
    help = (
        "Measure how settlement readings changed between stored reads and re-read the three "
        "months the nightly collection no longer revisits; read-only, prints counts only."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)

    def handle(self, *args: Any, **options: Any) -> None:
        actor = operator(options["username"])
        plant = active_plant(options["plant_id"])
        connection = enabled_connection(plant)
        if connection.settlement_plant_id is None:
            raise refuse(f"Plant {plant.pk} has no settlement plant.")
        if not settlement_collection_eligible(connection):
            raise refuse(f"Plant {plant.pk} settlement collection is paused.")
        try:
            session = MarketSession(actor, plant, connection)
        except EpiasCredentialsError:
            raise refuse("Market credentials are not configured.") from None
        lines: list[str] = []
        try:
            completed = settlement_corrections(session, connection, lines)
        except MarketBusyError:
            self._write(lines)
            raise busy() from None
        self._write(lines)
        if not completed:
            raise CommandError("Not every re-read completed.", returncode=1)

    def _write(self, lines: list[str]) -> None:
        for line in lines:
            self.stdout.write(line)
