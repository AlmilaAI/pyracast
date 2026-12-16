from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from django.core.management.base import CommandError

from pyracast.forecast_method.contract import DayForecast
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecast_method.method import choose_version, forecast
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherHistorySettings,
    WeatherPointSpend,
    monthly_history_limit,
)
from pyracast.hosted_weather.plan import DAY, ordinary_start
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import capacity_rows, covering, latest_capacity
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.measurements import select_plant_meter
from pyracast.plants.models import MethodIssue, Plant

from .inputs import (
    Prepared,
    WeatherSite,
    latest_facts_in_cell,
    prepare,
    recorded_call,
    recorded_inputs_match,
    visible_weather_snapshot,
)
from .payloads import figures
from .retrospective_runtime import past_weather_site
from .weather_extension_budget import ordinary_commitments
from .weather_extension_estimate import simulated_arrivals
from .weather_feeds import point_fields
from .weather_history_spending import allowance_used


@dataclass(frozen=True)
class Arm:
    prepared: Prepared
    forecast: DayForecast
    days: tuple[DayForecast, ...]


def _pairs(arm: Arm) -> set[datetime]:
    inputs = arm.prepared.inputs
    meter = {row.start for row in inputs.meter}
    candidates = {
        hour.start
        for run in inputs.history
        if run.day <= arm.forecast.day - METER_LAG_DAYS * DAY
        for hour in run.hours
        if hour.start in meter
        and None not in (hour.ghi_wm2, hour.dni_wm2, hour.dhi_wm2, hour.temperature_c)
    }
    return (
        set(daylight_starts(inputs.plant.site, tuple(sorted(candidates)))) if candidates else set()
    )


def _arm(prepared: Prepared, day: date) -> Arm:
    inputs = prepared.inputs
    result = forecast(choose_version(inputs.plant.layouts_by_date), inputs)
    return Arm(prepared, next(row for row in result.days if row.day == day), result.days)


def prospective(
    plant: Plant, feed: WeatherFeed, slot: datetime, now: datetime
) -> tuple[WeatherSite, Arm, Arm, dict[str, Any]]:
    region = plant.region
    cutoff = min(slot, now)
    facts = latest_facts_in_cell(plant.pk, region.latitude, region.longitude, as_of=cutoff)
    capacity = latest_capacity(plant.pk, as_of=cutoff)
    config = plant.current_configuration
    if not facts or not capacity or not config:
        raise CommandError("No eligible configuration at the cutoff.", returncode=2)
    site = past_weather_site(plant, facts, capacity, slot, Mode.PAID, config.measurement_basis)
    zone = ZoneInfo(feed.timezone)
    snapshot = visible_weather_snapshot(site, as_of=cutoff)
    ordinary = [
        run.id
        for run in snapshot
        if run.first_hour >= ordinary_start(feed.entry_first_day, zone, run.kind)
    ]
    known = set(ordinary)
    earlier = [run.id for run in snapshot if run.id not in known]
    target = slot.astimezone(zone).date() + DAY
    a, b = (
        _arm(prepare(site, cutoff, {}, weather_ids=ids, meter_known_by=cutoff), target)
        for ids in (ordinary, ordinary + earlier)
    )
    delta = _pairs(b) - _pairs(a)
    return (
        site,
        a,
        b,
        {
            "added_weather": len(earlier),
            "added_weather_ids": earlier,
            "added_paired_hours": len(delta),
            "added_paired_days": len({hour.astimezone(zone).date() for hour in delta}),
            "history_sha256": [arm.prepared.manifest["history_sha256"] for arm in (a, b)],
            "figures_equal": [d.hours for d in a.days] == [d.hours for d in b.days],
            "refusals_equal": [d.status for d in a.days] == [d.status for d in b.days],
            "inputs_equal": a.prepared == b.prepared,
        },
    )


def prospective_issues(plant: Plant, site: WeatherSite, arm: Arm) -> dict[date, Issued]:
    slot = site.slot
    days = {}
    configuration = plant.current_configuration
    for day in arm.days:
        if day.status != "issued" or not configuration:
            continue
        facts = arm.prepared.inputs.plant
        version = choose_version(facts.layouts_by_date)
        values = figures(
            day,
            facts,
            covering(capacity_rows(site.capacity), day.day),
            configuration,
            version,
            slot,
            slot,
            label=slot,
        )
        issue = MethodIssue(
            plant=plant,
            configuration=configuration,
            capacity=site.capacity,
            facts=site.facts,
            slot_at=slot,
            status=day.status,
            version=version,
            target_date=day.day,
            inputs=arm.prepared.manifest,
            **values,
        )
        days[day.day] = Issued(issue)
    return days


@dataclass(frozen=True)
class Comparison:
    day: date
    changed: bool
    cap: float
    errors: tuple[tuple[float, ...], tuple[float, ...]]
    refusals: tuple[bool, bool]
    fallbacks: tuple[int, int]


def scores(rows: Sequence[Comparison], arm: int) -> dict[str, float]:
    errors = [row.errors[arm] for row in rows]
    paired = [row.errors[arm] for row in rows if all(row.errors)]
    hourly = [error for day in paired for error in day]
    return {
        "mae": sum(map(abs, hourly)) / max(1, len(hourly)),
        "daily_ae": sum(abs(sum(day)) for day in paired) / max(1, len(paired)),
        "bias": sum(hourly) / max(1, len(hourly)),
        "coverage": sum(map(len, errors)),
        "missing": sum(not values for values in errors),
        "refusals": sum(row.refusals[arm] for row in rows),
        "fallbacks": sum(row.fallbacks[arm] for row in rows),
    }


