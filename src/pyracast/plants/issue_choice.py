from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError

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
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.intervals import sum_tiled_energy, tile_exact
from pyracast.plants.issued_forecasts import issue_options, issues_by_id, versions_by_id
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant
from pyracast.plants.production import NativeProductionDay, native_production_days, plant_today


@dataclass(frozen=True, slots=True)
class Chosen:
    issue: MethodIssue | None
    selection: ForecastSelection | None
    version: MethodIssueVersion | None = None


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

    issue_map = issues_by_id(plant.pk, {opt.forecast_id for opt in options})
    ver_ids = {opt.version_id for opt in options if opt.version_id is not None}
    ver_map = versions_by_id(plant.pk, ver_ids) if ver_ids else {}

    scored_options: list[ForecastOption] = []
    for opt in options:
        issue = issue_map.get(opt.forecast_id)
        if issue is None:
            scored_options.append(opt)
            continue
        version = ver_map.get(opt.version_id) if opt.version_id is not None else None
        payloads = version.payloads if version is not None else issue.payloads
        hourly_payload = payloads.get("60") if isinstance(payloads, dict) else None
        intervals = hourly_payload.get("intervals") if isinstance(hourly_payload, dict) else None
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


def _outage_day_distance_inputs(
    plant: Plant,
    target: date,
    options: tuple[ForecastOption, ...],
    spans: Sequence[tuple[datetime, datetime | None]],
    now: datetime,
) -> tuple[tuple[ForecastOption, ...], float | None]:
    try:
        prod = native_production_days(plant, target, target, now)
    except Exception:
        return options, None
    if not prod.days:
        return options, None
    return scored_outage_day_inputs(plant, prod.days[0], options, spans)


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
    extra_pending_calls: Collection[tuple[datetime, datetime, str]] = (),
) -> dict[date, Chosen]:
    days = [first + timedelta(days=offset) for offset in range((last - first).days + 1)]
    if not days:
        return {}
    today = plant_today(plant, now)
    zone_name = plant.region.timezone
    zone = ZoneInfo(zone_name)
    available = issue_options(
        plant.pk,
        days,
        known_by=now,
        today=today,
        extra_pending_calls=extra_pending_calls,
    )

    past_days = [d for d in days if d < today]
    outage_spans_by_day: dict[date, list[tuple[datetime, datetime | None]]] = {}
    if past_days and forecast_id is None and at is None:
        range_start, _ = local_day_bounds(min(past_days), zone_name)
        _, range_end = local_day_bounds(max(past_days), zone_name)
        overlays = overlay_records(plant.pk, range_start, range_end, now)
        if overlays:
            for target in past_days:
                d_start, d_end = local_day_bounds(target, zone_name)
                day_spans = [
                    (row.starts_at, row.ends_at)
                    for row in overlays
                    if row.starts_at < d_end and (row.ends_at is None or row.ends_at > d_start)
                ]
                if day_spans:
                    outage_spans_by_day[target] = day_spans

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
                    plant, target, options, outage_spans_by_day[target], now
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
