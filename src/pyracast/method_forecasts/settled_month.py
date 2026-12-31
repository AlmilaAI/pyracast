"""Calculates the morning forecasts of the last two settled months again, a day at a time, once
with the live readings as they stood and once in the terms of the settled ones."""

import logging
from calendar import monthrange
from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast

import numpy as np
from django.db import OperationalError
from django.db.models import Count, F
from django.db.models.functions import TruncMonth
from django.utils import timezone

from pyracast.background.draining import DRAINING
from pyracast.epias import TIMEZONE
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasSnapshot, EpiasSourceKind, carries_hours
from pyracast.plants.measurements import meter_configurations_at, select_configuration_meter
from pyracast.plants.models import MethodIssue, PlantConfiguration
from pyracast.plants.morning_work import issuable_plant
from pyracast.plants.present_version import holding

from .background_admission import BackgroundKind, Resource, free_places, may_prepare_past
from .background_candidates import ranked_background_candidates
from .clock_evidence import daylight_of
from .inputs import recorded_call
from .learnt_readings import LiveReadings
from .models import SettledTermsMonth
from .pass_work import PassWork
from .provisional_clock import previous
from .settled_terms import in_the_dark
from .settled_terms_score import switched_off
from .yesterday_comparison import powers_again, prepared_again

DAY = timedelta(days=1)
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ComparedDay:
    differs: bool
    energy_mwh: float
    added_miss_mwh: float


NOTHING = ComparedDay(differs=False, energy_mwh=0.0, added_miss_mwh=0.0)


def _month_after(month: date) -> date:
    return (month + timedelta(days=31)).replace(day=1)


def _settled_months(now: datetime) -> Iterator[tuple[int, date]]:
    """The last two months of each plant whose every hour is settled, the older one first."""
    this_month = now.astimezone(TIMEZONE).date().replace(day=1)
    held = (
        EpiasSnapshot.objects.filter(
            carries_hours(24),
            issuable_plant("connection__plant__"),
            connection__enabled=True,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            available_at__lte=now,
            target_date__gte=previous(previous(previous(this_month))),
        )
        .annotate(month=TruncMonth("target_date"))
        .order_by("connection__plant_id", "month")
        .values_list("connection__plant_id", "month")
        .annotate(Count("target_date", distinct=True))
    )
    whole: defaultdict[int, list[date]] = defaultdict(list)
    for plant_id, month, days in held:
        if days == monthrange(month.year, month.month)[1]:
            whole[plant_id].append(month)
    for plant_id, months in whole.items():
        yield from ((plant_id, month) for month in months[-2:])


def _open_months(now: datetime) -> list[tuple[int, date]]:
    finished = set(
        SettledTermsMonth.objects.filter(finished_at__isnull=False).values_list("plant_id", "month")
    )
    return [each for each in _settled_months(now) if each not in finished]


def _place_is_free(now: datetime, held: int) -> bool:
    """Nothing that anybody waits for gives this work a turn. It uses the place of a kept past."""
    return (
        not DRAINING.is_set()
        and may_prepare_past(now)
        and free_places(now, Resource.COMPUTATION, exclude=(BackgroundKind.KEPT_PAST, held)) > 0
        and next(ranked_background_candidates(now, Resource.COMPUTATION), None) is None
    )


def _settled_hours(issue: MethodIssue, now: datetime) -> dict[datetime, float]:
    """Of the issue's day, without recorded outages; empty where they lie in the dark."""
    configuration = cast(PlantConfiguration, issue.configuration)
    start, end = local_day_bounds(issue.target_date, TIMEZONE.key)
    rows, _ = select_configuration_meter(
        meter_configurations_at(issue.plant, now),
        start,
        end,
        now,
        measurement_basis=configuration.measurement_basis,
    )
    settled = {
        row.starts_at: row.energy_mwh
        for row in rows
        if row.source != EpiasSourceKind.REALTIME_GENERATION
    }
    day = np.full((1, 24), np.nan)
    for hour, energy in settled.items():
        day[0, hour.astimezone(TIMEZONE).hour] = energy
    sun = daylight_of(issue.target_date, configuration.latitude, configuration.longitude, {})
    return {} if in_the_dark(day, np.array([sun or (np.nan, np.nan)]))[0] else settled


