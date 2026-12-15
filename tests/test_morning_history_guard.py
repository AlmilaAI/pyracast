import hashlib
import math
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import DispatcherPhase, DispatcherStatus
from pyracast.hosted_weather.models import HostedRun, WeatherHistoryLoad, WeatherHistoryStatus
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import issue, weather_history_reconcile
from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.openmeteo import fetch as openmeteo_fetch
from pyracast.openmeteo.client import open_client
from pyracast.openmeteo.series import VARIABLES, Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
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
from tests.support.delivery_health import answering_broker
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.method_issues import recorded_access

pytestmark = pytest.mark.django_db(transaction=True)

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


def _install_transport(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> list[httpx.Request]:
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


def _make_tracker_site(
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
    approve_region(admin, region.pk, None, approved_at, verified_market_code=False)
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


def _seed_meter_days(
    plant: Plant,
    recorder: User,
    first_day: date,
    last_day: date,
    *,
    use_half_hour_pairs: bool = False,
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
                energy = round(min(80.0, 68.0 * curve * day_factor), 3)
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


def _seed_weather_history(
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
                _solar_point(first_hour + offset * HOUR, model.value) for offset in range(24)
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


def _mark_healthy_dispatcher(now: datetime) -> None:
    for phase in DispatcherPhase:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={
                "attempted_at": now,
                "succeeded_at": now,
                "last_error": "",
                "duration_ms": 1,
                "published": 0,
            },
        )


def _run_morning_schedule(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, *, start: datetime = REFERENCE + TICK
) -> MethodSlotJob:
    now = start
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    while job.status == SlotStatus.RETRY:
        now = job.available_at + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()
    return job


@pytest.mark.parametrize(
    ("meter_days", "expected_status"),
    [
        (0, MethodIssueStatus.SHORT_METER_HISTORY),
        (5, MethodIssueStatus.SHORT_METER_HISTORY),
        (10, MethodIssueStatus.SHORT_ANALOG_HISTORY),
    ],
    ids=["zero_meter", "five_days_meter", "ten_days_meter"],
)
def test_short_meter_history_makes_zero_weather_requests_across_schedule_reclaim_and_late_claim(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    meter_days: int,
    expected_status: MethodIssueStatus,
) -> None:
    received = _install_transport(monkeypatch, settings)
    answering_broker(monkeypatch)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = _make_tracker_site(label=f"short-{meter_days}")
    _seed_weather_history(39.0, 35.0, START, TODAY - DAY)
    if meter_days:
        _seed_meter_days(plant, member, TODAY - timedelta(days=meter_days), TODAY - DAY)

    # Initial check (05:40): 0 requests, stays scheduled on ordinary window schedule.
    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert received == []
    assert job.status == SlotStatus.RETRY
    assert job.available_at == WINDOW[1]

    # Simulate a transient error retry at WINDOW[0]: still 0 requests.
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.RETRY,
        last_error="transient",
        attempts=1,
        available_at=WINDOW[0] + timedelta(minutes=1),
    )
    now = WINDOW[0] + timedelta(minutes=1) + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert received == []
    assert job.status == SlotStatus.RETRY

    # Simulate interrupted lease reclaim at WINDOW[0] + 2m: still 0 requests, advances to WINDOW[1].
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status=SlotStatus.RUNNING,
        available_at=WINDOW[0] + timedelta(minutes=1),
        lease_token=uuid.uuid4(),
        lease_expires_at=WINDOW[0] + timedelta(minutes=2) - timedelta(seconds=1),
    )
    now = WINDOW[0] + timedelta(minutes=2) + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert received == []
    assert job.status == SlotStatus.RETRY

    # Finish the rest of the ordinary schedule (window end writes refusal rows, catch-ups re-check).
    while job.status == SlotStatus.RETRY:
        now = job.available_at + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()

    # Duplicate delivery after SUCCEEDED makes 0 requests.
    deliver_method_issue(job.pk)
    assert received == []
    assert (job.status, job.attempts) == (SlotStatus.SUCCEEDED, 0)

    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert [row.target_date for row in rows] == [TODAY, TOMORROW, AFTER]
    assert all(row.status == expected_status for row in rows)
    assert all(row.version == "open-blend-v4" for row in rows)
    coverage = rows[-1].diagnostics.get("history_coverage")
    assert coverage is not None
    assert coverage["stage"] == expected_status
    assert coverage["covered_daylight_hours"] == (110 if meter_days == 10 else None)
    assert coverage["member_meter_counts"] == [[meter_days, meter_days * 11]] * len(Member)
    from django.test import Client

    from pyracast.accounts.models import UserLanguagePreference
    from tests.support.api import verified_admin

    client = Client()
    client.force_login(member)
    base = f"/api/tenants/{plant.region.tenant_id}"
    reasons = client.get(f"{base}/sites/").json()["results"][0]["plant"]["parameters"][
        "forecast_reasons"
    ]
    if meter_days:
        assert reasons[0]["progress"] == {
            "basis": "preliminary",
            "as_of": TODAY.isoformat(),
            "meter_days": meter_days,
            "meter_hours": meter_days * 11,
            "required_meter_days": 7,
            "required_meter_hours": 40,
            "required_daylight_hours": 400,
            "daylight_hours": 110 if meter_days == 10 else None,
        }
        console, operator = verified_admin()
        for language, text in (
            ("en", "preliminary check, as of 10 December"),
            ("tr", "ön kontrol, 10 Aral\u0131k itibar\u0131yla"),
        ):
            UserLanguagePreference.objects.update_or_create(
                user=operator, defaults={"language": language}
            )
            listing = console.get("/admin/plants/?issue=plants_not_forecast_yet").content.decode()
            assert text in listing
            if meter_days == 10:
                hours = (
                    "110 / 400 gündüz saati" if language == "tr" else "110 of 400 daylight hours"
                )
                assert hours in listing
    else:
        assert reasons[0]["code"] == "no_production_data"
    for day in (TODAY - DAY, TODAY, TOMORROW, AFTER):
        data = client.get(
            f"{base}/regions/{plant.region_id}/plants/{plant.pk}/forecast/",
            {"date": day.isoformat()},
        ).json()
        assert data["forecast_reasons"] == (reasons if day >= TODAY else [])
    assert received == []
    checks = list(MethodCheck.objects.filter(job=job).order_by("check_at"))
    assert len(checks) == len(WINDOW) + len(CATCH_UP)
    assert all(check.runs == [] for check in checks)

    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["tomorrow_missing"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1

    # Separate plant claimed late after 09:25 UTC: writes TOMORROW & AFTER only (no TODAY), 0 calls.
    now = REFERENCE - HOUR
    late_member, _, _, _, late_plant = _make_tracker_site(
        label=f"late-{meter_days}", latitude=38.0, longitude=34.0
    )
    _seed_weather_history(38.0, 34.0, START, TODAY - DAY)
    if meter_days:
        _seed_meter_days(late_plant, late_member, TODAY - timedelta(days=meter_days), TODAY - DAY)
    late_at = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
    late_job = _run_morning_schedule(late_plant, monkeypatch, start=late_at)
    assert received == []
    assert (late_job.status, late_job.attempts) == (SlotStatus.SUCCEEDED, 0)
    late_rows = list(MethodIssue.objects.filter(plant=late_plant).order_by("target_date"))
    assert [row.target_date for row in late_rows] == [TOMORROW, AFTER]
    assert all(row.status == expected_status for row in late_rows)


def test_catch_up_fetches_and_issues_when_remaining_weather_history_arrives_at_08_00(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = _make_tracker_site(label="catchup-cross")
    _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
    # Only 18 days of weather held at 05:40 UTC -> < 400 analog hours.
    _seed_weather_history(39.0, 35.0, date(2026, 11, 22), TODAY - DAY)

    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)

    # Window (05:40..05:55) and early catch-ups (06:25..07:55): 0 requests, refusals at 05:55.
    for moment in (*WINDOW, *CATCH_UP[:4]):
        now = moment + TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()
        assert received == []
        assert job.status == SlotStatus.RETRY

    refusals = list(
        MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date")
    )
    assert len(refusals) == 3
    assert all(row.status == MethodIssueStatus.SHORT_ANALOG_HISTORY for row in refusals)
    assert job.available_at == CATCH_UP[4]  # 08:25 UTC

    # Remaining historical weather arrives at 08:00 UTC -> plant crosses the 400-hour threshold.
    arrival = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
    _seed_weather_history(39.0, 35.0, date(2026, 9, 20), date(2026, 11, 21), fetched_at=arrival)

    # 08:25 UTC catch-up fetches the 4 gate runs and issues open-blend-v4 for all 3 target days.
    now = CATCH_UP[4] + TICK
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert len(received) == 4
    assert (job.status, job.attempts) == (SlotStatus.SUCCEEDED, 0)
    issued = list(
        MethodIssue.objects.filter(plant=plant, slot_at=CATCH_UP[4]).order_by("target_date")
    )
    assert [row.target_date for row in issued] == [TODAY, TOMORROW, AFTER]
    assert all(row.status == MethodIssueStatus.ISSUED for row in issued)
    assert all(
        {"history_coverage", "history_progress"}.isdisjoint(row.diagnostics) for row in issued
    )
    assert all(row.version == "open-blend-v4" for row in issued)


@pytest.mark.parametrize(
    ("case", "expected_status"),
    [
        ("night_hours_only_under_400_daylight", MethodIssueStatus.SHORT_ANALOG_HISTORY),
        ("full_stop_outage_leaves_under_400", MethodIssueStatus.SHORT_ANALOG_HISTORY),
        ("history_from_narrows_under_400", MethodIssueStatus.SHORT_ANALOG_HISTORY),
        ("five_days_held_weather", MethodIssueStatus.SHORT_METER_HISTORY),
        ("eighteen_days_held_weather", MethodIssueStatus.SHORT_ANALOG_HISTORY),
        ("single_member_held_weather", MethodIssueStatus.SHORT_METER_HISTORY),
    ],
)
def test_filtered_meter_or_short_held_weather_makes_zero_requests(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    case: str,
    expected_status: MethodIssueStatus,
) -> None:
    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    history_from = TODAY - timedelta(days=15) if case == "history_from_narrows_under_400" else START
    member, _, tenant, region, plant = _make_tracker_site(
        label=case[:20], history_from=history_from
    )

    if case == "night_hours_only_under_400_daylight":
        # 25 days * 24h = 600 total meter hours, but only ~275 daylight hours (< 400).
        _seed_meter_days(plant, member, TODAY - timedelta(days=25), TODAY - DAY)
        _seed_weather_history(39.0, 35.0, START, TODAY - DAY)
    elif case == "full_stop_outage_leaves_under_400":
        _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        _seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY)
        outage_start, _ = local_day_bounds(date(2026, 9, 20), region.timezone)
        _, outage_end = local_day_bounds(TODAY - timedelta(days=16), region.timezone)
        save_incident(
            WorkspaceMember(member),
            tenant.pk,
            region.pk,
            plant.pk,
            kind="grid",
            title="Long plant stop",
            notes="",
            starts_at=outage_start,
            ends_at=outage_end,
            effect="plant_stopped",
            stations_out=[],
            available_dc_mw=None,
        )
    elif case == "history_from_narrows_under_400":
        _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        _seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY)
    elif case == "five_days_held_weather":
        _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        _seed_weather_history(39.0, 35.0, TODAY - timedelta(days=5), TODAY - DAY)
    elif case == "eighteen_days_held_weather":
        _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        _seed_weather_history(39.0, 35.0, TODAY - timedelta(days=18), TODAY - DAY)
    elif case == "single_member_held_weather":
        _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY)
        _seed_weather_history(
            39.0, 35.0, date(2026, 9, 20), TODAY - DAY, models=(Model.ICON_GLOBAL,)
        )

    job = _run_morning_schedule(plant, monkeypatch)
    assert received == []
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert len(rows) == 3
    assert all(row.status == expected_status for row in rows)


