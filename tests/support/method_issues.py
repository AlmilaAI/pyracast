import socket
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.plants.capacity import (
    Row,
    assumed_array_for_mounting,
    capacity_rows,
    latest_capacity,
    record_capacity,
    sync_stations,
)
from pyracast.plants.models import (
    CapacityOrigin,
    MountingType,
    Plant,
    PlantCapacity,
    PlantConfiguration,
)
from pyracast.regions.models import Region
from tests.support.domain import System
from tests.support.hosted_weather import recorded_history, refuse_socket
from tests.support.immutable_rows import replace_rows
from tests.support.plant_operations import make_plant

if TYPE_CHECKING:
    from pyracast.forecast_method.contract import (
        DayDiagnostics,
        DayForecast,
        DayStages,
        DayStatus,
        HourForecast,
        Member,
        MethodInput,
        MethodOutput,
    )
    from pyracast.method_forecasts.inputs import Prepared
    from pyracast.method_forecasts.models import MethodSlotJob
    from pyracast.plants.models import PlantMethodFacts

SLOT = datetime(2026, 11, 28, 6, 50, tzinfo=UTC)
LIVE_SLOT = SLOT.replace(hour=5, minute=40)
HISTORY_FROM = date(2025, 11, 1)
VERSION = "open-blend-v7"
TRACKING_ARRAYS = (assumed_array_for_mounting(MountingType.TRACKING),)
FACTS = (
    Row(1, HISTORY_FROM, 70, 92, arrays=TRACKING_ARRAYS),
    Row(2, date(2026, 11, 30), 76, 100, arrays=TRACKING_ARRAYS),
)


def capacity_of(plant: Plant) -> PlantCapacity:
    capacity = latest_capacity(plant.pk)
    assert capacity is not None
    return capacity


def capacity_at(plant: Plant, moment: datetime) -> PlantCapacity:
    capacity = latest_capacity(plant.pk, as_of=moment)
    assert capacity is not None
    return capacity


def rows_at(plant_id: int, moment: datetime) -> tuple[Row, ...]:
    """The rows a reader selects for a forecast collected at `moment`."""
    capacity = latest_capacity(plant_id, as_of=moment)
    assert capacity is not None
    return capacity_rows(capacity)


def enrol_capacity(
    plant: Plant, actor: User, at: datetime, rows: tuple[Row, ...] = FACTS
) -> PlantCapacity:
    revision = latest_capacity(plant.pk)
    existing = capacity_rows(revision) if revision is not None else ()
    default_arrays = existing[0].arrays if existing and existing[0].arrays else TRACKING_ARRAYS
    prepared = tuple(
        replace(
            row,
            arrays=row.arrays or default_arrays,
            stations=row.stations
            or sync_stations((), row.inverter_station_count, row.inverter_capacity_mw),
        )
        for row in rows
    )
    return record_capacity(
        plant,
        prepared,
        actor=actor,
        origin=CapacityOrigin.SYSTEM,
        recorded_at=at,
        revision=1 if revision is None else revision.revision + 1,
    )


def count_stations(plant: Plant, actor: User, at: datetime, count: int = 28) -> PlantCapacity:
    rows = capacity_rows(capacity_of(plant))
    return enrol_capacity(
        plant,
        actor,
        at,
        tuple(
            replace(
                row,
                inverter_station_count=count,
                stations=sync_stations(row.stations, count, row.inverter_capacity_mw),
            )
            for row in rows
        ),
    )


def region_point(plant: Plant) -> tuple[float, float]:
    """The plant's location as stored now; a cached region may predate a move."""
    return Region.objects.values_list("latitude", "longitude").get(pk=plant.region_id)


def present_version(monkeypatch: pytest.MonkeyPatch, version: str = VERSION) -> None:
    """Live forecasts of this version hold their day; a past day is calculated by it."""
    monkeypatch.setattr("pyracast.plants.present_version.PRESENT_VERSION", version)


def neutral_plant(
    monkeypatch: pytest.MonkeyPatch, *, eic: str = "", label: str = ""
) -> tuple[System, Plant]:
    present_version(monkeypatch)
    system, plant = make_plant(
        monkeypatch, eic=eic, label=label, mounting_type=MountingType.TRACKING
    )
    system.region.latitude = 39.0
    system.region.longitude = 35.0
    system.region.save(update_fields=("latitude", "longitude"))
    system.region.refresh_from_db()
    assert plant.current_configuration_id is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=plant.current_configuration_id),
        latitude=system.region.latitude,
        longitude=system.region.longitude,
    )
    plant.region = system.region
    return system, plant


def open_point_feed(latitude: float, longitude: float, zone: str, at: datetime) -> None:
    from django.db import transaction

    from pyracast.hosted_weather.models import WeatherHistorySettings
    from pyracast.method_forecasts.weather_feeds import ensure_weather_feed

    with transaction.atomic():
        WeatherHistorySettings.objects.get_or_create(pk=1)
        ensure_weather_feed(latitude, longitude, zone, at)


