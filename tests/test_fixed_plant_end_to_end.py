import hashlib
import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest
from django.contrib.auth.models import User

from pyracast.hosted_weather.models import HostedRun, MorningOpportunity
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.openmeteo.series import VARIABLES, Model
from pyracast.orchestration.kinds import METHOD_ISSUE
from pyracast.plants.capacity import CapacityArray, Row, record_capacity
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MethodIssue,
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
    ThermalClass,
)
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.weather_loads import DAY, HOUR, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

MODEL_FACTORS = {
    Model.ICON_GLOBAL.value: 1.00,
    Model.ECMWF_IFS025.value: 0.97,
    Model.ECMWF_AIFS025_SINGLE.value: 1.03,
    Model.GFS_GLOBAL.value: 0.95,
}


def _solar_point(timestamp: datetime, model: str) -> tuple[float, float, float, float, float]:
    local_hour = (timestamp.astimezone(UTC).hour + 3) % 24 + 0.5
    if 6.0 < local_hour < 18.0:
        curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
        day_factor = 0.72 + 0.28 * ((timestamp.date().toordinal() % 7) / 6.0)
        factor = MODEL_FACTORS.get(model, 1.0)
        ghi = round(820.0 * curve * day_factor * factor, 2)
        dni = round(650.0 * curve * day_factor * factor, 2)
        dhi = round(170.0 * curve * (1.0 - 0.3 * day_factor), 2)
        temp = round(18.0 + 6.0 * curve, 2)
        return ghi, dni, dhi, temp, 3.0
    return 0.0, 0.0, 0.0, 14.0, 2.5


def _solar_weather_answer(request: httpx.Request) -> httpx.Response:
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
    samples = [_solar_point(ts, model) for ts in times]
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