def test_horizon_boundary_fetches_when_later_target_day_reaches_threshold(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    member, _, _, _, plant = _make_tracker_site(label="horizon-edge")
    # At (39.0, 35.0) in Nov-Dec, each local day has 11 daylight hours:
    # 36 days ending TODAY - 2 (Dec 8) = 396 daylight hours (< 400 for TODAY),
    # plus TODAY - 1 (Dec 9) = 407 daylight hours (>= 400 for TOMORROW and AFTER).
    first = TODAY - timedelta(days=37)
    _seed_meter_days(plant, member, first, TODAY - DAY)
    _seed_weather_history(39.0, 35.0, first, TODAY - DAY)

    now = REFERENCE + TICK
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    deliver_method_issue(job.pk)

    assert len(received) == 4


@pytest.mark.parametrize("load_state", ["none", "queued", "stopped"])
def test_system_enrolled_plant_matches_person_enrolled_twin_and_shares_cell_runs(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, load_state: str
) -> None:
    received = _install_transport(monkeypatch, settings)
    monkeypatch.setattr(weather_history_reconcile, "_planner", weather_history_reconcile._Planner())

    enroll_at = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    now = enroll_at
    monkeypatch.setattr(timezone, "now", lambda: now)

    # Person-enrolled twin at cell A (39.0, 35.0).
    p_member, _, _, _, person_plant = _make_tracker_site(
        label=f"person-{load_state}",
        latitude=39.0,
        longitude=35.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=True,
    )
    _seed_meter_days(person_plant, p_member, date(2026, 9, 20), TODAY - DAY)
    _seed_weather_history(39.0, 35.0, date(2026, 9, 20), TODAY - DAY, fetched_at=enroll_at - HOUR)

    # System-enrolled twin at distinct cell B (38.0, 34.0) with identical weather/meter/elevation.
    s_member, _, _, s_region, sys_plant = _make_tracker_site(
        label=f"system-{load_state}",
        latitude=38.0,
        longitude=34.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=False,
    )
    _seed_meter_days(sys_plant, s_member, date(2026, 9, 20), TODAY - DAY)
    _seed_weather_history(38.0, 34.0, date(2026, 9, 20), TODAY - DAY, fetched_at=enroll_at - HOUR)

    # Second system-enrolled plant sharing cell B (38.0, 34.0).
    s2_member, _, _, _, sys_peer = _make_tracker_site(
        label=f"peer-{load_state}",
        latitude=38.0,
        longitude=34.0,
        approved_at=REFERENCE - 2 * DAY,
        enroll_person=False,
    )
    _seed_meter_days(sys_peer, s2_member, date(2026, 9, 20), TODAY - DAY)

    if load_state != "none":
        WeatherHistoryLoad.objects.create(
            plant=sys_plant,
            region_revision=s_region.revision,
            latitude=coordinate_decimal(38.0),
            longitude=coordinate_decimal(34.0),
            mode="paid",
            first_day=START,
            until=enroll_at - HOUR,
            production_days=[START],
            planned=10,
            status=(
                WeatherHistoryStatus.QUEUED
                if load_state == "queued"
                else WeatherHistoryStatus.STOPPED
            ),
            created_at=enroll_at - HOUR,
        )

    actors = register_actors(StubBroker())
    dict(phases(actors, enroll_at))["reconcile"]()
    assert PlantMethodFacts.objects.get(plant=sys_plant, revision=1).origin == "system"
    assert PlantMethodFacts.objects.get(plant=sys_peer, revision=1).origin == "system"

    now = REFERENCE + TICK
    dict(phases(actors, now))["method"]()

    person_job = MethodSlotJob.objects.get(plant=person_plant, slot_at=REFERENCE)
    sys_job = MethodSlotJob.objects.get(plant=sys_plant, slot_at=REFERENCE)
    peer_job = MethodSlotJob.objects.get(plant=sys_peer, slot_at=REFERENCE)

    deliver_method_issue(person_job.pk)
    person_reqs = [
        (r.url.params["models"], r.url.params.get("run"), r.url.params.get("forecast_hours"))
        for r in received
    ]
    received.clear()

    deliver_method_issue(sys_job.pk)
    sys_reqs = [
        (r.url.params["models"], r.url.params.get("run"), r.url.params.get("forecast_hours"))
        for r in received
    ]
    assert sys_reqs == person_reqs
    assert len(sys_reqs) == 4
    received.clear()

    # Peer plant in the same cell reuses stored target runs with 0 extra HTTP requests.
    deliver_method_issue(peer_job.pk)
    assert received == []

    for plant in (person_plant, sys_plant, sys_peer):
        rows = list(
            MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date")
        )
        assert [row.status for row in rows] == [MethodIssueStatus.ISSUED] * 3
        assert all(row.version == "open-blend-v4" for row in rows)


def _seed_live_shaped_tracker(label: str, *, latitude: float, longitude: float) -> Plant:
    member, _, tenant, region, plant = _make_tracker_site(
        label=label, latitude=latitude, longitude=longitude, enroll_person=True
    )
    _seed_meter_days(plant, member, date(2026, 9, 20), TODAY - DAY, use_half_hour_pairs=True)
    _seed_weather_history(latitude, longitude, date(2026, 9, 20), TODAY - DAY)
    outage_start, _ = local_day_bounds(TODAY - 5 * DAY, region.timezone)
    outage_end, _ = local_day_bounds(TODAY, region.timezone)
    save_incident(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        plant.pk,
        kind="panels",
        title="One block reduced",
        notes="",
        starts_at=outage_start,
        ends_at=outage_end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=60.0,
    )
    return plant


def _request_signature(request: httpx.Request) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    return (
        request.method,
        request.url.host,
        request.url.path,
        tuple(
            sorted(
                (key, value) for key, value in request.url.params.multi_items() if key != "apikey"
            )
        ),
    )


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    if isinstance(normalized.get("configuration"), dict):
        normalized["configuration"] = {
            key: value for key, value in normalized["configuration"].items() if key != "id"
        }
    if isinstance(normalized.get("provenance"), dict):
        normalized["provenance"] = {
            key: (
                len(value) if key == "incident_revision_ids" and isinstance(value, list) else value
            )
            for key, value in normalized["provenance"].items()
        }
    return normalized


def _normalize_scenario(scenario: dict[str, Any] | None) -> dict[str, Any] | None:
    if scenario is None:
        return None
    return {
        "evaluated_at": scenario["evaluated_at"],
        "status": scenario["status"],
        "incident_revision_count": len(scenario["incident_revision_ids"]),
        "incidents": [
            {
                key: value
                for key, value in incident.items()
                if key not in ("id", "incident_id", "revision_id")
            }
            for incident in scenario["incidents"]
        ],
        "result": _normalize_payload(scenario["result"]),
    }


def _issue_snapshot(plant: Plant) -> list[dict[str, Any]]:
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    return [
        {
            "target_date": row.target_date,
            "version": row.version,
            "status": row.status,
            "mode": row.mode,
            "origin": row.origin,
            "slot_at": row.slot_at,
            "reference_at": row.reference_at,
            "cutoff_at": row.cutoff_at,
            "payloads": (
                None
                if row.payloads is None
                else {res: _normalize_payload(body) for res, body in row.payloads.items()}
            ),
            "steps": row.steps,
            "stages": row.stages,
            "outage_scenarios": (
                None
                if row.outage_scenarios is None
                else {res: _normalize_scenario(body) for res, body in row.outage_scenarios.items()}
            ),
            "inputs": {
                key: (
                    len(value)
                    if key in ("weather_ids", "meter_snapshot_ids", "incident_revision_ids")
                    and isinstance(value, list)
                    else {
                        member: {k: v for k, v in meta.items() if k != "id"}
                        for member, meta in value.items()
                    }
                    if key == "target_runs" and isinstance(value, dict)
                    else value
                )
                for key, value in row.inputs.items()
            },
            "diagnostics": {
                key: value for key, value in row.diagnostics.items() if key != "compute_seconds"
            },
        }
        for row in rows
    ]


def test_live_shaped_tracker_requests_and_issues_stay_identical(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = _seed_live_shaped_tracker("live-shape", latitude=39.0, longitude=35.0)

    job = _run_morning_schedule(plant, monkeypatch)
    assert len(received) == 4
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert [(row.target_date, row.version, row.status) for row in rows] == [
        (TODAY, "open-blend-v4", MethodIssueStatus.ISSUED),
        (TOMORROW, "open-blend-v4", MethodIssueStatus.ISSUED),
        (AFTER, "open-blend-v4", MethodIssueStatus.ISSUED),
    ]
    for row in rows:
        prepared = prepare_recorded_issue(row)
        assert recorded_inputs_match(row, prepared)
        assert any(fact.dc_mw == 60.0 for fact in prepared.inputs.plant.facts_by_date)
        assert set(row.inputs["target_runs"]) == {member.value for member in Member}


def test_live_shaped_tracker_matches_zero_threshold_bypass(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS

    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)

    guarded = _seed_live_shaped_tracker("live-guarded", latitude=39.0, longitude=35.0)

    real_thresholds = issue.HISTORY_THRESHOLDS
    assert real_thresholds.min_history_hours > 0

    _run_morning_schedule(guarded, monkeypatch)
    guarded_reqs = [_request_signature(request) for request in received]
    guarded_snapshot = _issue_snapshot(guarded)
    assert len(guarded_reqs) == 4
    received.clear()

    call_command("flush", verbosity=0, interactive=False)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    bypassed = _seed_live_shaped_tracker("live-bypassed", latitude=39.0, longitude=35.0)
    monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    _run_morning_schedule(bypassed, monkeypatch)
    bypassed_reqs = [_request_signature(request) for request in received]
    bypassed_snapshot = _issue_snapshot(bypassed)

    assert guarded_reqs == bypassed_reqs
    assert guarded_snapshot == bypassed_snapshot


def test_live_shaped_tracker_refuses_when_threshold_exceeds_history(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    received = _install_transport(monkeypatch, settings)
    now = REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    plant = _seed_live_shaped_tracker("live-forced-refusal", latitude=39.0, longitude=35.0)

    monkeypatch.setattr(
        issue,
        "HISTORY_THRESHOLDS",
        replace(issue.HISTORY_THRESHOLDS, min_history_hours=10_000),
    )
    job = _run_morning_schedule(plant, monkeypatch)
    assert received == []
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=plant, slot_at=REFERENCE).order_by("target_date"))
    assert len(rows) == 3
    assert all(row.status == MethodIssueStatus.SHORT_ANALOG_HISTORY for row in rows)
