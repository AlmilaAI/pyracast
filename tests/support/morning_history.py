import hashlib
import math
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.openmeteo import fetch as openmeteo_fetch
from pyracast.openmeteo.client import open_client
from pyracast.openmeteo.series import VARIABLES, Model
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    MountingType,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from pyracast.update_clock import catch_up_checks, window_checks
from tests.support.approvals import approve_region
from tests.support.hosted_weather import horizontal_light, seed_hosted_runs
from tests.support.method_issues import recorded_access

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
HALF = timedelta(minutes=30)
TICK = timedelta(seconds=5)
REFERENCE = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
TODAY = date(2026, 12, 10)
TOMORROW = date(2026, 12, 11)
AFTER = date(2026, 12, 12)
START = date(2026, 9, 1)
WINDOW = window_checks(REFERENCE)
CATCH_UP = catch_up_checks(REFERENCE)

MODEL_FACTORS = {
    Model.ICON_GLOBAL.value: 1.00,
    Model.ECMWF_IFS025.value: 0.97,
    Model.ECMWF_AIFS025_SINGLE.value: 1.03,
    Model.GFS_GLOBAL.value: 0.95,
}


def _solar_point(
    timestamp: datetime, model: str, latitude: float = 39.0, longitude: float = 35.0
) -> tuple[float, float, float, float, float]:
    start = timestamp.astimezone(UTC)
    local_hour = (start.hour + 3) % 24 + 0.5
    curve = max(0.0, math.sin(math.pi * (local_hour - 6.0) / 12.0))
    day_factor = 0.72 + 0.28 * ((start.date().toordinal() % 7) / 6.0)
    factor = MODEL_FACTORS.get(model, 1.0)
    available = float(horizontal_light(start.date(), latitude, longitude)[start.hour])
    shape = min(curve or available / 820.0, 0.95 * available / (820.0 * day_factor * factor))
    ghi = round(820.0 * shape * day_factor * factor, 2)
    dni = round(650.0 * shape * day_factor * factor, 2)
    dhi = round(170.0 * shape * (1.0 - 0.3 * day_factor), 2)
    temp = round(18.0 + 6.0 * curve, 2) if curve else 14.0
    return ghi, dni, dhi, temp, 3.0 if curve else 2.5


def _solar_answer(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    model = params["models"]
    if "run" in params:
        first = datetime.fromisoformat(params["run"]).replace(tzinfo=UTC)
        hours = int(params["forecast_hours"])
    else:
        first = datetime.fromisoformat(params["start_hour"]).replace(tzinfo=UTC)
        hours = 24
    names = params["hourly"].split(",")
    times = [first + offset * HOUR for offset in range(hours)]
    latitude, longitude = float(params["latitude"]), float(params["longitude"])
    samples = [_solar_point(ts - HOUR, model, latitude, longitude) for ts in times]
    by_var = {
        "shortwave_radiation": [s[0] for s in samples],
        "direct_normal_irradiance": [s[1] for s in samples],
        "diffuse_radiation": [s[2] for s in samples],
        "temperature_2m": [s[3] for s in samples],
        "wind_speed_10m": [s[4] for s in samples],
    }
    return httpx.Response(
        200,
        json={
            "latitude": float(params["latitude"]),
            "longitude": float(params["longitude"]),
            "elevation": 1000,
            "utc_offset_seconds": 0,
            "hourly_units": {
                "time": "iso8601",
                **{name: variable.unit for name, variable in zip(names, VARIABLES, strict=True)},
            },
            "hourly": {
                "time": [ts.replace(tzinfo=None).isoformat(timespec="minutes") for ts in times],
                **{
                    name: by_var.get(variable.value, [0.0] * hours)
                    for name, variable in zip(names, VARIABLES, strict=True)
                },
            },
        },
    )


def solar_transport(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> list[httpx.Request]:
    recorded_access(monkeypatch, settings)
    received: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return _solar_answer(request)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        openmeteo_fetch,
        "open_client",
        lambda _=None, **hooks: open_client(transport=transport, **hooks),
    )
    return received


def make_tracker_site(
    *,
    label: str,
    latitude: float = 39.0,
    longitude: float = 35.0,
    first_day: date = START,
    approved_at: datetime = REFERENCE - 4 * DAY,
    enroll_person: bool = True,
    history_from: date | None = None,
) -> tuple[User, User, Tenant, Region, Plant]:
    member = User.objects.create(username=f"member-{label}")
    admin = User.objects.create(username=f"admin-{label}", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=f"Tenant {label}")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        WorkspaceMember(member),
        tenant.pk,
        name=f"Site {label}",
        latitude=latitude,
        longitude=longitude,
    )
    plant = create_plant(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        PlantParameters(production_start=first_day, name=f"Plant {label}"),
        Values(80, 100, first_day, mounting_type=MountingType.TRACKING),
    )
    approve_region(admin, region.pk, approved_at, verified_market_code=False)
    region.refresh_from_db()
    plant.refresh_from_db()
    if enroll_person:
        PlantMethodFacts.objects.create(
            plant=plant,
            revision=1,
            altitude_m=1000.0,
            latitude=region.latitude,
            longitude=region.longitude,
            history_from=history_from or first_day,
            recorded_at=approved_at,
            actor=admin,
            reason="Initial person enrollment",
        )
    return member, admin, tenant, region, plant


