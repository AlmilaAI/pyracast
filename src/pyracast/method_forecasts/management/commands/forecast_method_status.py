from datetime import date, datetime
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.errors import DomainError, ErrorCode
from pyracast.operator_commands import active_plant, operator
from pyracast.orchestration.forecast_arrivals import arrivals
from pyracast.plants.models import MethodIssueOrigin, Plant

from ...assemble import canonical_json
from ...retrospective import requested_slots
from ...status import export_inputs, retrospective_lines, status


def _status_snapshot(plant: Plant, limit: int) -> dict[str, object]:
    with read_snapshot():
        return status(plant, limit)


class Command(BaseCommand):
    help = "Inspect forecast issues, replay inputs or calculate retrospective values in a trial."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--plant-id", required=True, type=int)
        parser.add_argument("--slots", type=int, default=5)
        parser.add_argument("--arrivals", action="store_true")
        parser.add_argument("--days", type=int)
        parser.add_argument("--export-inputs", type=datetime.fromisoformat)
        parser.add_argument("--origin", choices=("live", "shadow"))
        parser.add_argument("--retrospective", choices=("trial", "stored"))
        parser.add_argument("--from", dest="first_day", type=date.fromisoformat)
        parser.add_argument("--to", dest="last_day", type=date.fromisoformat)
        parser.add_argument("--time", action="append")

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        plant = active_plant(options["plant_id"])
        export = options["export_inputs"]
        if options["origin"] is not None and export is None:
            raise CommandError("--origin requires --export-inputs.", returncode=2)
        if options["days"] is not None and not options["arrivals"]:
            raise CommandError("--days requires --arrivals.", returncode=2)
        if options["arrivals"]:
            if export is not None or options["retrospective"] is not None:
                raise CommandError(
                    "--arrivals cannot be combined with --export-inputs or --retrospective.",
                    returncode=2,
                )
            if options["days"] is not None and not 1 <= options["days"] <= 92:
                raise CommandError("The number of days must be between 1 and 92.", returncode=2)
            with read_snapshot():
                result = arrivals(plant, options["days"] or 30, timezone.now())
            self.stdout.write(canonical_json(result))
            return
        if options["retrospective"] is not None:
            if export is not None:
                raise CommandError(
                    "--retrospective cannot be combined with --export-inputs.", returncode=2
                )
            self._retrospective(
                plant.pk,
                options["retrospective"],
                options["first_day"],
                options["last_day"],
                options["time"],
            )
            return
        if any(options[key] is not None for key in ("first_day", "last_day", "time")):
            raise CommandError("--from, --to and --time require --retrospective.", returncode=2)
        if export is not None:
            if export.utcoffset() is None:
                raise CommandError("The slot must include a UTC offset.", returncode=2)
            origin = MethodIssueOrigin(options["origin"] or "live")
            result = export_inputs(plant, export, origin=origin)
        else:
            limit = options["slots"]
            if limit < 1:
                raise CommandError("The number of slots must be positive.", returncode=2)
            result = _status_snapshot(plant, limit)
        self.stdout.write(canonical_json(result))

    def _retrospective(
        self,
        plant_id: int,
        mode: str,
        first: date | None,
        last: date | None,
        times: list[str] | None,
    ) -> None:
        if first is None or last is None:
            raise CommandError("--retrospective requires --from and --to.", returncode=2)
        now = timezone.now()
        stored = mode == "stored"
        with read_snapshot():
            plant = active_plant(plant_id)
            try:
                slots = requested_slots(
                    plant, first, last, None if times is None else tuple(times), now, stored=stored
                )
            except DomainError as error:
                if error.code == ErrorCode.DATE_OUT_OF_RANGE:
                    message = "The requested days are outside the retrospective period."
                elif error.field == "times":
                    message = "Choose the morning update time from the retrospective period."
                else:
                    message = "The requested range exceeds the retrospective unit limit."
                raise CommandError(message, returncode=2) from error
            for line in retrospective_lines(plant, slots, stored=stored, now=now):
                self.stdout.write(canonical_json(line))
