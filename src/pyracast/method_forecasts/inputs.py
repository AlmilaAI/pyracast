from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, TypedDict, cast

from django.db.models import QuerySet

from pyracast.forecast_method.contract import (
    DatedFacts,
    Member,
    MeterHour,
    MethodInput,
    PlantFacts,
    Site,
    WeatherHour,
)
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal, rounded_point
from pyracast.irradiance import local_day_bounds
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.capacity import capacity_rows, history_start
from pyracast.plants.measurements import MeterHourPolicy, select_plant_meter
from pyracast.plants.models import MethodIssue, PlantCapacity, PlantMethodFacts

from .assemble import (
    StoredWeather,
    assemble_with_weather,
    history_digest,
    horizons,
    meter_digest,
    slot_day,
)
from .gate import HOUR, cycle_at, history_candidates


@dataclass(frozen=True)
class WeatherSite:
    plant: PlantFacts
    facts: PlantMethodFacts
    capacity: PlantCapacity
    slot: datetime
    mode: Mode

    @property
    def point(self) -> Point:
        return rounded_point(self.plant.site.latitude, self.plant.site.longitude)


@dataclass(frozen=True)
class Prepared:
    inputs: MethodInput
    manifest: dict[str, object]
    target_runs: dict[str, dict[str, dict[str, object]]]
    elevations: dict[str, dict[str, float]]
    dropped_meter: int


def dated_facts(capacity: PlantCapacity) -> tuple[DatedFacts, ...]:
    return tuple(
        DatedFacts(row.first_day, row.dc_capacity_mw, row.export_limit_mw)
        for row in capacity_rows(capacity)
    )


def recorded_in_cell(facts: PlantMethodFacts, latitude: float, longitude: float) -> bool:
    return rounded_point(facts.latitude, facts.longitude) == rounded_point(latitude, longitude)


class RecordedSite(TypedDict):
    latitude: float
    longitude: float
    timezone: str


def plant_facts_from_recorded_site(
    site: RecordedSite, facts: PlantMethodFacts, capacity: PlantCapacity
) -> PlantFacts:
    return PlantFacts(
        Site(site["latitude"], site["longitude"], facts.altitude_m),
        site["timezone"],
        dated_facts(capacity),
    )


def read_weather(row: HostedRun) -> StoredWeather:
    return StoredWeather(
        row.pk,
        Member(row.model),
        cast(Literal["single_run", "fixed_24h"], row.kind),
        row.run_time,
        tuple(
            WeatherHour(row.first_hour + index * HOUR, ghi, dni, dhi, temperature, wind)
            for index, (ghi, dni, dhi, temperature, wind) in enumerate(
                zip(row.ghi, row.dni, row.dhi, row.temperature_2m, row.wind_speed_10m, strict=True)
            )
        ),
        row.fetched_at,
        row.sha256,
        row.elevation_m,
        row.version,
    )


def held_weather(point: Point, mode: Mode) -> QuerySet[HostedRun]:
    return HostedRun.objects.filter(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        mode=mode,
    )


def _held_rows(site: WeatherSite) -> QuerySet[HostedRun]:
    first = history_start(site.facts.history_from, site.capacity)
    start, _ = local_day_bounds(first, site.plant.timezone)
    days = horizons(site.slot, site.plant.timezone)
    oldest = min(
        cycle_at(start.date(), 0),
        *(
            run
            for member in Member
            for run in history_candidates(member, site.slot, first, days[0])
        ),
    )
    return held_weather(site.point, site.mode).filter(
        kind__in=("single_run", "fixed_24h"),
        first_hour__gte=oldest,
        first_hour__lte=site.slot,
    )


def visible_weather_ids(site: WeatherSite) -> tuple[int, ...]:
    return tuple(_held_rows(site).order_by("pk").values_list("pk", flat=True))


def _weather(
    site: WeatherSite, as_of: datetime, weather_ids: list[int] | None
) -> Iterable[StoredWeather]:
    rows = (
        _held_rows(site)
        .filter(fetched_at__lte=as_of)
        .defer("request", "cell_latitude", "cell_longitude")
    )
    if weather_ids is not None:
        rows = rows.filter(pk__in=weather_ids)
    return map(read_weather, rows.iterator(chunk_size=100))