def accuracy_gate(rows: Sequence[Comparison]) -> dict[str, Any]:
    paired = [row for row in rows if all(row.errors)]
    changed = [row for row in paired if row.changed]
    seasons = {row.day.month // 3 for row in paired}
    enough = len(paired) >= 60 and len(changed) >= 20 and {1, 2, 3} <= seasons
    regression = False
    metrics = {}
    for label, group in (("full", rows), ("changed", [r for r in rows if r.changed])):
        a, b = scores(group, 0), scores(group, 1)
        cap = min((r.cap for r in group), default=0)
        regression |= (
            any(b[key] > a[key] for key in ("mae", "daily_ae", "missing", "refusals", "fallbacks"))
            or b["coverage"] < a["coverage"]
            or abs(b["bias"]) > max(abs(a["bias"]), 0.005 * cap)
        )
        metrics[label] = [a, b]
    reason = "insufficient_evidence" if not enough else "regression" if regression else ""
    return {
        "result": "HOLD" if reason else "PASS",
        "reason": reason,
        "paired_days": len(paired),
        "changed_training_days": len(changed),
        "metrics": metrics,
    }


def _compare(row: MethodIssue, now: datetime, arrivals: dict[int, datetime]) -> Comparison:
    call = recorded_call(row)
    baseline = [pk for pk in call.weather_ids if pk not in arrivals]
    added = [pk for pk, arrival in arrivals.items() if arrival <= call.site.slot]
    day = row.target_date
    a, b = (
        _arm(replace(call, weather_ids=ids).prepare(), day) for ids in (baseline, baseline + added)
    )
    site = call.site
    zone = site.plant.timezone
    start, end = local_day_bounds(day, zone)
    readings, _ = select_plant_meter(
        row.plant, start, end, now, measurement_basis=site.measurement_basis
    )
    truth = {r.starts_at: r.energy_mwh for r in readings}
    light = daylight_starts(site.plant.site, hours_on(day, zone))

    def errors(arm: Arm) -> tuple[float, ...]:
        predicted = {
            hour.start: hour.power_mw for hour in arm.forecast.hours if hour.power_mw is not None
        }
        if arm.forecast.status != "issued" or not light.issubset(truth.keys() & predicted.keys()):
            return ()
        return tuple(predicted[hour] - truth[hour] for hour in sorted(light))

    def fallback(arm: Arm) -> int:
        return sum(hour.source == "blend" and hour.start in light for hour in arm.forecast.hours)

    return Comparison(
        day,
        _pairs(a) != _pairs(b),
        method_cap_mw(covering(capacity_rows(site.capacity), day), site.measurement_basis or ""),
        (errors(a), errors(b)),
        (a.forecast.status != "issued", b.forecast.status != "issued"),
        (fallback(a), fallback(b)),
    )


def historical(
    plant: Plant, feed: WeatherFeed, now: datetime, candidate_floor: date | None
) -> dict[str, Any]:
    point = point_fields(feed)
    zone = ZoneInfo(feed.timezone)
    earlier = (
        admissible_runs(Mode.PAID, now)
        .filter(
            **point,
            kind="fixed_24h",
            first_hour__lt=ordinary_start(feed.entry_first_day, zone, "fixed_24h"),
        )
        .select_related("availability", "evidence")
        .order_by("-first_hour", "model")
    )
    settings = WeatherHistorySettings.objects.get(pk=1)
    spent = WeatherPointSpend.objects.get(**point).entry_calls
    commitments = ordinary_commitments(feed, feed.opened_at, settings)
    room = max(0, settings.calls_per_point_entry - spent - commitments.local_entry)
    rows = list(earlier)
    eligible = [
        run for run in rows if not candidate_floor or run.first_hour.date() >= candidate_floor
    ]
    times = simulated_arrivals(
        feed.opened_at,
        min(room, len(eligible)),
        monthly=monthly_history_limit(settings.calls_per_month),
        committed=allowance_used(feed.opened_at) + commitments.total,
        points=commitments.points,
        rotation=max(1, commitments.points),
        earliest=feed.opened_at,
    )
    arrivals = {r.pk: datetime.max.replace(tzinfo=now.tzinfo) for r in rows}
    for run, at in zip(eligible, times, strict=False):
        arrivals[run.pk] = max(at, run.availability.available_at)
    evidence = [
        {
            "contract": r.evidence.contract_sha256,
            "provenance": r.evidence.provenance_sha256,
            "received_at": r.evidence.received_at,
            "available_at": r.availability.available_at,
            "simulated_at": arrivals[r.pk] if arrivals[r.pk].year < 9999 else None,
        }
        for r in rows
    ]
    comparisons = []
    seen: set[date] = set()
    issues = (
        MethodIssue.objects.filter(
            plant=plant,
            origin="live",
            target_date__range=(date(2026, 4, 4), date(2026, 12, 13)),
            mode="paid",
            inputs__has_key="as_of",
        )
        .select_related("facts", "capacity", "configuration", "plant")
        .order_by("target_date", "slot_at")
    )
    for issue in issues:
        if (
            issue.target_date in seen
            or issue.reference_at.astimezone(zone).date() + DAY != issue.target_date
        ):
            continue
        call = recorded_call(issue)
        if call.site.point != Point(float(feed.latitude), float(feed.longitude)):
            continue
        if not recorded_inputs_match(issue, call.prepare()):
            raise CommandError("Recorded inputs did not replay.", returncode=2)
        comparisons.append(_compare(issue, now, arrivals))
        seen.add(issue.target_date)
    return {
        "held_earlier_days": len({r.first_hour.date() for r in rows}),
        "evidence": evidence,
        **accuracy_gate(comparisons),
    }
