import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from math import fsum
from typing import Any

from django.db.models import Exists, OuterRef, QuerySet, Subquery

from pyracast.background.failures import limited_read
from pyracast.epias import TIMEZONE
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus, Plant

from .assemble import slot_day
from .gate import DAY
from .inputs import Prepared
from .issue import LONG_RECORD_VERSION, USUAL_FORECAST

COMPARED_DAYS = 21
# Days without a stored pair or a reading may lie between the compared ones.
SEARCHED_DAYS = 42
MOST_ERROR_RATIO = 1.05
READ_LIMIT = timedelta(seconds=2)
ERROR_COMPARISON = "error_comparison"

logger = logging.getLogger(__name__)


def _absolute_errors(
    steps: Sequence[Mapping[str, Any]],
    usual_mw: Sequence[float],
    metered: Mapping[datetime, float],
) -> tuple[float, float] | None:
    """MWh of the served and of the usual forecast; None on a day without a reading by day."""
    hours = [
        (step["power_mw"], usual, metered[start])
        for step, usual in zip(steps, usual_mw, strict=True)
        if (step["power_mw"] or usual)
        and (start := datetime.fromisoformat(step["start"])) in metered
    ]
    if not hours:
        return None
    return (
        fsum(abs(served - meter) for served, _, meter in hours),
        fsum(abs(usual - meter) for _, usual, meter in hours),
    )


def _compare(plant_id: int, prepared: Prepared) -> dict[str, object] | None:
    metered = {hour.start: hour.energy_mwh for hour in prepared.inputs.meter}
    if not metered:
        return None
    zone = prepared.inputs.plant.timezone
    last = slot_day(max(metered), zone)
    stored = (
        MethodIssue.objects.filter(
            plant_id=plant_id,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            version=LONG_RECORD_VERSION,
            diagnostics__has_key=USUAL_FORECAST,
            target_date__gt=last - SEARCHED_DAYS * DAY,
            target_date__lte=last,
        )
        .order_by("reference_at", "slot_at")
        .values_list("target_date", "reference_at", "steps", f"diagnostics__{USUAL_FORECAST}")
    )
    day_ahead = {
        day: (steps, usual["power_mw"])
        for day, reference_at, steps, usual in stored
        if slot_day(reference_at, zone) < day
    }
    errors = [
        day_errors
        for day in sorted(day_ahead, reverse=True)
        if (day_errors := _absolute_errors(*day_ahead[day], metered)) is not None
    ][:COMPARED_DAYS]
    if len(errors) < COMPARED_DAYS:
        return None
    served, usual = (fsum(column) for column in zip(*errors, strict=True))
    return {
        "days": COMPARED_DAYS,
        "error_mwh": round(served, 3),
        "usual_error_mwh": round(usual, 3),
        "worse": served > MOST_ERROR_RATIO * usual,
    }


def record_error_comparison(rows: Sequence[MethodIssue], prepared: Prepared) -> None:
    """Call it outside a transaction: a comparison that fails or takes too long is left out."""
    compared = [row for row in rows if USUAL_FORECAST in row.diagnostics]
    if not compared:
        return
    plant_id = compared[0].plant_id
    comparison = limited_read(
        lambda: _compare(plant_id, prepared),
        None,
        limit=READ_LIMIT,
        logger=logger,
        event="error_comparison_failed",
        plant_id=plant_id,
    )
    if comparison is not None:
        for row in compared:
            row.diagnostics[ERROR_COMPARISON] = comparison


def regions_with_worse_version(now: datetime) -> QuerySet[Plant, int]:
    """Plants whose newest forecast still ahead was stored with a comparison lost to the usual
    version. One morning issued by the usual version does not end it."""
    newest = (
        MethodIssue.objects.filter(
            plant_id=OuterRef("pk"),
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            version=LONG_RECORD_VERSION,
            target_date__gte=now.astimezone(TIMEZONE).date(),
        )
        .order_by("-slot_at", "-pk")
        .values("pk")[:1]
    )
    lost = MethodIssue.objects.filter(
        **{"pk": OuterRef("newest"), f"diagnostics__{ERROR_COMPARISON}__worse": True}
    )
    return (
        Plant.objects.active()
        .annotate(newest=Subquery(newest))
        .filter(Exists(lost))
        .values_list("region_id", flat=True)
    )
