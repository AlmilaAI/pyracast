from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import OuterRef, QuerySet, Subquery

from pyracast.errors import UNKNOWN_FORECAST
from pyracast.forecasts.selection import (
    Day,
    ForecastOption,
    ForecastSelection,
    RequestedMode,
    automatic_selection,
    best_selection,
    day_of,
    live_selection,
    manual_selection,
    timed_selection,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.compared_hours import hourly_forecast_values
from pyracast.plants.incident_forecasts import has_incident_revisions, overlay_records
from pyracast.plants.intervals import sum_tiled_energy, tile_exact
from pyracast.plants.issued_forecasts import (
    _forward_eligible_issues,
    _with_capacity,
    issue_options,
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.production import NativeProductionDay, native_production_days, plant_today


@dataclass(frozen=True, slots=True)
class Chosen:
    issue: MethodIssue | None
    selection: ForecastSelection | None
    version: MethodIssueVersion | None = None


def forward_issues_with_version(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> QuerySet[MethodIssue]:
    latest_version = (
        MethodIssueVersion.objects.filter(
            plant_id=plant_id,
            issue_id=OuterRef("pk"),
            committed_at__lte=known_by,
        )
        .order_by("-version_number")
        .values("pk")[:1]
    )
    return _forward_eligible_issues(
        plant_id, first, last, known_by=known_by, slot_until=slot_until
    ).annotate(latest_version_id=Subquery(latest_version))


def current_forward_days(
    plant_id: int,
    first: date,
    last: date,
    *,
    known_by: datetime,
    slot_until: datetime | None = None,
) -> dict[date, Chosen]:
    issues = list(
        _with_capacity(
            forward_issues_with_version(
                plant_id, first, last, known_by=known_by, slot_until=slot_until
            )
        )
    )
    version_ids = [
        version_id
        for issue in issues
        if (version_id := getattr(issue, "latest_version_id", None)) is not None
    ]
    versions = versions_by_id(plant_id, version_ids) if version_ids else {}
    return {
        issue.target_date: Chosen(
            issue,
            None,
            versions.get(version_id)
            if (version_id := getattr(issue, "latest_version_id", None)) is not None
            else None,
        )
        for issue in issues
    }


def _chosen_forecast(options: tuple[ForecastOption, ...], forecast_id: int) -> ForecastSelection:
    selection = manual_selection(options, forecast_id)
    if selection is None:
        raise ValidationError({"forecast_id": [UNKNOWN_FORECAST]})
    return selection


def choose(
    options: tuple[ForecastOption, ...],
    *,
    day: Day,
    mode: RequestedMode,
    forecast_id: int | None,
    production_mwh: float | None,
    at: time | None,
    zone: tzinfo,
) -> ForecastSelection:
    if forecast_id is not None:
        return _chosen_forecast(options, forecast_id)
    if at is not None:
        return timed_selection(options, at, zone)
    if day != "past":
        return live_selection(options, options[:1])
    if mode == "best":
        return best_selection(options, production_mwh)
    return automatic_selection(options, production_mwh)


def _overlaps_any(
    start: datetime, end: datetime, spans: Sequence[tuple[datetime, datetime | None]]
) -> bool:
    return any(s_start < end and (s_end is None or s_end > start) for s_start, s_end in spans)


def scored_outage_day_inputs(
    plant: Plant,
    prod_day: NativeProductionDay,
    options: tuple[ForecastOption, ...],
    spans: Sequence[tuple[datetime, datetime | None]],
    *,
    preloaded_intervals: Mapping[tuple[int, int | None], Sequence[Mapping[str, Any]]] | None = None,
) -> tuple[tuple[ForecastOption, ...], float | None]:
    """Compute scored-daylight-hour sums for candidate forecasts and actuals on an outage day."""
    windows = tuple(
        (w_start.astimezone(UTC), w_end.astimezone(UTC))
        for w_start, w_end in prod_day.daylight_windows
    )
    if not windows:
        return options, None
    norm_spans = tuple(
        (s_start.astimezone(UTC), s_end.astimezone(UTC) if s_end is not None else None)
        for s_start, s_end in spans
    )
    norm_slots = tuple(
        replace(
            slot,
            starts_at=slot.starts_at.astimezone(UTC),
            ends_at=slot.ends_at.astimezone(UTC),
        )
        for slot in prod_day.slots
    )
    day_start, day_end = local_day_bounds(prod_day.date, plant.region.timezone)
    hour_step = timedelta(hours=1)
    scored_actuals: dict[tuple[datetime, datetime], float] = {}
    cursor = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    while cursor < end_utc:
        next_hour = cursor + hour_step
        in_daylight = any(cursor < w_end and next_hour > w_start for w_start, w_end in windows)
        if in_daylight and not _overlaps_any(cursor, next_hour, norm_spans):
            group = tile_exact(
                (
                    slot
                    for slot in norm_slots
                    if slot.ends_at > cursor and slot.starts_at < next_hour
                ),
                cursor,
                next_hour,
            )
            if group is not None:
                energies: list[float] = []
                valid = True
                for slot in group:
                    value = slot.effective
                    if (
                        value is None
                        or value["quality"] == "invalid"
                        or value["energy_mwh"] is None
                    ):
                        valid = False
                        break
                    energies.append(float(value["energy_mwh"]))
                if valid and energies:
                    scored_actuals[(cursor, next_hour)] = sum_tiled_energy(energies)
        cursor = next_hour

    if not scored_actuals:
        return options, None

    if preloaded_intervals is not None:
        issue_map: dict[int, MethodIssue] = {}
        ver_map: dict[int, MethodIssueVersion] = {}
    else:
        issue_map = issues_by_id(plant.pk, {opt.forecast_id for opt in options})
        ver_ids = {opt.version_id for opt in options if opt.version_id is not None}
        ver_map = versions_by_id(plant.pk, ver_ids) if ver_ids else {}

    scored_options: list[ForecastOption] = []
    for opt in options:
        if preloaded_intervals is not None:
            intervals = preloaded_intervals.get((opt.forecast_id, opt.version_id))
        else:
            issue = issue_map.get(opt.forecast_id)
            if issue is None:
                scored_options.append(opt)
                continue
            version = ver_map.get(opt.version_id) if opt.version_id is not None else None
            payloads = version.payloads if version is not None else issue.payloads
            hourly_payload = payloads.get("60") if isinstance(payloads, dict) else None
            intervals = (
                hourly_payload.get("intervals") if isinstance(hourly_payload, dict) else None
            )
        if not isinstance(intervals, list):
            scored_options.append(replace(opt, total_mwh=None))
            continue
        values = hourly_forecast_values(intervals)
        scored_values: list[float] = []
        complete = True
        for hour_key in scored_actuals:
            val = values.get(hour_key)
            if val is None or val < 0:
                complete = False
                break
            scored_values.append(float(val))
        if complete:
            scored_options.append(replace(opt, total_mwh=sum(scored_values)))
        else:
            scored_options.append(replace(opt, total_mwh=None))
    return tuple(scored_options), sum(scored_actuals.values())


def _outage_production_days(
    plant: Plant,
    first: date,
    last: date,
    now: datetime,
) -> dict[date, NativeProductionDay]:
    try:
        prod = native_production_days(plant, first, last, now)
    except Exception:
        return {}
    return {row.date: row for row in prod.days}


def _outage_day_distance_inputs(
    plant: Plant,
    target: date,
    options: tuple[ForecastOption, ...],
    spans: Sequence[tuple[datetime, datetime | None]],
    now: datetime,
    *,
    preloaded_intervals: Mapping[tuple[int, int | None], Sequence[Mapping[str, Any]]] | None = None,
    preloaded_production: Mapping[date, NativeProductionDay] | None = None,
) -> tuple[tuple[ForecastOption, ...], float | None]:
    prod_by_day = (
        _outage_production_days(plant, target, target, now)
        if preloaded_production is None
        else preloaded_production
    )
    prod_day = prod_by_day.get(target)
    if prod_day is None:
        return options, None
    return scored_outage_day_inputs(
        plant, prod_day, options, spans, preloaded_intervals=preloaded_intervals
    )


def chosen_days(
    plant: Plant,
    first: date,
    last: date,
    *,
    now: datetime,
    production: Callable[[date], float | None],
    mode: RequestedMode = "auto",
    forecast_id: int | None = None,
    at: time | None = None,
    extra_pending_calls: Collection[tuple[datetime, datetime, str]]
    | Callable[[], Collection[tuple[datetime, datetime, str]]] = (),
    has_incidents_out: list[bool] | None = None,
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    if not days:
        return {}
    today = plant_today(plant, now)
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)
    has_incidents: list[bool] = []
    intervals_by_key: dict[tuple[int, int | None], list[dict[str, Any]]] = {}
    available = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        extra_pending_calls=extra_pending_calls,
        has_incidents_expr=has_incident_revisions(plant.pk, now),
        has_incidents_out=has_incidents,
        out_intervals=intervals_by_key,
    )
    if has_incidents_out is not None and has_incidents:
        has_incidents_out.append(has_incidents[0])

    multi_past_days = [d for d in days if d < today and len(available.get(d, ())) > 1]
    outage_spans_by_day: dict[date, list[tuple[datetime, datetime | None]]] = {}
    if (
        multi_past_days
        and forecast_id is None
        and at is None
        and has_incidents
        and has_incidents[0]
    ):
        range_start, _ = local_day_bounds(min(multi_past_days), zone_name)
        _, range_end = local_day_bounds(max(multi_past_days), zone_name)
        overlays = overlay_records(plant.pk, range_start, range_end, now)
        if overlays:
            for target in multi_past_days:
                d_start, d_end = local_day_bounds(target, zone_name)
                day_spans = [
                    (row.starts_at, row.ends_at)
                    for row in overlays
                    if row.starts_at < d_end and (row.ends_at is None or row.ends_at > d_start)
                ]
                if day_spans:
                    outage_spans_by_day[target] = day_spans

    outage_prod_by_day = (
        _outage_production_days(plant, min(outage_spans_by_day), max(outage_spans_by_day), now)
        if outage_spans_by_day
        else {}
    )

    selected: dict[date, ForecastSelection] = {}
    chosen_version_ids: dict[date, int | None] = {}
    for target in days:
        options = available.get(target, ())
        if options or forecast_id is not None:
            day = day_of(target, today)
            if (
                day == "past"
                and forecast_id is None
                and at is None
                and target in outage_spans_by_day
                and len(options) > 1
            ):
                scored_opts, scored_prod = _outage_day_distance_inputs(
                    plant,
                    target,
                    options,
                    outage_spans_by_day[target],
                    now,
                    preloaded_intervals=intervals_by_key,
                    preloaded_production=outage_prod_by_day,
                )
                picked = choose(
                    scored_opts,
                    day=day,
                    mode=mode,
                    forecast_id=None,
                    production_mwh=scored_prod,
                    at=None,
                    zone=zone,
                )
                selection = ForecastSelection(picked.mode, picked.rule, picked.forecast_id, options)
            else:
                selection = choose(
                    options,
                    day=day,
                    mode=mode,
                    forecast_id=forecast_id,
                    production_mwh=production(target)
                    if day == "past" and forecast_id is None and at is None
                    else None,
                    at=at,
                    zone=zone,
                )
            selected[target] = selection
            chosen_opt = next(
                (opt for opt in options if opt.forecast_id == selection.forecast_id), None
            )
            chosen_version_ids[target] = None if chosen_opt is None else chosen_opt.version_id

    issues = issues_by_id(
        plant.pk,
        {
            selection.forecast_id
            for selection in selected.values()
            if selection.forecast_id is not None
        },
    )
    versions = versions_by_id(
        plant.pk,
        {vid for vid in chosen_version_ids.values() if vid is not None},
    )
    return dict.fromkeys(days, Chosen(None, None)) | {
        target: Chosen(
            issues[selection.forecast_id] if selection.forecast_id is not None else None,
            selection,
            versions.get(vid) if (vid := chosen_version_ids[target]) is not None else None,
        )
        for target, selection in selected.items()
    }