def _seed_solar_items(plant: Plant, items: list[HistoryItem], fetched_at: datetime) -> None:
    lat = coordinate_decimal(plant.region.latitude)
    lon = coordinate_decimal(plant.region.longitude)
    rows = []
    for item in items:
        count = (item.window.end - item.window.start) // HOUR
        samples = [
            _solar_point(item.window.start + offset * HOUR, item.model.value)
            for offset in range(count)
        ]
        digest = hashlib.sha256(
            f"{item.model.value}:{item.kind}:{item.window.start.isoformat()}".encode()
        ).hexdigest()
        rows.append(
            HostedRun(
                model=item.model,
                kind=item.kind,
                run_time=item.run_time,
                first_hour=item.window.start,
                hour_count=count,
                latitude=lat,
                longitude=lon,
                mode="paid",
                cell_latitude=plant.region.latitude,
                cell_longitude=plant.region.longitude,
                elevation_m=1000,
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
    seed_hosted_runs(rows, ignore_conflicts=True)


def _seed_year_observations(
    plant: Plant, configuration: PlantConfiguration, recorder: User, start_day: date, end_day: date
) -> None:
    rows = []
    current = start_day
    while current <= end_day:
        day_start, day_end = local_day_bounds(current, configuration.timezone)
        hour = day_start
        while hour < day_end:
            local_hour = (hour.astimezone(UTC).hour + 3) % 24 + 0.5
            if 6.0 < local_hour < 18.0:
                curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
                day_factor = 0.72 + 0.28 * ((hour.date().toordinal() % 7) / 6.0)
                energy = round(min(14.0, 9.0 * curve * day_factor), 3)
            else:
                energy = 0.0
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
        current += DAY
    ProductionObservation.objects.bulk_create(rows, batch_size=2000)


def _run_morning_slot(weather: WeatherScenario, slot_time: datetime) -> None:
    weather.clock.now = slot_time
    weather.phase("method")
    queue = weather.actors[METHOD_ISSUE.actor].queue_name
    point, private = weather.messages(queue)
    assert (point.actor_name, private.actor_name) == ("collect_morning_weather", METHOD_ISSUE.actor)
    weather.actors[point.actor_name](*point.args)
    sent = len(weather.requests)
    job_id = private.args[0]
    deliver_method_issue(job_id)
    job = MethodSlotJob.objects.get(pk=job_id)
    while job.status == SlotStatus.RETRY:
        weather.clock.now = job.available_at
        deliver_method_issue(job.pk)
        job.refresh_from_db()
    assert len(weather.requests) == sent


def test_fixed_roof_plant_reaches_first_issue_through_automatic_backfill(
    weather: WeatherScenario,
) -> None:
    start_day = date(2025, 12, 1)
    day_a1 = datetime(2026, 12, 8, 5, 40, 5, tzinfo=UTC)
    day_a2 = datetime(2026, 12, 9, 5, 40, 5, tzinfo=UTC)
    day_b = datetime(2026, 12, 10, 5, 40, 5, tzinfo=UTC)

    weather.clock.now = day_a1 - timedelta(hours=1)
    weather.limits(5000, 5000)
    weather.answer = _solar_weather_answer

    plant = weather.plant(
        "Factory roof plant",
        latitude=39,
        longitude=35,
        first=start_day,
        production_start=start_day,
        mounting="fixed",
    )
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    plant.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None

    east = CapacityArray(
        dc_share=Decimal("0.500000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=10.0,
        azimuth=90.0,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    )
    west = CapacityArray(
        dc_share=Decimal("0.500000"),
        placement=ArrayPlacement.ROOF,
        mount=MountKind.FIXED,
        tilt=10.0,
        azimuth=270.0,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    )
    record_capacity(
        plant,
        (
            Row(
                entry=1,
                first_day=start_day,
                export_limit_mw=None,
                dc_capacity_mw=14.0,
                inverter_capacity_mw=14.0,
                arrays=(east, west),
            ),
        ),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=weather.clock.now,
        revision=2,
    )

    recorder = User.objects.get(username=f"workspace-{plant.region.tenant_id}")
    _seed_year_observations(plant, configuration, recorder, start_day, date(2026, 12, 9))

    weather.reconcile()
    loads = list(weather.feeds(plant))
    assert len(loads) == 1
    load = loads[0]
    from pyracast.method_forecasts.weather_feed_planning import feed_plan

    assert len(feed_plan(load, weather.clock.now).outstanding) > 1000
    assert load.status == "active"

    weather.slice(load.pk)
    assert len(weather.requests) == 20
    assert HostedRun.objects.count() == 20

    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        altitude_m=1000,
        history_from=start_day,
        recorded_at=day_a1 - 2 * DAY,
        actor=weather.admin,
        reason="Fixed roof plant enrolled",
    )

    # (a1) Before enough matched weather days are held -> short_meter_history.
    before_a1 = len(weather.requests)
    _run_morning_slot(weather, day_a1)
    assert len(weather.requests) == before_a1 + 4
    slot_a1 = day_a1.replace(second=0)
    rows_a1 = list(MethodIssue.objects.filter(plant=plant, slot_at=slot_a1).order_by("target_date"))
    assert len(rows_a1) == 3
    assert all(row.version == "open-blend-v5" for row in rows_a1)
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in rows_a1)

    # (a2) Seven matched days before the 2-day lag: the version for short records issues.
    recent_cutoff = datetime(2026, 11, 20, 0, 0, tzinfo=UTC)
    pending_a2 = [
        item
        for item in quote_weather_history(plant, day_a2).keys
        if item.window.start >= recent_cutoff
    ]
    _seed_solar_items(plant, pending_a2, day_a2 - timedelta(hours=1))
    before_a2 = len(weather.requests)
    _run_morning_slot(weather, day_a2)
    held = MorningOpportunity.objects.get(check_at=day_a2.replace(second=0))
    assert held.all_gates_settled, (held.runs, held.outcomes)
    assert len(weather.requests) == before_a2
    slot_a2 = day_a2.replace(second=0)
    rows_a2 = list(MethodIssue.objects.filter(plant=plant, slot_at=slot_a2).order_by("target_date"))
    assert len(rows_a2) == 3
    assert all(row.version == "open-blend-v5" for row in rows_a2)
    assert {row.status for row in rows_a2} == {"issued"}
    assert all(7 <= row.diagnostics["method"]["record_days"] < 180 for row in rows_a2)

    # (b) The whole year of weather is held -> the usual version.
    weather.clock.now = day_b - timedelta(hours=1)
    remaining = list(feed_plan(load, weather.clock.now).deliverable(load, weather.clock.now))
    assert len(remaining) > 5
    _seed_solar_items(plant, remaining[:-5], weather.clock.now - timedelta(minutes=5))
    weather.reconcile()
    before_b = len(weather.requests)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert len(weather.requests) == before_b + 5
    assert load.status == "active"
    assert load.entry_complete_at is not None

    _run_morning_slot(weather, day_b)
    slot_b = day_b.replace(second=0)
    rows_b = list(MethodIssue.objects.filter(plant=plant, slot_at=slot_b).order_by("target_date"))
    assert len(rows_b) == 3
    assert [row.target_date for row in rows_b] == [
        date(2026, 12, 10),
        date(2026, 12, 11),
        date(2026, 12, 12),
    ]
    for row in rows_b:
        assert row.version == "open-blend-v5-shared"
        assert row.status == MethodIssueStatus.ISSUED
        assert row.payloads is not None
        assert set(row.payloads) == {"15", "60"}
        assert row.payloads["60"]["limit_mw"] == 14.0
        assert row.payloads["60"]["energy_mwh"] > 0
        assert row.payloads["15"]["resolution_minutes"] == 15
        assert row.payloads["15"]["limit_mw"] == 14.0
        assert row.payloads["15"]["energy_mwh"] == row.payloads["60"]["energy_mwh"]
        assert row.diagnostics["method"]["meter_days"] >= 7
        assert row.diagnostics["method"]["analog_history_hours"] >= 400

    issued = issued_days(plant.pk, date(2026, 12, 10), date(2026, 12, 12), known_by=day_b)
    assert set(issued) == {date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 12)}
    assert all(entry.issue.version == "open-blend-v5-shared" for entry in issued.values())
    chosen = chosen_days(
        plant,
        date(2026, 12, 10),
        date(2026, 12, 12),
        now=day_b,
    )
    assert set(chosen) == {date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 12)}
    assert all(
        entry.issue is not None and entry.issue.version == "open-blend-v5-shared"
        for entry in chosen.values()
    )
# Run once beside this change.
