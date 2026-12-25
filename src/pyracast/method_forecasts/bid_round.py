"""Pre-bid forecast round rules: kept-run checks, pause conditions, and improvement guards."""

from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

import numpy as np

from pyracast.background.deadlines import LEASE
from pyracast.openmeteo.series import Point
from pyracast.plants.issued_forecasts import of_the_morning
from pyracast.plants.models import MethodIssue, MethodIssueOrigin, MethodIssueStatus
from pyracast.stored_data import DamagedStoredDataError, decoding
from pyracast.update_clock import in_bid_closing_quiet, in_morning_protection
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import values_at_point
from pyracast.weather_centres.runs import Source, bid_run

from . import issue
from .inputs import Prepared

DAY = timedelta(days=1)

type MailOpenCheck = Callable[[datetime], bool]


def bid_round_paused(now: datetime, regular_mail_open: MailOpenCheck | None = None) -> bool:
    """Whether a pre-bid round holds off for morning protection, bid closing, or regular mail."""
    return (
        in_morning_protection(now, LEASE)
        or in_bid_closing_quiet(now, LEASE)
        or bool(regular_mail_open and regular_mail_open(now))
    )


def morning_issues(
    plant_id: int, morning: datetime, days: tuple[date, ...]
) -> dict[date, MethodIssue]:
    rows = (
        MethodIssue.objects.customer_visible()
        .filter(
            of_the_morning(),
            plant_id=plant_id,
            reference_at=morning,
            target_date__in=days,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            mode="paid",
        )
        .only("id", "target_date", "slot_at", "reference_at", "inputs", "diagnostics", "version")
        .order_by("target_date", "-slot_at", "-issued_at", "-pk")
        .distinct("target_date")
    )
    return {row.target_date: row for row in rows}


def kept_bid_run(tomorrow: date, now: datetime) -> CentreRun | None:
    return (
        CentreRun.objects.filter(
            source=Source.WEATHERNEXT,
            starts_at=bid_run(tomorrow).starts_at,
            gap="",
            published_at__lte=now,
        )
        .defer("content")
        .first()
    )


def point_in_layout(run: CentreRun, point: Point) -> bool:
    return [point.latitude, point.longitude] in run.layout.get("points", ())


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


def component_regressed(
    candidate_inputs: Mapping[str, Any], morning_inputs: Mapping[str, Any]
) -> bool:
    prev_hosted = morning_inputs.get("target_runs") or {}
    curr_hosted = candidate_inputs.get("target_runs") or {}
    for member, prev in prev_hosted.items():
        curr = curr_hosted.get(member)
        if not curr or datetime.fromisoformat(curr["initialised_at"]) < datetime.fromisoformat(
            prev["initialised_at"]
        ):
            return True
    prev_centres = (morning_inputs.get("centre_runs") or {}).get("target") or {}
    curr_centres = (candidate_inputs.get("centre_runs") or {}).get("target") or {}
    for source, prev in prev_centres.items():
        curr = curr_centres.get(source)
        if not curr or datetime.fromisoformat(curr["starts_at"]) < datetime.fromisoformat(
            prev["starts_at"]
        ):
            return True
    return False


def weather_newer(candidate_inputs: Mapping[str, Any], morning_inputs: Mapping[str, Any]) -> bool:
    prev_hosted = morning_inputs.get("target_runs") or {}
    curr_hosted = candidate_inputs.get("target_runs") or {}
    for member, curr in curr_hosted.items():
        prev = prev_hosted.get(member)
        if not prev or datetime.fromisoformat(curr["initialised_at"]) > datetime.fromisoformat(
            prev["initialised_at"]
        ):
            return True
    prev_centres = (morning_inputs.get("centre_runs") or {}).get("target") or {}
    curr_centres = (candidate_inputs.get("centre_runs") or {}).get("target") or {}
    for source, curr in curr_centres.items():
        prev = prev_centres.get(source)
        if not prev or datetime.fromisoformat(curr["starts_at"]) > datetime.fromisoformat(
            prev["starts_at"]
        ):
            return True
    return False


def today_inputs_moved(prepared: Prepared, today: date, morning_today: MethodIssue) -> bool:
    """Only re-issue today if its weather or learnt meter history moved with no older component."""
    candidate = {
        "target_runs": prepared.target_runs.get(today.isoformat(), {}),
        "centre_runs": prepared.centre_pins(today, issue.SERVED[0].version),
    }
    if component_regressed(candidate, morning_today.inputs):
        return False
    return weather_newer(candidate, morning_today.inputs) or (
        prepared.manifest.get("meter_sha256") != morning_today.inputs.get("meter_sha256")
    )


def accepts_bid_row(
    row: MethodIssue,
    morning_row: MethodIssue,
    *,
    tomorrow: date,
    bid_starts_at: datetime,
) -> tuple[bool, str]:
    if row.status != MethodIssueStatus.ISSUED:
        return False, row.status
    if component_regressed(row.inputs, morning_row.inputs):
        return False, "older_weather"
    if row.target_date == tomorrow:
        wn = (row.inputs.get("centre_runs") or {}).get("target", {}).get("weathernext")
        if not wn or datetime.fromisoformat(wn["starts_at"]) != bid_starts_at:
            return False, "run_unused"
        prev_wn = (morning_row.inputs.get("centre_runs") or {}).get("target", {}).get("weathernext")
        if prev_wn and datetime.fromisoformat(wn["starts_at"]) <= datetime.fromisoformat(
            prev_wn["starts_at"]
        ):
            return False, "not_newer"
        return True, ""
    if weather_newer(row.inputs, morning_row.inputs) or (
        row.inputs.get("meter_sha256") != morning_row.inputs.get("meter_sha256")
    ):
        return True, ""
    return False, "unchanged"