def compare_day(issue: MethodIssue, now: datetime, work: PassWork) -> ComparedDay | None:
    """From what was known on its morning; None where no settled reading can judge it."""
    settled = _settled_hours(issue, now)
    if not settled:
        return None
    issue.facts.plant = issue.plant
    call = recorded_call(issue)
    as_read, in_settled_terms = (
        prepared_again(call, issue.target_date, None, work, asked)
        for asked in (LiveReadings.AS_READ, LiveReadings.SETTLED_TERMS)
    )
    if as_read.manifest["meter_sha256"] == in_settled_terms.manifest["meter_sha256"]:
        return ComparedDay(False, sum(settled.values()), 0.0)
    before = powers_again(issue, call, as_read)
    after = powers_again(issue, call, in_settled_terms)
    judged = settled.keys() & before.keys() & after.keys()
    return ComparedDay(
        True,
        sum(settled[hour] for hour in judged),
        sum(
            abs(after[hour] - settled[hour]) - abs(before[hour] - settled[hour]) for hour in judged
        ),
    )


def _next_issue(row: SettledTermsMonth) -> MethodIssue | None:
    done = row.through or row.month - DAY
    return (
        holding(MethodIssue.objects.filter(plant_id=row.plant_id))
        .filter(target_date__gt=done, target_date__lt=_month_after(row.month))
        .select_related("configuration", "facts", "capacity", "plant__region__tenant")
        .order_by("target_date", "slot_at", "pk")
        .first()
    )


def _compared(issue: MethodIssue, now: datetime, work: PassWork) -> ComparedDay:
    """Nothing for a day that cannot be judged or calculated again; it holds up no other."""
    try:
        return compare_day(issue, now, work) or NOTHING
    except OperationalError:
        raise
    except Exception as error:
        logger.warning(
            "settled_terms_day_failed issue=%s reason=%s", issue.pk, type(error).__name__
        )
        return NOTHING


def _finish(row: SettledTermsMonth, now: datetime) -> None:
    was_off = switched_off(row.plant_id, now)
    SettledTermsMonth.objects.filter(pk=row.pk).update(finished_at=now)
    if (is_off := switched_off(row.plant_id, now)) != was_off:
        logger.warning(
            "settled_terms_switched plant=%s month=%s off=%s", row.plant_id, row.month, is_off
        )


def _advance(plant_id: int, month: date, work: PassWork) -> bool:
    """Compares one more day; False once the month is finished or another place has done it."""
    row, _ = SettledTermsMonth.objects.get_or_create(plant_id=plant_id, month=month)
    now = timezone.now()
    issue = _next_issue(row)
    if issue is None:
        _finish(row, now)
        return False
    day = _compared(issue, now, work)
    unchanged = SettledTermsMonth.objects.filter(pk=row.pk, through=row.through)
    return bool(
        unchanged.update(
            through=issue.target_date,
            different_days=F("different_days") + int(day.differs),
            energy_mwh=F("energy_mwh") + day.energy_mwh,
            added_miss_mwh=F("added_miss_mwh") + day.added_miss_mwh,
        )
    )


def compare_settled_months(held: int, may_start: Callable[[], bool]) -> None:
    """Goes on where the last call ended, as long as nothing else wants the place of the kept
    past `held`, whose lease the caller keeps meanwhile."""

    def goes_on() -> bool:
        return may_start() and _place_is_free(timezone.now(), held)

    if not goes_on():
        return
    for plant_id, month in _open_months(timezone.now()):
        work = PassWork(plant_id)
        work.start()
        while goes_on():
            work.next_day()
            if not _advance(plant_id, month, work):
                break
        else:
            return