def seed_meter_days(
    plant: Plant,
    recorder: User,
    first_day: date,
    last_day: date,
    *,
    use_half_hour_pairs: bool = False,
    share: Callable[[datetime], float] = lambda _: 1.0,
) -> None:
    configuration = plant.current_configuration
    assert configuration is not None
    rows: list[ProductionObservation] = []
    day = first_day
    while day <= last_day:
        day_start, day_end = local_day_bounds(day, configuration.timezone)
        hour = day_start
        while hour < day_end:
            local_hour = (hour.astimezone(UTC).hour + 3) % 24 + 0.5
            if 6.0 < local_hour < 18.0:
                curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
                day_factor = 0.72 + 0.28 * ((hour.date().toordinal() % 7) / 6.0)
                energy = round(min(80.0, 68.0 * curve * day_factor) * share(hour), 3)
            else:
                energy = 0.0
            if use_half_hour_pairs and day == last_day:
                for half_start, half_energy in (
                    (hour, round(energy * 0.4, 3)),
                    (hour + HALF, round(energy - round(energy * 0.4, 3), 3)),
                ):
                    rows.append(
                        ProductionObservation(
                            plant=plant,
                            configuration=configuration,
                            measurement_basis=configuration.measurement_basis,
                            starts_at=half_start,
                            ends_at=half_start + HALF,
                            energy_mwh=half_energy,
                            quality="valid",
                            source="manual",
                            is_current=True,
                            recorded_by=recorder,
                        )
                    )
            else:
                rows.append(
                    ProductionObservation(
                        plant=plant,
                        configuration=configuration,
                        measurement_basis=configuration.measurement_basis,
                        starts_at=hour,
                        ends_at=hour + HOUR,
                        energy_mwh=energy,
                        quality="valid",
                        source="manual",
                        is_current=True,
                        recorded_by=recorder,
                    )
                )
            hour += HOUR
        day += DAY
    ProductionObservation.objects.bulk_create(rows, batch_size=2000)


def seed_weather_history(
    latitude: float,
    longitude: float,
    first_day: date,
    last_day: date,
    *,
    fetched_at: datetime = REFERENCE - 2 * HOUR,
    models: tuple[Model, ...] = tuple(Model),
    elevation_m: float = 1000.0,
) -> None:
    lat = coordinate_decimal(latitude)
    lon = coordinate_decimal(longitude)
    rows: list[HostedRun] = []
    # Include first_day - 1 UTC so Europe/Istanbul 00:00..02:59 is covered.
    utc_day = first_day - DAY
    while utc_day <= last_day:
        first_hour = datetime.combine(utc_day, time.min, UTC)
        for model in models:
            samples = [
                _solar_point(first_hour + offset * HOUR, model.value, float(lat), float(lon))
                for offset in range(24)
            ]
            digest = hashlib.sha256(
                f"{lat}:{lon}:{model.value}:fixed_24h:{first_hour.isoformat()}".encode()
            ).hexdigest()
            rows.append(
                HostedRun(
                    model=model,
                    kind="fixed_24h",
                    run_time=None,
                    first_hour=first_hour,
                    hour_count=24,
                    latitude=lat,
                    longitude=lon,
                    mode="paid",
                    cell_latitude=float(lat),
                    cell_longitude=float(lon),
                    elevation_m=elevation_m,
                    ghi=[s[0] for s in samples],
                    dni=[s[1] for s in samples],
                    dhi=[s[2] for s in samples],
                    temperature_2m=[s[3] for s in samples],
                    wind_speed_10m=[s[4] for s in samples],
                    request={},
                    fetched_at=fetched_at,
                    sha256=digest,
                )
            )
        utc_day += DAY
    seed_hosted_runs(rows, ignore_conflicts=True, batch_size=500)


def run_morning_schedule(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reference: datetime = REFERENCE,
    start: datetime | None = None,
) -> MethodSlotJob:
    now = reference + TICK if start is None else start
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=reference)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    while job.status == SlotStatus.RETRY:
        now = job.available_at + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()
    return job
