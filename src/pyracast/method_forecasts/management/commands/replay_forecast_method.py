from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.forecast_method.candidates import replayable_versions
from pyracast.operator_commands import active_plant, operator
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.layout import plant_version

from ...assemble import canonical_json
from ...operator import require_market_zone, require_past_days, require_span
from ...replay_reads import ReplayArms, replay_report
from ...replay_text import report_text

MAX_SPAN_DAYS = 31


def _refuse(message: str) -> CommandError:
    return CommandError(message, returncode=2)


def _arms(candidate: str | None, records_known_at: datetime | None, now: datetime) -> ReplayArms:
    if candidate is None and records_known_at is None:
        raise _refuse("Give --candidate or --records-known-at: the replay compares two arms.")
    if records_known_at is not None:
        if records_known_at.utcoffset() is None:
            raise _refuse("--records-known-at must carry a UTC offset.")
        if records_known_at > now:
            raise _refuse("--records-known-at must not be after the read time.")
    return ReplayArms(candidate, records_known_at)


class Command(BaseCommand):
    help = (
        "Replay past target days on the inputs each slot had received, compare two method "
        "versions or record sets, and score both as issued; read-only. A day with a counted "
        "issue replays that issue's recorded inputs; every other day is a stand-in prepared "
        "from what is stored now."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--from", dest="first_day", required=True, type=date.fromisoformat)
        parser.add_argument("--to", dest="last_day", required=True, type=date.fromisoformat)
        parser.add_argument("--candidate", choices=sorted(replayable_versions()))
        parser.add_argument("--records-known-at", type=datetime.fromisoformat)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        first, last = options["first_day"], options["last_day"]
        require_span(first, last, max_days=MAX_SPAN_DAYS)
        now = timezone.now()
        arms = _arms(options["candidate"], options["records_known_at"], now)
        with read_snapshot():
            plant = active_plant(options["plant_id"])
            require_market_zone(plant)
            require_past_days(last, plant, now)
            if arms.records_known_at is None and arms.candidate is not None:
                capacity = latest_capacity(plant.pk, as_of=now)
                if capacity is not None and arms.candidate == plant_version(
                    capacity_rows(capacity)
                ):
                    raise _refuse(
                        "Give --candidate or --records-known-at: the replay compares two arms."
                    )
            report = replay_report(plant, first, last, now, arms)
        self.stdout.write(
            canonical_json(asdict(report)) if options["json"] else report_text(report)
        )
        if report.replay_check.mismatches:
            raise CommandError(
                "Recorded issues did not replay to equal inputs and output.", returncode=1
            )