def enroll(
    system: System,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    at: datetime = SLOT - timedelta(days=4),
    rows: tuple[Row, ...] = FACTS,
    with_feed: bool = True,
) -> PlantMethodFacts:
    from pyracast.plants.models import PlantMethodFacts

    latitude, longitude = region_point(plant)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        enrol_capacity(plant, system.admin, at, rows)
        if with_feed:
            open_point_feed(latitude, longitude, system.region.timezone, at)
        return PlantMethodFacts.objects.create(
            latitude=latitude,
            longitude=longitude,
            plant=plant,
            revision=1,
            altitude_m=1000,
            history_from=HISTORY_FROM,
            recorded_at=at,
            actor=system.admin,
            reason="Use the dated capacity declaration",
        )


def recorded_access(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    settings.PYRACAST_OPENMETEO_API_KEY = "test-only-WEATHER"
    settings.DEBUG = True


def pending_slot(
    plant: Plant, at: datetime = LIVE_SLOT, *, available_at: datetime | None = None
) -> MethodSlotJob:
    from pyracast.method_forecasts.models import MethodSlotJob

    return MethodSlotJob.objects.create(
        plant=plant, slot_at=at, available_at=at if available_at is None else available_at
    )


def weather_transport(
    monkeypatch: pytest.MonkeyPatch,
    answer: Callable[[httpx.Request], httpx.Response] = recorded_history,
) -> list[httpx.Request]:
    from pyracast.openmeteo.client import open_client

    received: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return answer(request)

    def client(transport: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        return open_client(
            transport if transport is not None else httpx.MockTransport(respond), **hooks
        )

    monkeypatch.setattr("pyracast.openmeteo.fetch.open_client", client)
    return received


def sample_stages(count: int) -> DayStages:
    from pyracast.forecast_method.contract import DayStages

    values = (0.1 + 0.2,) * count
    missing = (None,) * count
    return DayStages((True,) * count, values, values, values, values, missing, missing)


type MakeDay = Callable[
    [date, DayStatus, tuple[Member, ...], tuple[HourForecast, ...], DayDiagnostics], DayForecast
]


def _sample_day(
    day: date,
    status: DayStatus,
    members: tuple[Member, ...],
    hours: tuple[HourForecast, ...],
    diagnostics: DayDiagnostics,
) -> DayForecast:
    from pyracast.forecast_method.contract import DayForecast

    return DayForecast(day, status, members, hours, diagnostics, stages=sample_stages(len(hours)))


def issue_only_by(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Any day, a past one too, is computed by this version."""
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.calculation import Calculation

    monkeypatch.setattr(issue, "SERVED", (Calculation(version, corrected=False),))
    present_version(monkeypatch, version)


def accept_any_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lets a plant with few or no readings be computed, by a version that asks for none."""
    from pyracast.method_forecasts import issue
    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS

    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    monkeypatch.setattr(issue, "record_days", lambda inputs: dict.fromkeys(inputs.target_days, 365))
    issue_only_by(monkeypatch, VERSION)


def for_days(prepared: Prepared, days: tuple[date, ...]) -> MethodInput:
    inputs = prepared.inputs
    return replace(
        inputs, target_days=days, runs=tuple(run for run in inputs.runs if run.day in days)
    )


def fake_version(
    monkeypatch: pytest.MonkeyPatch,
    *,
    status: DayStatus = "issued",
    before_return: Callable[[], None] | None = None,
    make_day: MakeDay = _sample_day,
) -> list[MethodInput]:
    from pyracast.forecast_method.contract import (
        DayDiagnostics,
        HourForecast,
        Member,
        MethodOutput,
    )
    from pyracast.method_forecasts import issue

    used = (Member.ICON_GLOBAL, Member.GFS)
    recorded: list[MethodInput] = []

    def hours(day: date, inputs: MethodInput) -> Iterator[HourForecast]:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        capacity = next(
            fact.export_limit_mw
            for fact in reversed(inputs.plant.facts_by_date)
            if fact.first_day <= day
        )
        hour = start
        while hour < end:
            index = (hour - start) // timedelta(hours=1)
            yield HourForecast(hour, capacity if 9 <= index < 15 else 0, "blend")
            hour += timedelta(hours=1)

    def forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        version = calculation.version
        recorded.append(inputs)
        if before_return is not None:
            before_return()
        diagnostics = DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30)
        return MethodOutput(
            version,
            tuple(
                make_day(
                    day,
                    status,
                    used,
                    tuple(hours(day, inputs)) if status == "issued" else (),
                    diagnostics,
                )
                for day in inputs.target_days
            ),
        )

    monkeypatch.setattr(issue, "forecast", forecast)
    accept_any_record(monkeypatch)
    return recorded
