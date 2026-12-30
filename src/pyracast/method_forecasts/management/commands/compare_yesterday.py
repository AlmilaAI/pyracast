from dataclasses import asdict
from datetime import date
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from pyracast.db import read_snapshot
from pyracast.operator_commands import operator
from pyracast.plants.models import Plant

from ...assemble import canonical_json
from ...operator import require_span
from ...yesterday_comparison import (
    NOON_HOURS,
    ComparedRound,
    Score,
    compared_rounds,
    refusals,
    score,
)

MAX_SPAN_DAYS = 31


def _score_text(name: str, result: Score) -> str:
    if not result.read_mwh:
        return f"{name}: no readings yet"
    ordinary, knowing = (
        100 * miss / result.read_mwh for miss in (result.ordinary_miss_mwh, result.knowing_miss_mwh)
    )
    return (
        f"{name}: miss {ordinary:.2f} % of the readings without yesterday, {knowing:.2f} % with"
        f" it ({result.hours} hours of {result.rounds} rounds)"
    )


def _summary(rounds: list[ComparedRound], failed: list[int]) -> list[str]:
    other_inputs = [r.issue_id for r in rounds if not r.reproduced and not r.inputs_match]
    differing = [r.issue_id for r in rounds if not r.reproduced and r.inputs_match]
    moved = [
        f"  issue {r.issue_id} plant {r.plant_id} {hour.starts_at:%Y-%m-%d %H:%M}Z"
        f" {hour.ordinary_mw:.2f} -> {hour.knowing_mw:.2f} of {hour.cap_mw:.2f} MW,"
        f" read {hour.reading_mwh}"
        for r in rounds
        for hour in r.hours
        if hour.moved_far
    ]
    return [
        f"rounds: {len(rounds)}, given with yesterday: {sum(r.knew_yesterday for r in rounds)}",
        f"not calculated: {failed}",
        f"stored figures not given again although the inputs are the same: {differing}",
        f"inputs that this release reads otherwise: {other_inputs}",
        f"yesterday: {dict(refusals(rounds).most_common())}",
        _score_text("all hours ahead", score(rounds)),
        _score_text("08 to 17", score(rounds, NOON_HOURS)),
        f"hours moved by more than a fifth of the AC power: {len(moved)}",
        *moved,
    ]


class Command(BaseCommand):
    help = (
        "Calculate each stored round of the day itself again, with and without the readings of "
        "yesterday, from the records known to it; read-only. One JSON line per round goes to the "
        "standard output, the summary to the standard error. Fails where a stored figure is not "
        "given again from the same inputs."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", required=True)
        parser.add_argument("--from", dest="first_day", required=True, type=date.fromisoformat)
        parser.add_argument("--to", dest="last_day", required=True, type=date.fromisoformat)
        parser.add_argument("--plant-id", action="append", type=int)

    def handle(self, *args: Any, **options: Any) -> None:
        operator(options["username"])
        first, last = options["first_day"], options["last_day"]
        require_span(first, last, max_days=MAX_SPAN_DAYS)
        now = timezone.now()
        plants = Plant.objects.active().order_by("pk")
        if options["plant_id"]:
            plants = plants.filter(pk__in=options["plant_id"])
        rounds: list[ComparedRound] = []
        failed: list[int] = []
        for plant_id in plants.values_list("pk", flat=True):
            # One plant at a time, so that no snapshot of the database lives for hours.
            with read_snapshot():
                for compared in compared_rounds(plant_id, first, last, now):
                    if isinstance(compared, ComparedRound):
                        rounds.append(compared)
                        self.stdout.write(canonical_json(asdict(compared)))
                    else:
                        failed.append(compared.pk)
        for line in _summary(rounds, failed):
            self.stderr.write(line, self.style.NOTICE)
        if failed or any(r.inputs_match and not r.reproduced for r in rounds):
            raise CommandError("Not every stored round was given again.", returncode=1)