@dataclass(frozen=True)
class MeterWindow:
    start: datetime
    end: datetime
    cutoff: datetime


def meter_window(site: WeatherSite, meter_known_by: datetime | None) -> MeterWindow:
    zone = site.plant.timezone
    start, _ = local_day_bounds(history_start(site.facts.history_from, site.capacity), zone)
    slot_start, slot_end = local_day_bounds(slot_day(site.slot, zone), zone)
    if meter_known_by is None:
        return MeterWindow(start, slot_end, site.slot)
    return MeterWindow(start, slot_start, meter_known_by)


def prepare(
    site: WeatherSite,
    as_of: datetime,
    errors: dict[str, str],
    *,
    snapshot_ids: list[int] | None = None,
    weather_ids: list[int] | None = None,
    target_days: tuple[date, ...] | None = None,
    meter_known_by: datetime | None = None,
    meter_policy: MeterHourPolicy = MeterHourPolicy.COMPLETE_PAIRS,
) -> Prepared:
    plant, slot = site.plant, site.slot
    first = history_start(site.facts.history_from, site.capacity)
    window = meter_window(site, meter_known_by)
    rows, dropped = select_plant_meter(
        site.facts.plant,
        window.start,
        window.end,
        window.cutoff,
        snapshot_ids=snapshot_ids,
        meter_policy=meter_policy,
    )
    meter = tuple(MeterHour(row.starts_at, row.energy_mwh) for row in rows)
    weather = tuple(_weather(site, as_of, weather_ids))
    inputs, chosen = assemble_with_weather(
        plant, slot, first, weather, meter, as_of=as_of, target_days=target_days
    )
    runs: dict[str, dict[str, dict[str, object]]] = {
        day.isoformat(): {} for day in inputs.target_days
    }
    elevations: dict[str, dict[str, float]] = {day.isoformat(): {} for day in inputs.target_days}
    for run, row in chosen:
        name, day = run.member.value, run.day.isoformat()
        runs[day][name] = {
            "id": row.id,
            "sha256": row.sha256,
            "kind": row.kind,
            "initialised_at": row.hours[0].start.isoformat(),
        }
        elevations[day][name] = row.elevation_m
    location: Site = plant.site
    manifest: dict[str, object] = {
        "as_of": as_of.isoformat(),
        "site": {
            "latitude": location.latitude,
            "longitude": location.longitude,
            "timezone": plant.timezone,
        },
        "history_sha256": history_digest(inputs.history),
        "weather_ids": sorted(row.id for row in weather),
        "meter_sha256": meter_digest(inputs.meter),
        "meter_snapshot_ids": sorted({row.snapshot.pk for row in rows if row.snapshot is not None}),
        "provider_outcomes": errors,
    }
    if meter_policy != MeterHourPolicy.WHOLE_HOURS:
        manifest["meter_policy"] = meter_policy.value
    if target_days is not None:
        manifest["target_days"] = [day.isoformat() for day in target_days]
    if meter_known_by is not None:
        manifest["meter_known_by"] = meter_known_by.isoformat()
    return Prepared(inputs, manifest, runs, elevations, dropped)


def prepare_recorded_issue(row: MethodIssue) -> Prepared:
    stored = row.inputs
    facts = plant_facts_from_recorded_site(stored["site"], row.facts, row.capacity)
    return prepare(
        WeatherSite(facts, row.facts, row.capacity, row.reference_at, Mode(row.mode)),
        datetime.fromisoformat(stored["as_of"]),
        {},
        snapshot_ids=stored["meter_snapshot_ids"],
        weather_ids=stored["weather_ids"],
        target_days=(
            tuple(date.fromisoformat(day) for day in stored["target_days"])
            if "target_days" in stored
            else None
        ),
        meter_known_by=(
            datetime.fromisoformat(stored["meter_known_by"]) if "meter_known_by" in stored else None
        ),
        meter_policy=MeterHourPolicy(stored.get("meter_policy", MeterHourPolicy.WHOLE_HOURS)),
    )


def recorded_inputs_match(row: MethodIssue, replay: Prepared) -> bool:
    return (
        all(replay.manifest[key] == row.inputs[key] for key in ("history_sha256", "meter_sha256"))
        and replay.target_runs[row.target_date.isoformat()] == row.inputs["target_runs"]
    )
