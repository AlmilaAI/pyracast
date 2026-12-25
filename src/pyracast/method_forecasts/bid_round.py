"""Pre-bid round rules that the morning path cannot carry without a detour.

Morning slots fetch hosted weather via MorningOpportunity, track multi-check WINDOW/CATCH_UP
progress in MethodCheck, and write failure_rows. A pre-bid slot computes tomorrow once from the
already-kept 00 UTC centre run, refuses silently (NO_NEW_RUN) when the point is missing or any
weather component regressed, and pauses during morning protection and the bid closing quiet.
"""

from collections.abc import Mapping
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np
from django.db.models import QuerySet

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.points import rounded_point
from pyracast.openmeteo.series import Point
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.plants.present_version import of_the_morning
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import bid_recovery_end, in_bid_closing_quiet, in_morning_protection
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import values_at_point
from pyracast.weather_centres.runs import Source, bid_run

DAY = timedelta(days=1)


def bid_round_paused(now: datetime) -> bool:
    return in_morning_protection(now, LEASE) or in_bid_closing_quiet(now, LEASE)


def morning_tomorrow_issues(morning: datetime, tomorrow: date) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(
        of_the_morning(),
        reference_at=morning,
        target_date=tomorrow,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        mode="paid",
    )


def kept_bid_run(tomorrow: date, morning: datetime, now: datetime) -> CentreRun | None:
    return (
        CentreRun.objects.filter(
            source=Source.WEATHERNEXT,
            starts_at=bid_run(tomorrow).starts_at,
            gap="",
            published_at__lte=now,
            read_at__lte=min(now, bid_recovery_end(morning)),
        )
        .defer("content")
        .first()
    )


def bid_context(
    plant_id: int, morning: datetime, tomorrow: date, region: Region, now: datetime
) -> tuple[MethodIssue, CentreRun] | str:
    morning_row = (
        morning_tomorrow_issues(morning, tomorrow)
        .filter(plant_id=plant_id)
        .only("id", "target_date", "slot_at", "reference_at", "inputs")
        .order_by("-slot_at", "-issued_at", "-pk")
        .first()
    )
    if morning_row is None:
        return "no_morning_forecast"
    if (kept := kept_bid_run(tomorrow, morning, now)) is None:
        return "run_missing"
    points = kept.layout.get("points") if isinstance(kept.layout, dict) else None
    if not isinstance(points, list):
        raise ValueError("corrupt_layout")
    point = rounded_point(region.latitude, region.longitude)
    if [point.latitude, point.longitude] not in points:
        return "point_missing"
    return morning_row, kept


def point_values_usable(run_id: int, point: Point) -> bool:
    run = CentreRun.objects.filter(pk=run_id).first()
    if run is None or run.gap:
        return False
    try:
        with decoding("centre_run", run.pk):
            values = values_at_point(run, point.latitude, point.longitude)
    except DamagedStoredDataError:
        return False
    return values is not None and bool(np.isfinite(values).all())


def _component_regressed(
    candidate_inputs: Mapping[str, Any], morning_inputs: Mapping[str, Any]
) -> bool:
    for prev_map, curr_map, key in (
        (
            morning_inputs.get("target_runs") or {},
            candidate_inputs.get("target_runs") or {},
            "initialised_at",
        ),
        (
            (morning_inputs.get("centre_runs") or {}).get("target") or {},
            (candidate_inputs.get("centre_runs") or {}).get("target") or {},
            "starts_at",
        ),
    ):
        for name, prev in prev_map.items():
            curr = curr_map.get(name)
            if not curr or datetime.fromisoformat(curr[key]) < datetime.fromisoformat(prev[key]):
                return True
    return False


def accepts_bid_row(
    row: MethodIssue, morning_row: MethodIssue, bid_starts_at: datetime
) -> tuple[bool, str]:
    if row.status != MethodIssueStatus.ISSUED:
        return False, row.status
    if _component_regressed(row.inputs, morning_row.inputs):
        return False, "older_weather"
    wn = (row.inputs.get("centre_runs") or {}).get("target", {}).get("weathernext")
    if not wn or datetime.fromisoformat(wn["starts_at"]) != bid_starts_at:
        return False, "run_unused"
    prev_wn = (morning_row.inputs.get("centre_runs") or {}).get("target", {}).get("weathernext")
    if prev_wn and datetime.fromisoformat(wn["starts_at"]) <= datetime.fromisoformat(
        prev_wn["starts_at"]
    ):
        return False, "not_newer"
    return True, ""
