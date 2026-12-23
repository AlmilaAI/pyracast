from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from math import fsum
from typing import Any, cast

from django.db.models import Count, F, FloatField, QuerySet, Sum, Window
from django.db.models.functions import Cast

from pyracast.epias import TIMEZONE
from pyracast.forecast_method.method import OPEN_BLEND_V4 as USUAL_VERSION
from pyracast.json_transforms import KT
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    active_plant,
)

from . import issue
from .assemble import horizons, slot_day
from .gate import DAY
from .inputs import Prepared, recorded_call
from .models import UsualVersionStay, usual_version_stays

COMPARED_DAYS = 21
# Days without a stored pair or a reading may lie between the compared ones.
SEARCHED_DAYS = 42
# One plant alone misses this mark about three times a year by chance.
POOLED_PLANTS = 10
MOST_ERROR_RATIO = 1.05
ERROR_COMPARISON = "error_comparison"

type Steps = Sequence[Mapping[str, Any]]


def _other_version(served: MethodIssue) -> str | None:
    """None where the served version has no rival or stands in for one that failed."""
    if issue.LONG_RECORD_VERSION == USUAL_VERSION:
        return None
    if served.version == issue.LONG_RECORD_VERSION:
        return USUAL_VERSION
    stays = usual_version_stays(served.target_date).filter(plant_id=served.plant_id)
    if served.version == USUAL_VERSION and stays.exists():
        return issue.LONG_RECORD_VERSION
    return None


def _absolute_errors(
    by_version: Mapping[str, Steps], metered: Mapping[datetime, float]
) -> dict[str, float] | None:
    """MWh of each version over the same hours; None on a day without a reading by day."""
    hours = [
        ([step["power_mw"] for step in steps], metered[start])
        for steps in zip(*by_version.values(), strict=True)
        if any(step["power_mw"] for step in steps)
        and (start := datetime.fromisoformat(steps[0]["start"])) in metered
    ]
    if not hours:
        return None
    return {
        version: fsum(abs(powers[column] - meter) for powers, meter in hours)
        for column, version in enumerate(by_version)
    }


def _stored_pairs(plant_id: int, last: date) -> dict[date, dict[str, Steps]]:
    """The newest day-ahead forecast of each day that both versions made from the same inputs."""
    versions = {USUAL_VERSION, issue.LONG_RECORD_VERSION}
    made: defaultdict[tuple[date, datetime], dict[str, Steps]] = defaultdict(dict)
    for day, slot_at, version, steps in (
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin__in=(MethodIssueOrigin.LIVE, MethodIssueOrigin.SHADOW),
            status=MethodIssueStatus.ISSUED,
            version__in=versions,
            target_date__gt=last - SEARCHED_DAYS * DAY,
            target_date__lte=last,
        )
        .order_by("target_date", "slot_at")
        .values_list("target_date", "slot_at", "version", "steps")
    ):
        made[day, slot_at][version] = cast(Steps, steps)
    return {day: pair for (day, _), pair in made.items() if pair.keys() == versions}


def _error_comparison(plant_id: int, prepared: Prepared) -> dict[str, Any] | None:
    metered = {hour.start: hour.energy_mwh for hour in prepared.inputs.meter}
    if not metered:
        return None
    pairs = _stored_pairs(plant_id, slot_day(max(metered), prepared.inputs.plant.timezone))
    errors = [
        day_errors
        for day in sorted(pairs, reverse=True)
        if (day_errors := _absolute_errors(pairs[day], metered)) is not None
    ][:COMPARED_DAYS]
    if len(errors) < COMPARED_DAYS:
        return None
    return {
        "days": COMPARED_DAYS,
        "usual_mwh": round(fsum(day[USUAL_VERSION] for day in errors), 3),
        "long_record_mwh": round(fsum(day[issue.LONG_RECORD_VERSION] for day in errors), 3),
    }


def forecast_beside(
    plant: Plant, morning: datetime, elapsed: Callable[[], float]
) -> MethodIssue | None:
    """Tomorrow by the version that did not serve it, with the errors of both on the days
    before."""
    tomorrow = horizons(morning, plant.region.timezone)[0]
    rows = MethodIssue.objects.filter(plant=plant, reference_at=morning, target_date=tomorrow)
    served = (
        rows.filter(origin=MethodIssueOrigin.LIVE, status=MethodIssueStatus.ISSUED)
        .select_related("configuration", "facts", "capacity")
        .order_by("-slot_at")
        .first()
    )
    if served is None or rows.filter(origin=MethodIssueOrigin.SHADOW).exists():
        return None
    version = _other_version(served)
    if version is None:
        return None
    prepared = recorded_call(served).prepare()
    beside = issue.issue_beside(served, version, prepared, elapsed)
    if beside.status != MethodIssueStatus.ISSUED:
        return None
    beside.diagnostics[ERROR_COMPARISON] = _error_comparison(plant.pk, prepared)
    return beside


def leave_usual_version(beside: MethodIssue) -> None:
    """From tomorrow on, so that one version makes all forecasts of a morning."""
    errors = beside.diagnostics[ERROR_COMPARISON]
    if errors is not None and errors["long_record_mwh"] < errors["usual_mwh"]:
        UsualVersionStay.objects.filter(plant_id=beside.plant_id, left_on__isnull=True).update(
            left_on=beside.target_date,
            usual_error_mwh=errors["usual_mwh"],
            long_record_error_mwh=errors["long_record_mwh"],
        )


def _compared_mwh(version: str) -> Cast:
    return Cast(KT(f"diagnostics__{ERROR_COMPARISON}__{version}_mwh"), FloatField())


def regions_with_worse_version(now: datetime) -> QuerySet[MethodIssue, int] | None:
    """The plants that lost, once all plants on the version for long records did together; None
    while no plant is on it."""
    if issue.LONG_RECORD_VERSION == USUAL_VERSION:
        return None
    newest = (
        MethodIssue.objects.filter(
            active_plant("plant__"),
            origin=MethodIssueOrigin.SHADOW,
            version=USUAL_VERSION,
            target_date__gt=now.astimezone(TIMEZONE).date() - COMPARED_DAYS * DAY,
            **{f"diagnostics__{ERROR_COMPARISON}__days": COMPARED_DAYS},
        )
        .order_by("plant_id", "-slot_at")
        .distinct("plant_id")
    )
    judged = MethodIssue.objects.filter(pk__in=newest.values("pk")).annotate(
        served_mwh=_compared_mwh("long_record"), usual_mwh=_compared_mwh("usual")
    )
    worse_together = judged.annotate(
        plants=Window(Count("pk")),
        excess_mwh=Window(Sum(F("served_mwh") - MOST_ERROR_RATIO * F("usual_mwh"))),
    ).filter(plants__gte=POOLED_PLANTS, excess_mwh__gt=0)
    return judged.filter(
        pk__in=worse_together.values("pk"), served_mwh__gt=F("usual_mwh")
    ).values_list("plant__region_id", flat=True)
