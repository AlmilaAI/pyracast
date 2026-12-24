from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import (
    AttemptBuyer,
    AttemptOutcome,
    AttemptStatus,
    WeatherPurchaseAttempt,
)
from pyracast.openmeteo.access import Road
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.plants.morning_work import issuable_plant, morning_phase
from pyracast.update_clock import morning_of

from .gate import DAY, gate_run
from .models import MethodSlotJob


@dataclass(frozen=True)
class LastRun:
    road: Road
    received_at: datetime


@dataclass(frozen=True)
class MorningWeather:
    """What the latest morning's forecasts of the next day were calculated from."""

    day: date
    plants: int
    with_its_weather: int
    with_older_weather: int
    last_run: LastRun | None

    @property
    def without_forecast(self) -> int:
        return self.plants - self.with_its_weather - self.with_older_weather


def _last_run() -> LastRun | None:
    row = (
        WeatherPurchaseAttempt.objects.filter(
            buyer=AttemptBuyer.MORNING,
            status=AttemptStatus.SETTLED,
            stored_run__isnull=False,
            weatherreceipt__isnull=False,
        )
        .exclude(outcome=AttemptOutcome.STORED_UNUSABLE)
        .order_by("-settled_at", "-pk")
        .values_list("weatherreceipt__service__mode", "settled_at")
        .first()
    )
    return LastRun(Road(row[0]), row[1]) if row and row[1] else None


def _has_the_mornings_runs(runs: Mapping[str, Mapping[str, str]], morning: datetime) -> bool:
    # An update later in the day may already hold a newer run than the morning's.
    return all(
        member.value in runs
        and datetime.fromisoformat(runs[member.value]["initialised_at"])
        >= gate_run(member, morning)
        for member in Member
    )


def morning_weather(now: datetime) -> MorningWeather:
    morning = morning_of(now)
    plants = list(
        MethodSlotJob.objects.filter(
            morning_phase(),
            issuable_plant("plant__"),
            slot_at=morning,
            plant__region__tenant__is_internal=False,
        ).values_list("plant_id", flat=True)
    )
    issued = (
        MethodIssue.objects.filter(
            plant_id__in=plants,
            reference_at=morning,
            target_date=morning.date() + DAY,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        )
        .order_by("plant_id", "-slot_at")
        .distinct("plant_id")
        .values_list("inputs__target_runs", flat=True)
    )
    complete = [_has_the_mornings_runs(runs or {}, morning) for runs in issued]
    return MorningWeather(
        morning.date(),
        len(plants),
        complete.count(True),
        complete.count(False),
        _last_run(),
    )
