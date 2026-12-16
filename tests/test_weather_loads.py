import re
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from importlib import import_module, util
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from django.db import IntegrityError, connections, transaction
from django.db import connection as database
from django.db.models import Q
from django.test import override_settings
from django.urls import reverse
from django.utils.html import strip_tags

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.hosted_weather import plan
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRun, HostedRunRecheck, WeatherPurchaseAttempt
from pyracast.hosted_weather.plan import HistoryItem, Kind
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterCollection,
    MeterRequirement,
)
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.kinds import METHOD_ISSUE
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Row
from pyracast.plants.measurements import Measurement, select_plant_meter
from pyracast.plants.models import (
    CalibrationRun,
    CalibrationStatus,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    PlantSubmission,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    ObservationInput,
    change_production,
)
from pyracast.plants.training import run_calibration
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import correct_location
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.admin_setup import form_fields
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.meter_acquisition import install_store
from tests.support.meter_periods import collected
from tests.support.method_issues import enrol_capacity, fake_version
from tests.support.openmeteo import body
from tests.support.production_changes import edit
from tests.support.production_files import enter_observations
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    DECLARED_START,
    EVENING_MODELS,
    HOUR,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    ZONE,
    WeatherKey,
    WeatherScenario,
    addressed_to,
    complete_horizon,
    history_load,
    history_rows,
    midnight,
    request_key,
    seed_held,
    store_answer,
    verified_absence,
    weather_answer,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)

JUNE = date(2026, 6, 1)
GATE_DAY = midnight(TODAY)
RECENT_START = TODAY - 30 * DAY
REFUSED_RUN = {"error": True, "reason": "No archived run for this initialization"}
RECHECK_INTERVAL = 30 * DAY


def _quote(plant: Plant, now: datetime) -> Any:
    name = "pyracast.method_forecasts.weather_history_planning"
    assert util.find_spec(name) is not None, "Expose the database-only weather history quote."
    return import_module(name).quote_weather_history(plant, now)


def _quote_has(quote: Any, key: WeatherKey) -> bool:
    return any(
        (item.model, item.kind, item.window.start) == (key.model, key.kind, key.first_hour)
        for item in quote.keys
    )


def _member(plant: Plant) -> Member:
    return Member(Membership.objects.get(tenant_id=plant.region.tenant_id).user)


def _record_day(plant: Plant, day: date, *, quality: str = "valid") -> list[int]:
    first = datetime.combine(day, datetime.min.time(), ZONE).astimezone(UTC)
    assert plant.current_configuration_id is not None
    result = enter_observations(
        _member(plant),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[
            ObservationInput(first + hour * HOUR, first + (hour + 1) * HOUR, 1, quality)
            for hour in range(24)
        ],
    )
    assert result["count"] == 24
    calibration_ids = CalibrationRun.objects.filter(
        plant=plant, status=CalibrationStatus.PENDING
    ).values_list("pk", flat=True)
    for run_id in calibration_ids:
        assert run_calibration(run_id)
    return result["ids"]


def _facts(weather: WeatherScenario, plant: Plant, first: date) -> None:
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        altitude_m=1000,
        recorded_at=weather.clock.now,
        history_from=first,
        actor=weather.admin,
        reason="Dated facts at the approved point",
    )


def _annual_plant(
    weather: WeatherScenario,
    *,
    name: str = "Annual plant",
    longitude: float = 35,
    measured: bool = True,
) -> Plant:
    plant = weather.plant(name, longitude=longitude)
    weather.connect(plant, measured=measured)
    return plant


def _new_load(weather: WeatherScenario, plant: Plant) -> Any:
    weather.reconcile()
    return weather.loads(plant).get()


def _allowance(now: datetime) -> int:
    month = now.astimezone(UTC).date().replace(day=1)
    return (
        history_rows("WeatherHistoryAllowance")
        .filter(month=month)
        .values_list("calls", flat=True)
        .first()
        or 0
    )


@pytest.mark.parametrize(
    ("evidence", "first", "planned"),
    [
        ("annual", date(2025, 12, 10), 1984),
        ("without-overlap", date(2026, 1, 1), 1896),
        ("realtime", date(2026, 9, 11), 556),
        ("capacity", JUNE, 1168),
        ("production-start", JUNE, 1168),
        ("facts", JUNE, 1168),
        ("old-facts", ANNUAL_FLOOR, 1984),
    ],
)
def test_weather_plan_intersects_production_and_pins_the_quote(
    weather: WeatherScenario, evidence: str, first: date, planned: int
) -> None:
    plant = weather.plant(
        first=JUNE if evidence in {"capacity", "production-start"} else DECLARED_START,
        production_start=JUNE if evidence == "production-start" else DECLARED_START,
    )
    source = weather.connect(plant, settlement=evidence != "realtime")
    if evidence in {"capacity", "old-facts", "facts"}:
        _facts(weather, plant, JUNE if evidence == "facts" else DECLARED_START)
    if evidence == "capacity":
        enrol_capacity(
            plant,
            weather.admin,
            AS_OF,
            (Row(1, JUNE, 100, 130), Row(2, date(2026, 11, 1), 110, 145)),
        )
    if evidence == "production-start":
        assert not EpiasCollectionJob.objects.filter(
            connection=source, target_date__lt=JUNE
        ).exists()
    elif evidence != "realtime":
        december = EpiasCollectionJob.objects.get(
            connection=source,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            target_date=date(2025, 12, 1),
        )
        assert december.period_end_day == date(2025, 12, 31)
        if evidence == "without-overlap":
            december_jobs = EpiasCollectionJob.objects.filter(
                Q(source_kind=EpiasSourceKind.REALTIME_GENERATION) | Q(pk=december.pk),
                connection=source,
                target_date__year=2025,
                target_date__month=12,
            )
            EpiasSnapshot.objects.filter(job__in=december_jobs).delete()
            december_jobs.delete()
    quote = _quote(plant, AS_OF)
    assert (quote.first_day, quote.planned) == (first, planned)
    assert all(item.kind in {"fixed_24h", "single_run"} for item in quote.keys)
    weather.reconcile()
    weather.reconcile()
    load = weather.loads(plant).get()
    assert plant.region.approved_binding_id is None
    assert (load.first_day, load.until, load.created_at, load.planned) == (
        first,
        AS_OF.replace(second=0),
        AS_OF,
        planned,
    )
    assert (load.mode, load.region_revision, load.calls) == ("paid", plant.region.revision, 0)
    assert weather.requests == []


@pytest.mark.parametrize(
    ("hour", "minute", "second", "expected_models", "planned"),
    [
        (4, 59, 59, (), 1980),
        (5, 0, 0, (Model.ICON_GLOBAL,), 1981),
        (5, 0, 5, (Model.ICON_GLOBAL,), 1981),
        (5, 29, 59, (Model.ICON_GLOBAL,), 1981),
        (5, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 1982),
        (6, 29, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 1982),
        (6, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 1983),
        (7, 59, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 1983),
        (8, 0, 0, MIDNIGHT_MODELS, 1984),
    ],
)
def test_quote_admits_only_published_midnight_runs(
    weather: WeatherScenario,
    hour: int,
    minute: int,
    second: int,
    expected_models: tuple[Model, ...],
    planned: int,
) -> None:
    weather.clock.now = AS_OF.replace(hour=hour, minute=minute, second=second)
    plant = _annual_plant(weather)
    quote = _quote(plant, weather.clock.now)
    assert quote.planned == planned
    assert {
        model for model in MIDNIGHT_MODELS if _quote_has(quote, WeatherKey(model, GATE_DAY))
    } == set(expected_models)
    assert weather.requests == []


@pytest.mark.parametrize(
    "evidence",
    [
        "no-source",
        "eic-only",
        "fixed",
        "stale",
        "zone",
        "old-jobs",
        "wrong-source",
        "open-wrong-source",
        "configuration-zone",
        "unusable",
        "superseded",
        "inconsistent-capacity",
    ],
)
def test_weather_history_needs_current_approved_tracking_and_production(
    weather: WeatherScenario, evidence: str
) -> None:
    plant = weather.plant(
        mounting="fixed" if evidence == "fixed" else "tracking",
        eic="40X000000000001R" if evidence == "eic-only" else "",
        reference_days=(TODAY - DAY,) if evidence in {"unusable", "superseded"} else (),
    )
    if evidence in {
        "fixed",
        "stale",
        "zone",
        "old-jobs",
        "wrong-source",
        "open-wrong-source",
        "configuration-zone",
        "inconsistent-capacity",
    }:
        link = weather.connect(plant, measured=evidence != "open-wrong-source")
        if evidence == "old-jobs":
            EpiasCollectionJob.objects.filter(connection=link).update(connection_revision=2)
        elif evidence in {"wrong-source", "open-wrong-source"}:
            MeterCollection.objects.filter(metersubscription__connection=link).update(
                provider_plant_id=1
            )
            EpiasCollectionJob.objects.filter(connection=link).update(
                provider_plant={"id": 1, "eic": "replaced"}
            )
        elif evidence == "configuration-zone":
            assert plant.current_configuration_id is not None
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
                timezone="UTC"
            )
        elif evidence == "stale":
            Region.objects.filter(pk=plant.region_id).update(revision=2)
        elif evidence == "zone":
            Region.objects.filter(pk=plant.region_id).update(timezone="UTC")
            assert plant.current_configuration_id is not None
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
                timezone="UTC"
            )
        elif evidence == "inconsistent-capacity":
            enrol_capacity(plant, weather.admin, AS_OF, (Row(1, DECLARED_START - DAY, 100, 130),))
        plant.refresh_from_db()
    if evidence == "unusable":
        _record_day(plant, TODAY - DAY, quality="invalid")
    elif evidence == "superseded":
        first = datetime.combine(TODAY - DAY, datetime.min.time(), ZONE)
        identifiers = _record_day(plant, TODAY - DAY)
        assert plant.current_configuration_id is not None
        change_production(
            _member(plant),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="MWh",
            changes=[
                edit(first + hour * HOUR, revision_id=revision, quality="invalid")
                for hour, revision in enumerate(identifiers)
            ],
        )
    assert _quote(plant, AS_OF).planned == 0
    weather.reconcile()
    assert not weather.loads(plant).exists()
    assert weather.requests == []


def test_manual_days_leave_gaps_and_paid_held_runs_are_shared(weather: WeatherScenario) -> None:
    first, last = TODAY - 14 * DAY, TODAY - DAY
    plant = weather.plant(reference_days=(first, last))
    _record_day(plant, first)
    _record_day(plant, last)
    gap = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - 7 * DAY))
    quote = _quote(plant, AS_OF)
    assert quote.first_day == first
    assert quote.planned > 0
    assert not _quote_has(quote, gap)
    load = _new_load(weather, plant)
    assert (load.first_day, load.planned) == (first, quote.planned)

    second = weather.plant("Second workspace", reference_days=(first, last))
    _record_day(second, first)
    _record_day(second, last)
    named = {WeatherKey(item.model, item.window.start, item.kind) for item in quote.keys}
    seed_held(plant, named, mode="free")
    assert _quote(second, AS_OF).planned == quote.planned
    seed_held(plant, named)
    weather.reconcile()
    weather.reconcile()
    assert _quote(second, AS_OF).planned == 0
    assert not weather.loads(second).exists()


def test_reapproval_quotes_production_at_the_reviewed_point(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.plants.parameters import declaration
    from tests.support.plant_operations import set_plant_inverter

    plant = _annual_plant(weather)
    set_plant_inverter(plant, 100.0)
    seed_held(plant, complete_horizon(ANNUAL_FLOOR))
    assert _quote(plant, AS_OF).planned == 0
    correct_location(
        Platform(weather.admin),
        plant.region_id,
        expected_revision=plant.region.revision,
        latitude=39,
        longitude=36,
        reason="Correct the recorded location",
    )
    plant = revise_plant(
        _member(plant),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=DECLARED_START - DAY,
            measurement_basis="net_export",
        ),
    )
    record = declaration(plant)
    assert isinstance(record, PlantSubmission)
    assert plant.region.status == RegionStatus.PENDING
    quote = quote_weather_history(plant, AS_OF, approval=record)
    assert (quote.first_day, quote.planned) == (ANNUAL_FLOOR, 1984)
    assert not weather.loads(plant).exists()
    assert weather.requests == []
    approve_region(weather.admin, plant.region_id, None, AS_OF, verified_market_code=False)
    plant.refresh_from_db()
    load = _new_load(weather, plant)
    assert (load.first_day, load.planned) == (quote.first_day, quote.planned)
    assert weather.requests == []


def test_weather_waits_until_the_first_current_meter_day(weather: WeatherScenario) -> None:
    plant = weather.plant()
    link = weather.connect(plant, measured=False)
    jobs = EpiasCollectionJob.objects.filter(connection=link)
    MeterRequirement.objects.filter(epiascollectionjob__in=jobs).update(status="failed")
    jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION).update(
        status=EpiasJobStatus.FAILED
    )
    jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION).update(
        status=EpiasJobStatus.SUPERSEDED
    )
    weather.reconcile()
    assert "Waiting for production data" in weather.page(plant)
    assert not weather.loads(plant).exists()
    assert _allowance(AS_OF) == 0
    collected(
        jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION, target_date=TODAY - DAY),
        weather.clock.now,
    )
    load = _new_load(weather, plant)
    assert (load.first_day, load.created_at, load.calls) == (TODAY - DAY, AS_OF, 0)
    assert weather.requests == []


def test_weather_reuses_meter_days_until_a_committed_correction(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts import weather_history_eligibility as eligibility

    day = TODAY - DAY
    plant = weather.plant(reference_days=(day,))
    identifiers = _record_day(plant, day)
    missing = {
        WeatherKey(Model.ICON_GLOBAL, midnight(TODAY)),
        WeatherKey(Model.GFS_GLOBAL, midnight(TODAY)),
    }
    seed_held(
        plant,
        {WeatherKey(item.model, item.window.start, item.kind) for item in _quote(plant, AS_OF).keys}
        - missing,
    )
    load = _new_load(weather, plant)
    assert load.planned == 2
    scans = 0

    def count_scan(*args: Any, **kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return select_plant_meter(*args, **kwargs)

    def correct_measurements() -> None:
        first = datetime.combine(day, datetime.min.time(), ZONE)
        assert plant.current_configuration_id is not None
        change_production(
            _member(plant),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            configuration_id=plant.current_configuration_id,
            unit="MWh",
            changes=[
                edit(first + hour * HOUR, revision_id=revision, quality="invalid")
                for hour, revision in enumerate(identifiers)
            ],
        )

    def respond(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 2:
            committed_elsewhere(correct_measurements)
        return weather_answer(request)

    weather.monkeypatch.setattr(eligibility, "select_plant_meter", count_scan)
    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF)) == ("cancelled", 2, 2)
    assert len(weather.requests) == 2
    first_request, second_request = [request_key(request) for _, request in weather.requests]
    assert HostedRun.objects.filter(
        model=first_request.model, first_hour=first_request.first_hour
    ).exists()
    assert HostedRun.objects.filter(
        model=second_request.model, first_hour=second_request.first_hour
    ).exists()
    assert scans <= 2


def test_weather_recomputes_meter_days_after_eviction_and_rollback(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts import weather_history_eligibility as eligibility

    first_day, second_day = TODAY - 2 * DAY, TODAY - DAY
    first = weather.plant("First meter", reference_days=(first_day,))
    second = weather.plant("Second meter", longitude=36, reference_days=(second_day,))
    _record_day(first, first_day)
    _record_day(second, second_day)
    scans: list[int] = []

    def count_scan(
        plant: Plant,
        start: datetime,
        end: datetime,
        cutoff: datetime,
        *,
        measurement_basis: str | None = None,
        snapshot_ids: list[int] | None = None,
    ) -> tuple[list[Measurement], int]:
        scans.append(plant.pk)
        return select_plant_meter(
            plant,
            start,
            end,
            cutoff,
            measurement_basis=measurement_basis,
            snapshot_ids=snapshot_ids,
        )

    def read_days(plant: Plant, *, remember: bool = False) -> frozenset[date]:
        if remember:
            plant = Plant.objects.select_for_update().get(pk=plant.pk)
        site = eligibility.history_site(plant, AS_OF)
        assert site is not None
        evidence = eligibility.meter_evidence(plant, site, AS_OF)
        return eligibility.memoized_manual_days(plant, site, evidence, AS_OF, remember=remember)

    weather.monkeypatch.setattr(eligibility, "MAX_CACHED_METER_WINDOWS", 1)
    weather.monkeypatch.setattr(eligibility, "_manual_day_cache", OrderedDict())
    weather.monkeypatch.setattr(eligibility, "select_plant_meter", count_scan)

    with transaction.atomic():
        assert read_days(first, remember=True) == {first_day}
    assert read_days(first) == {first_day}
    assert scans == [first.pk]

    with transaction.atomic():
        assert read_days(second, remember=True) == {second_day}
    with transaction.atomic():
        assert read_days(first, remember=True) == {first_day}
        transaction.set_rollback(True)
    assert scans == [first.pk, second.pk, first.pk]

    assert read_days(second) == {second_day}
    assert read_days(first) == {first_day}
    assert scans == [first.pk, second.pk, first.pk, first.pk]


def test_weather_delivery_buys_recent_keys_first_and_paces_each_slice(
    weather: WeatherScenario,
) -> None:
    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    for _ in range(10):
        before = len(weather.requests)
        weather.slice(load.pk)
        assert len(weather.requests) - before == 20
    first_twenty = [request_key(request) for _, request in weather.requests[:20]]
    expected = [
        WeatherKey(model, GATE_DAY - offset * DAY + hour * HOUR)
        for offset, hour, models in (
            (0, 0, MIDNIGHT_MODELS),
            (1, 18, EVENING_MODELS),
            (1, 0, MIDNIGHT_MODELS),
            (2, 18, EVENING_MODELS),
            (2, 0, MIDNIGHT_MODELS),
            (3, 18, EVENING_MODELS),
            (3, 0, MIDNIGHT_MODELS[:2]),
        )
        for model in models
    ]
    assert first_twenty == expected
    assert [started for started, _ in weather.requests[:20]] == [
        AS_OF + index * SECOND for index in range(20)
    ]
    recent = complete_horizon(RECENT_START)
    assert len(recent) == 196
    observed = [request_key(request) for _, request in weather.requests]
    assert set(observed[:196]) == recent
    assert recent.isdisjoint(observed[196:])
    assert all(request.method == "GET" for _, request in weather.requests)
    load.refresh_from_db()
    assert (load.calls, _allowance(AS_OF)) == (200, 200)


@pytest.mark.parametrize("boundary", ["remaining-lease", "latest-start"])
def test_weather_delivery_checks_time_again_after_claim(
    weather: WeatherScenario, boundary: str
) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def advance_after_claim(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            sql.startswith("UPDATE")
            and load._meta.db_table in sql
            and params
            and "loading" in params
        ):
            if boundary == "remaining-lease":
                weather.clock.now += timedelta(seconds=245)
            else:
                weather.clock.seconds += 100
        return result

    with database.execute_wrapper(advance_after_claim):
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, load.failures) == ("queued", 0, 0)
    assert weather.requests == []


def test_weather_delivery_yields_on_the_morning_boundary(weather: WeatherScenario) -> None:
    load = _new_load(weather, _annual_plant(weather))
    weather.clock.now = AS_OF.replace(hour=5, minute=24, second=59) + DAY
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=50) + DAY

    def slow_answer(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=10))
        return weather_answer(request)

    weather.answer = slow_answer
    weather.deliver(load.pk)
    assert len(weather.requests) <= 1
    assert all(
        started < AS_OF.replace(hour=5, minute=30, second=0) + DAY
        for started, _ in weather.requests
    )
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("queued", 0, len(weather.requests))


def test_expired_weather_worker_stores_the_answer_and_cannot_start_again(
    weather: WeatherScenario,
) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def lose_lease(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=301))
        return weather_answer(request)

    weather.answer = lose_lease
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    assert HostedRun.objects.count() == 1
    load.refresh_from_db()
    assert (load.calls, load.failures, _allowance(AS_OF)) == (1, 0, 1)


def _dispatch_slice(weather: WeatherScenario) -> int:
    (message,) = weather.publish()
    assert message.actor_name == "load_weather_history"
    (identifier,) = message.args
    weather.deliver(identifier)
    return int(identifier)


def _settle_caps(weather: WeatherScenario) -> None:
    for _ in range(2):
        messages = weather.publish()
        if messages:
            (message,) = messages
            weather.deliver(message.args[0])


def test_weather_per_load_limit_resumes_the_same_load_after_an_increase(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    plant = _annual_plant(weather)
    weather.limits(100, 10000)
    load = _new_load(weather, plant)
    assert load.planned == 1984
    for _ in range(5):
        weather.slice(load.pk)
    _settle_caps(weather)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "limit",
        100,
        100,
        100,
    )
    weather.clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    assert weather.publish() == []
    assert _allowance(weather.clock.now) == 0
    weather.limits(2500, 10000)
    assert weather_history_progress(plant, weather.clock.now).state == "queued"
    weather.slice(load.pk)
    assert weather.loads(plant).get().pk == load.pk
    assert weather.loads(plant).get().calls == 120
    assert _allowance(weather.clock.now) == 20


def test_weather_monthly_allowance_matches_every_send_and_resets_at_utc_month(
    weather: WeatherScenario,
) -> None:
    weather.limits(100, 150)
    first = _annual_plant(weather, name="First plant")
    one = _new_load(weather, first)
    second = _annual_plant(weather, name="Second plant", longitude=36)
    two = _new_load(weather, second)
    assert _allowance(AS_OF) == 0

    def check_commit(request: httpx.Request) -> httpx.Response:
        assert not database.in_atomic_block
        owner = first if addressed_to(first, request) else second
        used, calls = committed_elsewhere(
            lambda: (_allowance(AS_OF), weather.loads(owner).get().calls)
        )
        assert used == len(weather.requests)
        assert calls == sum(addressed_to(owner, sent) for _, sent in weather.requests)
        if calls == (74 if owner.pk == first.pk else 75):
            weather.clock.advance(100 * SECOND)
        return weather_answer(request)

    weather.answer = check_commit
    for _ in range(8):
        _dispatch_slice(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert (one.calls, two.calls, _allowance(AS_OF)) == (74, 75, 149)
    _race_weather_publications(weather)
    (final,) = weather.messages()
    weather.deliver(final.args[0])
    _settle_caps(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert one.calls + two.calls == _allowance(AS_OF) == len(weather.requests) == 150
    assert (one.status, two.status) == ("limit", "limit")
    assert history_rows("WeatherHistoryAllowance").count() == 1
    weather.clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    weather.answer = weather_answer
    for _ in range(2):
        _dispatch_slice(weather)
    assert _allowance(weather.clock.now) == 40
    assert _allowance(AS_OF) == 150


def test_history_waits_through_the_final_minute_of_the_utc_month(weather: WeatherScenario) -> None:
    weather.limits(1, 1)
    load = _new_load(weather, _annual_plant(weather))
    midnight_utc = datetime(2027, 1, 1, tzinfo=UTC)
    weather.clock.now = midnight_utc - timedelta(seconds=60)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(weather.clock.now)) == ("queued", 0, 0)
    assert weather.requests == []
    weather.clock.now = midnight_utc
    weather.slice(load.pk)
    assert [at for at, _ in weather.requests] == [midnight_utc]
    assert _allowance(midnight_utc) == 1


def test_a_month_rollover_before_handoff_refunds_the_original_month(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.openmeteo import fetch
    from pyracast.openmeteo.client import open_client

    weather.limits(1, 1)
    first = _new_load(weather, _annual_plant(weather))
    second = _new_load(weather, _annual_plant(weather, name="Second plant", longitude=36))
    next_month = datetime(2027, 1, 1, tzinfo=UTC)
    weather.clock.now = next_month - timedelta(seconds=61)

    def open_at_midnight(transport: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        client = open_client(transport or httpx.MockTransport(weather.transport), **hooks)
        weather.clock.now = next_month
        return client

    with monkeypatch.context() as rollover:
        rollover.setattr(fetch, "open_client", open_at_midnight)
        weather.slice(first.pk)
    assert not weather.requests
    assert (_allowance(next_month - SECOND), _allowance(next_month)) == (0, 0)
    weather.slice(second.pk)
    assert len(weather.requests) == 1
    assert (_allowance(next_month - SECOND), _allowance(next_month)) == (0, 1)


@pytest.mark.parametrize("statement", ["SELECT", "UPDATE"], ids=["lock-allowance", "charge-call"])
@pytest.mark.parametrize("boundary", ["guard", "new-month", "full-new-month"])
def test_history_admission_rechecks_the_month_while_spending(
    weather: WeatherScenario, statement: str, boundary: str
) -> None:
    weather.limits(1, 1)
    load = _new_load(weather, _annual_plant(weather))
    next_month = datetime(2027, 1, 1, tzinfo=UTC)
    before_guard = next_month - 61 * SECOND
    weather.clock.now = before_guard
    allowances = history_rows("WeatherHistoryAllowance")
    if boundary == "full-new-month":
        allowances.create(month=next_month.date(), calls=1)

    def advance_during_admission(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            weather.clock.now == before_guard
            and sql.startswith(statement)
            and allowances.model._meta.db_table in sql
            and (statement == "UPDATE" or "FOR UPDATE" in sql)
        ):
            weather.clock.advance(SECOND if boundary == "guard" else 61 * SECOND)
        return result

    with database.execute_wrapper(advance_during_admission):
        weather.slice(load.pk)
    load.refresh_from_db()
    assert _allowance(before_guard) == 0
    assert _allowance(next_month) == (0 if boundary == "guard" else 1)
    if boundary == "new-month":
        assert load.calls == 1
        assert [at for at, _ in weather.requests] == [next_month]
    else:
        assert (load.calls, load.status) == (0, "queued" if boundary == "guard" else "limit")
        assert weather.requests == []


def test_weather_reservation_observes_a_concurrently_lowered_limit(
    weather: WeatherScenario,
) -> None:
    weather.limits(1, 150)
    load = _new_load(weather, _annual_plant(weather))
    weather.slice(load.pk)
    weather.limits(100, 150)
    assert len(weather.publish()) == 1
    behind_open_transaction(lambda: weather.limits(1, 150), lambda: weather.deliver(load.pk))
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == ("limit", 1, 1, 1)


@pytest.mark.parametrize(
    ("kind", "first_hour", "duration"),
    [
        pytest.param("fixed_48h", midnight(date(2026, 4, 3)), DAY, id="retired-fixed-lead"),
        pytest.param("single_run", GATE_DAY - 6 * HOUR, 3 * DAY, id="unsupported-icon-cycle"),
        pytest.param("single_run", GATE_DAY, DAY, id="short-named-window"),
        pytest.param("single_run", GATE_DAY + DAY, 3 * DAY, id="after-horizon"),
    ],
)
def test_weather_reservation_skips_keys_outside_the_purchase_inventory(
    weather: WeatherScenario, kind: Kind, first_hour: datetime, duration: timedelta
) -> None:
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )

    load = _new_load(weather, _annual_plant(weather))
    token = uuid4()
    weather.loads(load.plant).filter(pk=load.pk).update(
        status="loading", lease_token=token, lease_expires_at=AS_OF + 300 * SECOND
    )
    item = HistoryItem(
        Model.ICON_GLOBAL,
        kind,
        first_hour if kind == "single_run" else None,
        HourWindow(first_hour, first_hour + duration),
    )

    assert reserve_weather_call(load.pk, token, item, now=lambda: AS_OF) is ReservationDecision.SKIP
    load.refresh_from_db()
    assert load.calls == 0
    assert _allowance(AS_OF) == 0
    assert not history_rows("WeatherHistoryAllowance").exists()
    assert weather.requests == []


def _race_weather_publications(weather: WeatherScenario) -> None:
    rendezvous = Barrier(2, timeout=10)

    def dispatch() -> None:
        try:
            rendezvous.wait()
            weather.phase("background")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(dispatch) for _ in range(2)]
        for contender in contenders:
            contender.result(timeout=20)


def test_weather_dispatchers_share_one_first_month_reservation(weather: WeatherScenario) -> None:
    weather.limits(1, 1)
    first = _new_load(weather, _annual_plant(weather, name="First month plant"))
    other = _new_load(weather, _annual_plant(weather, name="Other month plant", longitude=36))
    _race_weather_publications(weather)
    (message,) = weather.messages()
    assert message.args[0] in {first.pk, other.pk}
    weather.deliver(message.args[0])
    _settle_caps(weather)
    assert [row.calls for row in history_rows("WeatherHistoryAllowance")] == [1]
    assert len(weather.requests) == 1


@pytest.mark.parametrize(
    ("admission_time", "monthly_limit", "starting_calls", "prior_month_full", "second_delay"),
    [
        pytest.param(AS_OF, 150, (0, 0), False, 0, id="first-reservation"),
        pytest.param(AS_OF, 150, (74, 75), False, 0, id="last-reservation"),
        pytest.param(datetime(2027, 1, 1, tzinfo=UTC), 1, (0, 0), True, 0, id="new-month"),
        pytest.param(
            datetime(2026, 12, 31, 23, 58, 59, tzinfo=UTC), 1, (0, 0), False, 61, id="both-months"
        ),
    ],
)
def test_weather_reservation_serializes_distinct_plant_leases_in_one_utc_month(
    weather: WeatherScenario,
    admission_time: datetime,
    monthly_limit: int,
    starting_calls: tuple[int, int],
    prior_month_full: bool,
    second_delay: int,
) -> None:
    weather.limits(min(100, monthly_limit), monthly_limit)
    first = _new_load(weather, _annual_plant(weather, name="West plant"))
    second = _new_load(weather, _annual_plant(weather, name="East plant", longitude=36))
    allowances = history_rows("WeatherHistoryAllowance")
    if prior_month_full:
        allowances.create(
            month=(admission_time - SECOND).date().replace(day=1), calls=monthly_limit
        )
    if used := sum(starting_calls):
        allowances.create(month=admission_time.date().replace(day=1), calls=used)
    leases = [(first.pk, uuid4()), (second.pk, uuid4())]
    for (identifier, token), calls in zip(leases, starting_calls, strict=True):
        history_rows("WeatherHistoryLoad").filter(pk=identifier).update(
            status="loading",
            lease_token=token,
            lease_expires_at=admission_time + 300 * SECOND,
            calls=calls,
            attempts=1,
        )
    name = "pyracast.method_forecasts.weather_history_reservations"
    assert util.find_spec(name) is not None, "Reserve weather spending in a database transaction."
    reserve_weather_call = import_module(name).reserve_weather_call
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_DAY, HourWindow(GATE_DAY, GATE_DAY + 3 * DAY)
    )
    rendezvous = Barrier(2, timeout=10)

    def reserve(identifier: int, token: UUID, at: datetime) -> None:
        try:
            rendezvous.wait()
            reserve_weather_call(identifier, token, item, now=lambda: at)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        times = (admission_time, admission_time + second_delay * SECOND)
        contenders = [
            pool.submit(reserve, *lease, at) for lease, at in zip(leases, times, strict=True)
        ]
        for contender in contenders:
            contender.result(timeout=20)
    first.refresh_from_db()
    second.refresh_from_db()
    if second_delay:
        assert (first.calls, second.calls) == (1, 1)
        assert list(allowances.order_by("month").values_list("month", "calls")) == [
            (at.date().replace(day=1), 1) for at in times
        ]
        assert weather.requests == []
        return
    assert allowances.count() == (2 if prior_month_full else 1)
    if prior_month_full:
        assert _allowance(admission_time - SECOND) == monthly_limit
    assert first.calls + second.calls == _allowance(admission_time) == min(monthly_limit, used + 2)
    if monthly_limit - used == 1:
        west, east = starting_calls
        assert (first.calls, second.calls) in {(west + 1, east), (west, east + 1)}
        assert [first.status, second.status].count("limit") == 1
    else:
        assert (first.calls, second.calls) == (1, 1)
    assert weather.requests == []


class InterruptedDeliveryError(BaseException):
    pass


def _retry(weather: WeatherScenario, plant: Plant) -> None:
    name = "pyracast.method_forecasts.weather_history_operations"
    assert util.find_spec(name) is not None, (
        "Expose the authorized weather history Retry operation."
    )
    import_module(name).retry_weather_history(
        Platform(weather.admin), plant.region.tenant_id, plant.pk, weather.clock.now
    )


@pytest.mark.parametrize("failure", ["stop", "reset", "reset-at-cap"])
def test_weather_transient_faults_retry_exactly_once_per_delivery(
    weather: WeatherScenario, failure: str
) -> None:
    load = _new_load(weather, _annual_plant(weather))
    weather.answer = lambda _: httpx.Response(503)
    for count, minutes in enumerate((1, 5, 15, 60, 60), start=1):
        started = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, load.calls) == (count, count)
        due = started + timedelta(minutes=minutes)
        assert load.next_attempt_at == due
        weather.clock.now = due - SECOND
        assert weather.publish() == []
        assert len(weather.requests) == count
        weather.clock.now = due
    if failure == "stop":
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.stop_reason, load.calls) == ("stopped", "provider_unavailable", 6)
        assert delivery_health(weather.clock.now).alarms["weather_history_stopped"] == 1
    else:
        limited = failure == "reset-at-cap"
        if limited:
            weather.limits(6, 10000)
        weather.answer = weather_answer
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.status, load.failures, load.calls) == (
            ("limit", 0, 6) if limited else ("queued", 0, 25)
        )
        successful_calls = load.calls
        if limited:
            weather.limits(2500, 10000)
        weather.answer = lambda _: httpx.Response(503)
        next_start = weather.clock.now
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.failures, load.calls, load.next_attempt_at) == (
            1,
            successful_calls + 1,
            next_start + 60 * SECOND,
        )
    assert _allowance(AS_OF) == len(weather.requests) == load.calls


def test_weather_retry_after_503_delays_only_its_load(weather: WeatherScenario) -> None:
    failing = _annual_plant(weather, name="Rate limited plant")
    load = _new_load(weather, failing)
    weather.answer = lambda _: httpx.Response(503)
    weather.slice(load.pk)
    weather.clock.advance(60 * SECOND)
    weather.answer = lambda _: httpx.Response(503, headers={"Retry-After": "75"})
    started = weather.clock.now
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.failures, load.calls, load.next_attempt_at) == (2, 2, started + 75 * SECOND)
    neighbor = _new_load(weather, _annual_plant(weather, name="Other plant", longitude=36))
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    assert _allowance(AS_OF) == 22
    assert load.next_attempt_at > weather.clock.now


def test_weather_429_holds_existing_and_new_loads_until_retry_after(
    weather: WeatherScenario,
) -> None:
    first = _new_load(weather, _annual_plant(weather, name="First plant"))
    second = _new_load(weather, _annual_plant(weather, name="Existing plant", longitude=36))
    weather.answer = lambda _: httpx.Response(429, headers={"Retry-After": "120"})
    weather.slice(first.pk)
    third = _new_load(weather, _annual_plant(weather, name="Later plant", longitude=37))
    assert history_rows("WeatherHistoryHold").get().until == AS_OF + 120 * SECOND
    weather.clock.now += 119 * SECOND
    assert weather.publish() == []
    assert len(weather.requests) == _allowance(AS_OF) == 1
    assert (
        history_rows("WeatherHistoryLoad")
        .filter(pk__in=(second.pk, third.pk), failures=0, calls=0)
        .count()
        == 2
    )
    weather.clock.now += SECOND

    def shorter_limit(_: httpx.Request) -> httpx.Response:
        committed_elsewhere(
            lambda: history_rows("WeatherHistoryHold").update(until=AS_OF + 300 * SECOND)
        )
        return httpx.Response(429, headers={"Retry-After": "15"})

    weather.answer = shorter_limit
    _dispatch_slice(weather)
    assert history_rows("WeatherHistoryHold").get().until == AS_OF + 300 * SECOND
    assert _allowance(AS_OF) == 2


@pytest.mark.parametrize("status", [401, 403])
def test_weather_refused_access_holds_new_loads_until_an_authorized_retry(
    weather: WeatherScenario,
    status: int,
) -> None:
    from pyracast.metering.market_admission import shared_provider_pause_until
    from pyracast.metering.models import (
        EpiasConnectionRevision,
        MarketAccount,
        ScheduleDiscoveryJob,
    )
    from pyracast.method_forecasts.models import MethodSlotJob

    plant = _annual_plant(weather, name="First plant")
    first = _new_load(weather, plant)
    _new_load(weather, _annual_plant(weather, name="Existing plant", longitude=36))
    morning = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=GATE_DAY - DAY + 5 * HOUR + timedelta(minutes=40),
        available_at=GATE_DAY + 2 * DAY,
        key_refused=True,
        requests_blocked_until=GATE_DAY + DAY,
    )
    revision = EpiasConnectionRevision.objects.get(connection__plant=plant)
    pause_until = AS_OF + DAY
    ScheduleDiscoveryJob.objects.update_or_create(
        connection_revision=revision,
        defaults={"available_at": pause_until, "provider_pause_until": pause_until},
    )
    MarketAccount.objects.update_or_create(pk=1, defaults={"provider_pause_until": pause_until})
    weather.answer = lambda _: httpx.Response(status)
    weather.slice(first.pk)
    _new_load(weather, _annual_plant(weather, name="Later plant", longitude=37))
    assert delivery_health(AS_OF).alarms["weather_history_stopped"] == 3
    assert weather.publish() == []
    assert _allowance(AS_OF) == 1
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    action = "retry_weather_history"
    payload = form_fields(weather.client.get(url).content, action) | {"action": action}
    for _ in range(2):
        response = weather.client.post(url, payload)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("#weather-history")
        assert not history_rows("WeatherHistoryHold").get().access_refused
        assert _allowance(AS_OF) == 1
    weather.limits(2, 2)
    weather.answer = weather_answer
    _dispatch_slice(weather)
    morning.refresh_from_db()
    assert morning.key_refused
    assert morning.requests_blocked_until == GATE_DAY + DAY
    assert shared_provider_pause_until(AS_OF) == pause_until
    assert _allowance(AS_OF) == len(weather.requests) == 2


@pytest.mark.parametrize(
    ("debug", "key"),
    [(True, ""), (False, ""), (True, "bad key")],
    ids=["free-mode", "paid-key-required", "invalid-key"],
)
def test_weather_local_access_failure_holds_paid_history_without_spending(
    weather: WeatherScenario, debug: bool, key: str
) -> None:
    plant = _annual_plant(weather)
    with override_settings(DEBUG=debug, PYRACAST_OPENMETEO_API_KEY=key):
        assert _quote(plant, AS_OF).planned == 1984
        load = _new_load(weather, plant)
        weather.slice(load.pk)
    load.refresh_from_db()
    assert history_rows("WeatherHistoryHold").get().access_refused
    assert (load.calls, _allowance(AS_OF)) == (0, 0)
    assert weather.requests == []
    assert not HostedRun.objects.exists()
    assert weather.publish() == []


def _morning_check(weather: WeatherScenario, plant: Plant, at: datetime) -> dict[WeatherKey, str]:
    from pyracast.method_forecasts.models import MethodCheck

    weather.clock.now = at
    weather.phase("method")
    (message,) = weather.messages(METHOD_ISSUE.queue)
    assert message.actor_name == METHOD_ISSUE.actor
    (identifier,) = message.args
    weather.actors[message.actor_name](identifier)
    check = MethodCheck.objects.get(job_id=identifier, job__plant=plant, check_at=at)
    return {
        WeatherKey(Model(run["member"]), datetime.fromisoformat(run["run"])): run["outcome"]
        for run in check.runs
        if run["outcome"] in {"held", "complete"}
    }


def _caught_up(weather: WeatherScenario) -> Plant:
    first = TODAY - 3 * DAY
    plant = weather.plant(first=first, reference_days=(TODAY,))
    weather.connect(plant)
    _facts(weather, plant, first)
    seed_held(plant, complete_horizon(first))
    fake_version(weather.monkeypatch)
    return plant


def _prepare_next_day(weather: WeatherScenario, plant: Plant) -> None:
    weather.clock.now = GATE_DAY + DAY + 5 * HOUR + timedelta(minutes=39)
    _record_day(plant, TODAY)


def test_a_stored_history_limit_cannot_spend_the_operational_reserve(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import models

    assert models.monthly_history_limit(5_000_000) == models.HISTORY_MAX_MONTHLY_CALLS == 1_000_000
    weather.limits(2, 2)
    load = _new_load(weather, _annual_plant(weather))
    assert (
        models.HISTORY_MAX_MONTHLY_CALLS
        <= models.SUBSCRIPTION_MONTHLY_CALLS - models.OPERATIONS_RESERVE
    )
    assert models.OPERATIONS_RESERVE == models.SUBSCRIPTION_MONTHLY_CALLS // 5
    monkeypatch.setattr(models, "HISTORY_MAX_MONTHLY_CALLS", 1)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == ("limit", 1, 1, 1)
    assert weather.publish() == []


def test_a_full_history_allowance_leaves_the_morning_forecast_requests_open(
    weather: WeatherScenario,
) -> None:
    plant = _caught_up(weather)
    _prepare_next_day(weather, plant)
    morning = GATE_DAY + DAY + 5 * HOUR + timedelta(minutes=40)
    weather.limits(1, 1)
    history_rows("WeatherHistoryAllowance").create(month=morning.date().replace(day=1), calls=1)
    outcomes = _morning_check(weather, plant, morning)
    assert len(weather.requests) == 4
    assert all(outcomes[request_key(request)] == "complete" for _, request in weather.requests)
    assert _allowance(morning) == 1


def test_history_and_morning_share_weather_when_history_buys_ready_runs_first(
    weather: WeatherScenario,
) -> None:
    plant = _caught_up(weather)
    after_midnight = GATE_DAY + DAY
    preceding_evening = GATE_DAY + 18 * HOUR
    aifs_evening = WeatherKey(Model.ECMWF_AIFS025_SINGLE, preceding_evening)
    ifs_evening = WeatherKey(Model.ECMWF_IFS025, preceding_evening)
    icon = WeatherKey(Model.ICON_GLOBAL, after_midnight)
    gfs = WeatherKey(Model.GFS_GLOBAL, after_midnight)
    readiness = (
        (after_midnight + timedelta(minutes=30), aifs_evening),
        (after_midnight + 2 * HOUR, ifs_evening),
    )
    for count, (published, key) in enumerate(readiness):
        weather.clock.now = published - SECOND
        weather.reconcile()
        assert weather.publish() == []
        assert _allowance(AS_OF) == count
        weather.clock.now = published
        weather.reconcile()
        assert _dispatch_slice(weather) == weather.loads(plant).latest("pk").pk
        assert request_key(weather.requests[-1][1]) == key
    weather.clock.now = after_midnight + 5 * HOUR - SECOND
    weather.reconcile()
    assert weather.publish() == []
    weather.clock.now += SECOND
    weather.reconcile()
    _dispatch_slice(weather)
    assert _allowance(AS_OF) == 3
    assert [request_key(request) for _, request in weather.requests] == [
        aifs_evening,
        ifs_evening,
        icon,
    ]
    weather.clock.now = after_midnight + 5 * HOUR + timedelta(minutes=30)
    weather.reconcile()
    assert weather.publish() == []
    _prepare_next_day(weather, plant)
    morning = after_midnight + 5 * HOUR + timedelta(minutes=40)
    outcomes = _morning_check(weather, plant, morning)
    assert [request_key(request) for _, request in weather.requests[3:]] == [gfs]
    assert all(outcomes[key] == "held" for key in (aifs_evening, ifs_evening, icon))
    assert outcomes[gfs] == "complete"
    assert _allowance(AS_OF) == 3

    aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, after_midnight)
    ifs = WeatherKey(Model.ECMWF_IFS025, after_midnight)
    weather.clock.now = after_midnight + 6 * HOUR + timedelta(minutes=30)
    quote = _quote(plant, weather.clock.now)
    assert _quote_has(quote, aifs)
    assert not _quote_has(quote, ifs)
    weather.reconcile()
    _dispatch_slice(weather)
    weather.clock.now = after_midnight + 8 * HOUR - SECOND
    weather.reconcile()
    assert weather.publish() == []
    assert _allowance(AS_OF) == 4
    weather.clock.now += SECOND
    weather.reconcile()
    _dispatch_slice(weather)
    assert _allowance(AS_OF) == 5
    assert [request_key(request) for _, request in weather.requests] == [
        aifs_evening,
        ifs_evening,
        icon,
        gfs,
        aifs,
        ifs,
    ]


@pytest.mark.parametrize("another_plant_fills_a_gap", [False, True])
def test_history_after_the_morning_buys_only_remaining_weather_keys(
    weather: WeatherScenario, another_plant_fills_a_gap: bool
) -> None:
    plant = _caught_up(weather)
    after_midnight = GATE_DAY + DAY
    _prepare_next_day(weather, plant)
    morning = after_midnight + 5 * HOUR + timedelta(minutes=40)
    outcomes = _morning_check(weather, plant, morning)
    gate_keys = {
        WeatherKey(Model.ICON_GLOBAL, after_midnight),
        WeatherKey(Model.GFS_GLOBAL, after_midnight),
        WeatherKey(Model.ECMWF_AIFS025_SINGLE, GATE_DAY + 18 * HOUR),
        WeatherKey(Model.ECMWF_IFS025, GATE_DAY + 18 * HOUR),
    }
    assert len(weather.requests) == 4
    assert {request_key(request) for _, request in weather.requests} == gate_keys
    assert all(outcomes[key] == "complete" for key in gate_keys)
    assert _allowance(AS_OF) == 0
    weather.clock.now = after_midnight + 8 * HOUR
    load = _new_load(weather, plant)
    assert load.planned == 2
    aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, after_midnight)
    ifs = WeatherKey(Model.ECMWF_IFS025, after_midnight)
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    if another_plant_fills_a_gap:
        neighbor = weather.plant("Plant on the same point")
        committed_elsewhere(lambda: seed_held(neighbor, {ifs}, fetched_at=weather.clock.now))
    weather.deliver(load.pk)
    load.refresh_from_db()
    history_requests = [request_key(request) for _, request in weather.requests[4:]]
    assert history_requests == ([aifs] if another_plant_fills_a_gap else [ifs, aifs])
    assert load.status == "finished"
    assert load.calls == _allowance(AS_OF) == len(history_requests)
    if not another_plant_fills_a_gap:
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant)))
        assert "40 of 40 records ready · Calls in previous load: 2" in plain


def test_history_yields_when_live_production_becomes_due_during_http(
    weather: WeatherScenario,
) -> None:
    install_store(weather.monkeypatch)
    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    production = EpiasCollectionJob.objects.get(
        plant=plant, target_date=TODAY - DAY, source_kind=EpiasSourceKind.REALTIME_GENERATION
    )

    def release_live_work(request: httpx.Request) -> httpx.Response:
        updates = {
            "status": EpiasJobStatus.PENDING,
            "background": False,
            "available_at": weather.clock.now,
            "retry_until": weather.clock.now + HOUR,
        }
        committed_elsewhere(
            lambda: MeterRequirement.objects.filter(epiascollectionjob=production).update(**updates)
        )
        return weather_answer(request)

    weather.answer = release_live_work
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls, len(weather.requests)) == ("queued", 0, 1, 1)


def _missing_keys(weather: WeatherScenario, keys: set[WeatherKey], *, first: date = JUNE) -> Plant:
    plant = weather.plant(first=first)
    weather.connect(plant)
    expected = complete_horizon(first, weather.clock.now.date()) - keys
    seed_held(plant, expected, fetched_at=weather.clock.now)
    return plant


def _observe_missing_run(
    plant: Plant, key: WeatherKey, recorded_at: datetime, *, mode: str = "paid"
) -> None:
    HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256(mode, key.model, key.kind),
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        mode=mode,
        model=key.model,
        kind=key.kind,
        first_hour=key.first_hour,
        recorded_at=recorded_at,
        cause="mature_confirmed_absence",
        due_at=recorded_at + RECHECK_INTERVAL,
    )


def _incident_pair(weather: WeatherScenario) -> tuple[Plant, list[WeatherKey]]:
    hours = (midnight(date(2026, 6, 11)), midnight(date(2026, 6, 10)) + 18 * HOUR)
    missing = [WeatherKey(Model.ECMWF_AIFS025_SINGLE, hour) for hour in hours]
    observed = {WeatherKey(Model.ECMWF_IFS025, hour) for hour in hours}
    plant = _missing_keys(weather, set(missing) | observed)
    for key in observed:
        _observe_missing_run(plant, key, weather.clock.now - 10 * DAY)
    return plant, missing


def test_weather_delivery_buys_same_hour_runs_of_a_different_model(
    weather: WeatherScenario,
) -> None:
    plant, missing = _incident_pair(weather)
    quote = _quote(plant, weather.clock.now)
    assert {WeatherKey(item.model, item.window.start, item.kind) for item in quote.keys} == set(
        missing
    )
    assert quote.total - quote.ready == 4
    load = _new_load(weather, plant)
    assert load.planned == 2
    weather.slice(load.pk)
    assert [request_key(request) for _, request in weather.requests] == missing
    assert _allowance(AS_OF) == 2

    weather.clock.advance(31 * SECOND)
    weather.reconcile()
    assert weather.publish() == []
    assert list(weather.loads(plant).values_list("pk", "status", "calls")) == [
        (load.pk, "finished", 2)
    ]


@pytest.mark.parametrize("first_answer", ["reason-bearing-400", "readable-empty"])
def test_mature_missing_pair_finishes_and_leaves_the_plant_free_for_new_work(
    weather: WeatherScenario, first_answer: str
) -> None:
    plant, missing = _incident_pair(weather)
    before = _quote(plant, AS_OF)
    load = _new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if first_answer == "readable-empty" and request_key(request) == missing[0]:
            return weather_answer(request, empty=True)
        return verified_absence(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.stop_reason) == ("finished", 0, "")
    assert [request_key(request) for _, request in weather.requests] == missing
    assert load.calls == _allowance(AS_OF) == 2
    quote = _quote(plant, weather.clock.now)
    assert (quote.planned, quote.ready, quote.awaiting_recheck) == (0, before.ready, 4)
    assert set(
        HostedRunRecheck.objects.filter(model=Model.ECMWF_AIFS025_SINGLE).values_list(
            "model", "kind", "first_hour", "recorded_at"
        )
    ) == {
        (key.model, key.kind, key.first_hour, sent_at)
        for key, (sent_at, _) in zip(missing, weather.requests, strict=True)
    }
    assert (
        list(
            HostedRunRecheck.objects.filter(model=Model.ECMWF_IFS025).values_list(
                "recorded_at", flat=True
            )
        )
        == [AS_OF - 10 * DAY] * 2
    )
    health = delivery_health(weather.clock.now)
    assert health.counts["weather_history_stopped"] == health.counts["weather_history_no_data"] == 0

    weather.deliver(load.pk)
    weather.clock.advance(31 * SECOND)
    weather.reconcile()
    assert weather.publish() == []
    assert list(weather.loads(plant).values_list("pk", "status", "calls", "attempts")) == [
        (load.pk, "finished", 2, 1)
    ]
    assert _allowance(AS_OF) == len(weather.requests) == 2

    weather.clock.now = AS_OF + DAY
    unrelated = WeatherKey(Model.ICON_GLOBAL, GATE_DAY + DAY)
    newly_ready = complete_horizon(JUNE, TODAY + DAY) - complete_horizon(JUNE, TODAY)
    seed_held(plant, newly_ready - {unrelated}, fetched_at=weather.clock.now)
    weather.reconcile()
    next_load = weather.loads(plant).exclude(pk=load.pk).get()
    assert next_load.planned == 1
    weather.answer = weather_answer
    weather.slice(next_load.pk)
    next_load.refresh_from_db()
    assert (next_load.status, next_load.calls, _allowance(AS_OF)) == ("finished", 1, 3)
    assert [request_key(request) for _, request in weather.requests] == [*missing, unrelated]


@pytest.mark.parametrize("resolution", ["still-pending", "filled-elsewhere", "lease-expired"])
def test_weather_skips_finish_only_after_the_item_is_resolved(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, resolution: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.method_forecasts.weather_history_attempts import MAX_FAILURES
    from pyracast.method_forecasts.weather_history_planning import delivery_items
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )

    key = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    plant = _missing_keys(weather, {key})
    load = _new_load(weather, plant)

    def skip(*args: Any, **kwargs: Any) -> Any:
        if resolution != "still-pending":
            seed_held(plant, {key}, fetched_at=weather.clock.now)
            return reserve_weather_call(*args, **kwargs)
        return ReservationDecision.SKIP

    def check_after_expiry(*args: Any, **kwargs: Any) -> tuple[HistoryItem, ...]:
        items = delivery_items(*args, **kwargs)
        if not items and resolution == "lease-expired":
            weather.clock.now = weather.loads(plant).get().lease_expires_at
        return items

    monkeypatch.setattr(delivery, "reserve_weather_call", skip)
    with monkeypatch.context() as lease_check:
        lease_check.setattr(delivery, "delivery_items", check_after_expiry)
        weather.slice(load.pk)
    load.refresh_from_db()
    if resolution == "lease-expired":
        assert (load.status, load.failures) == ("loading", 0)
        weather.slice(load.pk)
        load.refresh_from_db()
    if resolution != "still-pending":
        assert (load.status, load.failures) == ("finished", 0)
    else:
        assert (load.status, load.failures) == ("queued", 1)
        weather.clock.advance(31 * SECOND)
        weather.reconcile()
        assert weather.publish() == []

        for _ in range(MAX_FAILURES - 1):
            assert load.next_attempt_at > weather.clock.now
            weather.clock.now = load.next_attempt_at
            weather.slice(load.pk)
            load.refresh_from_db()
        assert (load.status, load.stop_reason, load.failures) == (
            "stopped",
            "processing_failed",
            MAX_FAILURES,
        )

    weather.reconcile()
    assert weather.publish() == []
    assert list(weather.loads(plant).values_list("pk", "calls")) == [(load.pk, 0)]
    assert weather.requests == []
    assert _allowance(AS_OF) == 0


def test_weather_preparation_ignores_finished_loads_with_no_calls(weather: WeatherScenario) -> None:
    plant = _missing_keys(weather, set())
    history_load(plant, "finished", calls=14, finished_at=weather.clock.now)
    for _ in range(2):
        weather.clock.advance(31 * SECOND)
        empty = history_load(plant, "finished", planned=2, finished_at=weather.clock.now)
        weather.loads(plant).filter(pk=empty.pk).update(created_at=weather.clock.now)

    assert "Calls in previous load: 14" in weather.page(plant)

    weather.clock.advance(31 * SECOND)
    active = history_load(plant, "queued", planned=2)
    weather.loads(plant).filter(pk=active.pk).update(created_at=weather.clock.now)
    assert "0 calls in this load" in weather.page(plant)


@pytest.mark.parametrize(
    ("state", "expected_version"),
    [
        ("missing", 1),
        ("present", None),
        ("partial", 2),
        ("exact-observation-before-expiry", None),
        ("exact-observation-at-expiry", 1),
        ("other-model-before-expiry", 1),
        ("other-model-at-expiry", 1),
        ("different-mode", 1),
        ("held-with-observation", None),
        ("partial-with-reserved-recovery", None),
        ("mixed-deadlines", None),
        ("deferred", None),
        ("defer-expired", 1),
        ("recovered-today", None),
        ("recovered-yesterday", 2),
        ("recovery-marker-on-first-call", 1),
        ("unpublished", None),
        ("uncovered", None),
    ],
)
def test_weather_quote_and_reservation_agree_on_item_eligibility(
    weather: WeatherScenario, state: str, expected_version: int | None
) -> None:
    from pyracast.hosted_weather.plan import history_horizon
    from pyracast.method_forecasts.weather_history_planning import (
        delivery_items,
        quote_weather_history,
    )
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        ReservedCall,
        reserve_weather_call,
    )

    has_observation = state.startswith(("exact-observation", "other-model")) or state in {
        "different-mode",
        "held-with-observation",
        "mixed-deadlines",
        "partial-with-reserved-recovery",
    }
    first = TODAY - (50 if has_observation else 10) * DAY
    plant = weather.plant(first=first, reference_days=(first,) if state == "uncovered" else ())
    if state == "uncovered":
        _record_day(plant, first)
    else:
        weather.connect(plant)
    hour = GATE_DAY if state == "unpublished" else GATE_DAY - (40 if has_observation else 3) * DAY
    model = Model.ECMWF_IFS025 if state == "unpublished" else Model.ICON_GLOBAL
    if state == "unpublished":
        weather.clock.now = AS_OF.replace(hour=7, minute=59, second=59)
    now = weather.clock.now
    key = WeatherKey(model, hour)
    item = HistoryItem(model, "single_run", hour, HourWindow(hour, hour + 3 * DAY))
    if state in {"present", "held-with-observation"}:
        seed_held(plant, {key})
    elif state in {
        "partial",
        "recovered-today",
        "recovered-yesterday",
        "partial-with-reserved-recovery",
    }:
        seed_held(plant, {key}, fetched_at=hour + 6 * HOUR, missing_hour=12)

    if state in {"deferred", "defer-expired"}:
        _observe_missing_run(plant, key, now)
        HostedRunRecheck.objects.update(
            cause="young_deferral", due_at=now + SECOND if state == "deferred" else now
        )
    if has_observation:
        observed = WeatherKey(Model.GFS_GLOBAL, hour) if state.startswith("other-model") else key
        ages = {
            "exact-observation-before-expiry": RECHECK_INTERVAL - timedelta(microseconds=1),
            "exact-observation-at-expiry": RECHECK_INTERVAL,
            "other-model-at-expiry": RECHECK_INTERVAL,
            "mixed-deadlines": RECHECK_INTERVAL - 2 * HOUR,
            "partial-with-reserved-recovery": RECHECK_INTERVAL,
        }
        _observe_missing_run(
            plant,
            observed,
            now - ages.get(state, DAY),
            mode="free" if state == "different-mode" else "paid",
        )

    if state.startswith("recover") or state == "partial-with-reserved-recovery":
        receipt, _ = HostedRunRecheck.objects.get_or_create(
            latitude=39,
            longitude=35,
            mode="paid",
            kind=key.kind,
            model=key.model,
            first_hour=key.first_hour,
            contract_sha256=contract_sha256("paid", key.model, key.kind),
        )
        receipt.recovery_observed_at = now - DAY if state == "recovered-yesterday" else now
        receipt.save()
    quote = _quote(plant, now)
    assert _quote_has(quote, key) == (expected_version is not None)
    assert _quote_has(
        quote_weather_history(plant, now, approval=plant.current_configuration), key
    ) == (expected_version is not None)
    if state == "mixed-deadlines":
        assert quote.deferred_until == now + 2 * HOUR
    token = uuid4()
    load = history_load(
        plant,
        "loading",
        first_day=first,
        lease_token=token,
        lease_expires_at=now + 300 * SECOND,
    )
    weather.loads(plant).filter(pk=load.pk).update(created_at=now, until=history_horizon(now))
    load.refresh_from_db()
    assert (item in delivery_items(load, plant, now)) == (expected_version is not None)
    before = _allowance(now)
    result = reserve_weather_call(load.pk, token, item, now=lambda: now)
    if expected_version is None:
        assert result is ReservationDecision.SKIP
    else:
        assert isinstance(result, ReservedCall)
        load.refresh_from_db()
        assert load.pending_attempt_token == result.token
        assert result == ReservedCall(
            expected_version,
            now,
            result.token,
            now.date().replace(day=1),
            recheck=state == "exact-observation-at-expiry",
        )
    assert _allowance(now) - before == int(expected_version is not None)


def _hold_new_eligible_runs(
    weather: WeatherScenario, plant: Plant, first: date, last: date
) -> None:
    current = weather.clock.now.date()
    added = complete_horizon(first, current) - complete_horizon(first, last)
    seed_held(plant, added, fetched_at=weather.clock.now)


def test_mature_missing_run_rechecks_after_thirty_days_and_stores_a_later_repair(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner

    missing = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    repaired_elsewhere = WeatherKey(Model.GFS_GLOBAL, midnight(JUNE))
    plant = _missing_keys(weather, {missing, repaired_elsewhere})
    _observe_missing_run(plant, repaired_elsewhere, AS_OF - 10 * DAY)
    first = _new_load(weather, plant)
    ready = _quote(plant, AS_OF).ready
    weather.answer = verified_absence
    weather.slice(first.pk)

    quote = _quote(plant, AS_OF)
    assert not _quote_has(quote, missing)
    assert (quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        ready,
        2,
        AS_OF + 20 * DAY,
    )
    first.refresh_from_db()
    assert (first.status, first.calls, _allowance(AS_OF)) == ("finished", 1, 1)

    seed_held(plant, {repaired_elsewhere}, fetched_at=AS_OF)
    first_deadline = AS_OF + RECHECK_INTERVAL
    quote = _quote(plant, AS_OF)
    assert (quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        ready + 1,
        1,
        first_deadline,
    )
    weather.clock.now = AS_OF + DAY
    _hold_new_eligible_runs(weather, plant, JUNE, TODAY)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == len(weather.requests) == 1
    assert _allowance(AS_OF) == 1

    last_seeded_day = weather.clock.now.date()
    for cycle in (1, 2):
        deadline = AS_OF + cycle * RECHECK_INTERVAL
        weather.clock.now = deadline - timedelta(microseconds=1)
        _hold_new_eligible_runs(weather, plant, JUNE, last_seeded_day)
        last_seeded_day = weather.clock.now.date()
        connections.close_all()
        monkeypatch.setattr(planner, "_planner", planner._Planner())
        assert not _quote_has(_quote(plant, weather.clock.now), missing)
        weather.reconcile()
        assert weather.publish() == []
        assert weather.loads(plant).count() == len(weather.requests) == cycle
        before = _allowance(deadline)

        weather.clock.now = deadline
        connections.close_all()
        monkeypatch.setattr(planner, "_planner", planner._Planner())
        assert _quote_has(_quote(plant, weather.clock.now), missing)
        weather.reconcile()
        recheck = weather.loads(plant).latest("pk")
        assert recheck.planned == 1
        if cycle == 2:
            weather.answer = weather_answer
        weather.slice(recheck.pk)
        recheck.refresh_from_db()
        assert (recheck.status, recheck.calls, _allowance(deadline) - before) == ("finished", 1, 1)
        assert len(weather.requests) == cycle + 1
        sent_at, request = weather.requests[-1]
        assert (sent_at, request_key(request)) == (deadline, missing)
        if cycle == 1:
            quote = _quote(plant, weather.clock.now)
            assert quote.deferred_until == deadline + RECHECK_INTERVAL
            assert quote.awaiting_recheck == 1
            assert HostedRunRecheck.objects.get(model=missing.model).recorded_at == deadline

    run = HostedRun.objects.get(model=missing.model, first_hour=missing.first_hour)
    assert (run.version, run.dni, run.fetched_at) == (1, [15.0] * 72, weather.clock.now)
    quote = _quote(plant, weather.clock.now)
    assert (quote.ready, quote.planned, quote.awaiting_recheck) == (quote.total, 0, 0)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == len(weather.requests) == 3


def test_mature_miss_is_not_rechecked_after_its_production_coverage_ages_out(
    weather: WeatherScenario,
) -> None:
    weather.clock.now = datetime(2027, 3, 20, 8, tzinfo=UTC)
    first = date(2026, 4, 10)
    missing = WeatherKey(Model.ICON_GLOBAL, midnight(first))
    plant = _missing_keys(weather, {missing}, first=first)
    load = _new_load(weather, plant)
    observed = weather.clock.now
    weather.answer = verified_absence
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls) == ("finished", 1)
    assert _quote(plant, observed).deferred_until == observed + RECHECK_INTERVAL

    weather.clock.now = observed + RECHECK_INTERVAL
    _hold_new_eligible_runs(weather, plant, first, observed.date())
    quote = _quote(plant, weather.clock.now)
    assert quote.first_day is not None
    assert quote.first_day > first + 2 * DAY
    assert (quote.planned, quote.awaiting_recheck, quote.deferred_until) == (0, 0, None)
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == len(weather.requests) == 1
    assert _allowance(observed) == 1
    assert _allowance(weather.clock.now) == 0


def _plant_for_recorded_answer(weather: WeatherScenario, key: WeatherKey) -> Plant:
    # The refusal includes its UTC run stamp, which predates the named archive.
    if key.kind == "single_run":
        weather.monkeypatch.setattr(plan, "SINGLE_RUNS_FROM", key.first_hour)
        weather.monkeypatch.setattr(plan, "FIXED_THROUGH", key.first_hour.date() + 2 * DAY)
    now = key.first_hour + 3 * DAY + 9 * HOUR
    weather.clock.now = now
    first = key.first_hour.date() + DAY
    plant = weather.plant(first=first, production_start=first)
    weather.connect(plant)
    keys = {
        WeatherKey(item.model, item.window.start, item.kind) for item in _quote(plant, now).keys
    }
    assert key in keys
    seed_held(plant, keys - {key}, fetched_at=now)
    return plant


@pytest.mark.parametrize("model", list(Model))
def test_missing_mature_run_defers_history_for_thirty_days(
    weather: WeatherScenario, model: Model
) -> None:
    key = WeatherKey(model, datetime(2020, 1, 1, tzinfo=UTC))
    plant = _plant_for_recorded_answer(weather, key)
    load = _new_load(weather, plant)
    now = weather.clock.now
    weather.answer = lambda _: httpx.Response(400, content=body(f"run-unavailable-{model}"))
    weather.slice(load.pk)

    assert [request_key(request) for _, request in weather.requests] == [key]
    attempt = WeatherPurchaseAttempt.objects.get()
    assert attempt.outcome == "verified_absence"
    assert attempt.refusal_reason_class == ""
    assert attempt.item.cause == "mature_confirmed_absence"
    assert attempt.item.due_at == now + RECHECK_INTERVAL
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.calls) == ("finished", "", 1)
    assert load.no_data_count == _allowance(now) == 1


@pytest.mark.parametrize("legacy", [False, True], ids=["initial", "reopened"])
def test_all_null_previous_run_fills_the_fixed_slot_once(
    weather: WeatherScenario, legacy: bool
) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, datetime(2020, 1, 1, tzinfo=UTC), "fixed_24h")
    plant = _plant_for_recorded_answer(weather, key)
    now = weather.clock.now
    if legacy:
        HostedRunRecheck.objects.create(
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            cause="legacy_ambiguous_recheck",
            recorded_at=now - DAY,
            due_at=now,
        )
    load = _new_load(weather, plant)
    weather.answer = lambda _: httpx.Response(
        200, content=body("previous-runs-before-archive-icon_global")
    )
    weather.slice(load.pk)

    attempt = WeatherPurchaseAttempt.objects.get()
    assert attempt.purpose == ("recheck" if legacy else "initial")
    assert attempt.outcome == "stored_unusable"
    assert attempt.stored_run is not None
    assert attempt.stored_run.ghi == [None] * 24
    assert (attempt.item.cause, attempt.item.due_at) == ("", None)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.calls) == ("finished", "", 1)
    assert load.no_data_count == int(not legacy)
    assert _allowance(now) == 1
    assert _quote(plant, now).planned == 0
    assert not _quote_has(_quote(plant, now + RECHECK_INTERVAL), key)
    weather.reconcile()
    assert weather.loads(plant).count() == 1
    assert [request_key(request) for _, request in weather.requests] == [key]


@pytest.mark.parametrize("answer", ["reason-bearing-400", "readable-empty"])
def test_only_an_empty_fixed_lead_sets_a_shared_recheck(
    weather: WeatherScenario, answer: str
) -> None:
    first = date(2026, 4, 1)
    refused = WeatherKey(Model.ECMWF_IFS025, midnight(first), "fixed_24h")
    plant = _missing_keys(weather, {refused}, first=first)
    load = _new_load(weather, plant)
    ready = _quote(plant, AS_OF).ready

    def respond(request: httpx.Request) -> httpx.Response:
        if answer == "readable-empty":
            return weather_answer(request, empty=True)
        return verified_absence(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    if answer == "reason-bearing-400":
        assert (load.status, load.stop_reason, load.calls) == ("stopped", "request_refused", 1)
        assert HostedRunRecheck.objects.get().due_at is None
        assert _quote_has(_quote(plant, AS_OF), refused)
        return
    assert (load.status, load.calls, load.failures) == ("finished", 1, 0)
    deadline = AS_OF + RECHECK_INTERVAL
    assert HostedRunRecheck.objects.get().due_at == deadline

    weather.clock.advance(HOUR)
    quote = _quote(plant, weather.clock.now)
    assert (quote.planned, quote.ready, quote.awaiting_recheck, quote.deferred_until) == (
        0,
        ready,
        1,
        deadline,
    )
    assert not _quote_has(_quote(plant, deadline - timedelta(microseconds=1)), refused)
    assert _quote_has(_quote(plant, deadline), refused)

    weather.deliver(load.pk)
    weather.reconcile()
    weather.clock.advance(HOUR)
    weather.reconcile()
    assert list(weather.loads(plant).values_list("pk", "status", "calls")) == [
        (load.pk, "finished", 1)
    ]
    assert weather.publish() == []
    assert [request_key(request) for _, request in weather.requests] == [refused]
    assert HostedRunRecheck.objects.get().cause == "mature_confirmed_absence"
    assert _allowance(AS_OF) == 1
    health = delivery_health(weather.clock.now)
    assert health.counts["weather_history_stopped"] == health.counts["weather_history_no_data"] == 0

    neighbor = _annual_plant(weather, name="Another plant at the same point")
    neighbor_quote = _quote(neighbor, weather.clock.now)
    assert not _quote_has(neighbor_quote, refused)
    assert neighbor_quote.awaiting_recheck == 1


@pytest.mark.parametrize("code", [429, 503])
def test_weather_progress_resets_the_streak_before_a_transient_cooldown(
    weather: WeatherScenario, code: int
) -> None:
    keys = {WeatherKey(model, midnight(JUNE)) for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)}
    load = _new_load(weather, _missing_keys(weather, keys))
    weather.loads(load.plant).update(failures=5)

    def respond(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 1:
            return weather_answer(request)
        return httpx.Response(code, headers={"Retry-After": "75"})

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("queued", 0, 2)
    assert load.next_attempt_at == weather.clock.now + 75 * SECOND
    health = delivery_health(weather.clock.now)
    assert "weather_history_stopped" not in health.alarms
    assert health.counts["weather_history_stopped"] == 0


@pytest.mark.parametrize(("fault", "attempts"), [(IntegrityError, 1), (RuntimeError, 6)])
def test_weather_storage_faults_consume_the_bounded_failure_budget(
    weather: WeatherScenario,
    caplog: pytest.LogCaptureFixture,
    fault: type[Exception],
    attempts: int,
) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    load = _new_load(weather, _missing_keys(weather, {key}))

    def fail_to_store(*args: object, **kwargs: object) -> None:
        raise fault("weather storage invariant details")

    weather.monkeypatch.setattr("pyracast.hosted_weather.answers.insert_run", fail_to_store)
    for count in range(1, attempts + 1):
        weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.calls, _allowance(AS_OF)) == (count, count)
        if count < attempts:
            assert load.status == "queued"
            assert load.failures == count
            assert load.next_attempt_at is not None
            weather.clock.now = load.next_attempt_at
    assert (load.status, load.stop_reason) == ("stopped", "processing_failed")
    assert delivery_health(weather.clock.now).alarms["weather_history_stopped"] == 1
    assert len(weather.requests) == attempts
    assert f"error_type={fault.__name__}" in caplog.text
    assert "weather storage invariant details" not in caplog.text


@pytest.mark.parametrize(
    ("kind", "order", "answer", "series"),
    [
        ("single_run", "miss-first", "unavailable", "stored"),
        ("single_run", "series-first", "invalid-variable", "stored"),
        ("single_run", "miss-first", "blank", "held"),
        ("single_run", "miss-first", "whitespace", "partial"),
        ("single_run", "miss-first", "sanitized-blank", "none"),
        ("single_run", "miss-first", "empty-absent-arrays", "stored"),
        ("fixed_24h", "miss-first", "unavailable", "held"),
        ("fixed_24h", "series-first", "blank", "stored"),
        ("fixed_24h", "miss-first", "invalid-variable", "stored"),
        ("fixed_24h", "miss-first", "empty-null-arrays", "stored"),
    ],
)
def test_a_mature_miss_gets_its_own_recheck_regardless_of_its_sibling(
    weather: WeatherScenario, kind: Kind, order: str, answer: str, series: str
) -> None:
    first = date(2026, 4, 1) if kind == "fixed_24h" else JUNE
    refused_hour = midnight(first) if kind == "fixed_24h" else midnight(first) + 18 * HOUR
    refused = WeatherKey(Model.ECMWF_IFS025, refused_hour, kind)
    if kind == "fixed_24h":
        success = WeatherKey(
            Model.ICON_GLOBAL,
            midnight(first + 5 * DAY) if order == "series-first" else midnight(first - DAY),
            "single_run" if order == "series-first" else "fixed_24h",
        )
    else:
        success = WeatherKey(
            Model.ICON_GLOBAL, midnight(first + DAY) if order == "series-first" else midnight(first)
        )
    expected = (
        [refused]
        if series == "none"
        else [refused, success]
        if order == "miss-first"
        else [success, refused]
    )
    plant = _missing_keys(weather, set(expected), first=first)
    ready = _quote(plant, AS_OF).ready
    load = _new_load(weather, plant)
    before_sibling: list[tuple[bool, datetime | None, int]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) == refused:
            if answer.startswith("empty-"):
                response = weather_answer(request, empty=True)
                if answer == "empty-absent-arrays":
                    payload = response.json()
                    payload["hourly"] = {"time": payload["hourly"]["time"]}
                    return httpx.Response(200, json=payload)
                return response
            if answer == "unavailable" and kind == "single_run":
                return verified_absence(request)
            reason = {
                "unavailable": REFUSED_RUN["reason"],
                "invalid-variable": "Invalid hourly variable",
                "blank": "",
                "whitespace": "   ",
                "sanitized-blank": "\u0001\u2063",
            }[answer]
            return httpx.Response(400, json={"error": True, "reason": reason})
        if order == "miss-first":
            quote = _quote(plant, weather.clock.now)
            before_sibling.append((_quote_has(quote, refused), quote.deferred_until, quote.ready))
        if series == "held":
            committed_elsewhere(lambda: store_answer(request, weather.clock.now))
        if series == "partial":
            payload = weather_answer(request).json()
            payload["hourly"]["direct_normal_irradiance"][13] = None
            return httpx.Response(200, json=payload)
        return weather_answer(request)

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    if not answer.startswith("empty-") and not (answer == "unavailable" and kind == "single_run"):
        sent_keys = expected[: expected.index(refused) + 1]
        assert (load.status, load.stop_reason, load.calls) == (
            "stopped",
            "request_refused",
            len(sent_keys),
        )
        assert [request_key(r) for _, r in weather.requests] == sent_keys
        assert _allowance(AS_OF) == len(sent_keys)
        assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
        assert _quote_has(_quote(plant, weather.clock.now), refused)
        assert not HostedRun.objects.filter(
            model=refused.model, first_hour=refused.first_hour, kind=kind
        ).exists()
        return
    assert (load.status, load.failures, load.calls) == ("finished", 0, len(expected))
    sent = {request_key(request): at for at, request in weather.requests}
    assert list(sent) == expected
    assert _allowance(AS_OF) == len(expected)
    deadline = sent[refused] + RECHECK_INTERVAL
    if order == "miss-first" and series != "none":
        from pyracast.hosted_weather.coordination import ARMED_CLAIM_TTL

        assert before_sibling == [(False, sent[success] + ARMED_CLAIM_TTL, ready)]
        assert HostedRunRecheck.objects.get(cause="mature_confirmed_absence").due_at == deadline
    quote = _quote(plant, weather.clock.now)
    assert (quote.deferred_until, quote.awaiting_recheck) == (deadline, 1)
    assert not _quote_has(_quote(plant, deadline - timedelta(microseconds=1)), refused)
    assert _quote_has(_quote(plant, deadline), refused)
    assert not HostedRun.objects.filter(
        model=refused.model, kind=refused.kind, first_hour=refused.first_hour
    ).exists()
    if series != "none":
        sibling = HostedRun.objects.get(
            model=success.model, kind=success.kind, first_hour=success.first_hour
        )
        assert sibling.version == 1
        assert sibling.dni[12] == (None if series == "partial" else 15.0)
    neighbor = weather.plant("Same point", first=first)
    weather.connect(neighbor)
    assert _quote_has(_quote(neighbor, weather.clock.now), refused) is False
    elsewhere = weather.plant("Different point", first=first, longitude=36)
    weather.connect(elsewhere)
    assert _quote_has(_quote(elsewhere, weather.clock.now), refused)
    if kind == "single_run":
        observation = HostedRunRecheck.objects.get(cause="mature_confirmed_absence")
        assert (observation.mode, observation.latitude, observation.longitude) == (
            "paid",
            Decimal("39.00"),
            Decimal("35.00"),
        )
        assert (
            observation.model,
            observation.kind,
            observation.first_hour,
            observation.recorded_at,
        ) == (
            refused.model,
            refused.kind,
            refused.first_hour,
            sent[refused],
        )
    else:
        assert HostedRunRecheck.objects.get(cause="mature_confirmed_absence").kind == kind


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("missing-reason", "request_refused"),
        ("null-reason", "request_refused"),
        ("non-string-reason", "request_refused"),
        ("non-boolean-error", "request_refused"),
        ("generic-refusal", "request_refused"),
        ("corrupt-schema", "unreadable_response"),
        ("malformed-empty-column", "unreadable_response"),
        ("wrong-empty-time-axis", "unreadable_response"),
    ],
)
def test_weather_permanent_faults_stop_without_recording_a_recheck(
    weather: WeatherScenario, failure: str, expected: str
) -> None:
    faulty = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE + DAY))
    sibling = WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))
    plant = _missing_keys(weather, {faulty, sibling})
    load = _new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) != faulty:
            return weather_answer(request)
        if failure == "corrupt-schema":
            return httpx.Response(200, json={"hourly": ["unexpected response shape"]})
        if failure in {"malformed-empty-column", "wrong-empty-time-axis"}:
            payload = weather_answer(request, empty=True).json()
            column = "time" if failure == "wrong-empty-time-axis" else "direct_normal_irradiance"
            payload["hourly"][column].pop()
            return httpx.Response(200, json=payload)
        if failure == "generic-refusal":
            return httpx.Response(501)
        envelopes = {
            "missing-reason": {"error": True},
            "null-reason": {"error": True, "reason": None},
            "non-string-reason": {"error": True, "reason": 400},
            "non-boolean-error": {"error": 1, "reason": ""},
        }
        return httpx.Response(400, json=envelopes[failure])

    weather.answer = respond
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.calls) == ("stopped", expected, 1)
    assert [request_key(request) for _, request in weather.requests] == [faulty]
    assert _allowance(AS_OF) == 1
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    assert _quote_has(_quote(plant, weather.clock.now), faulty)


@pytest.mark.parametrize("order", ["alone", "young-first", "series-first"])
@pytest.mark.parametrize("young_answer", ["empty", "reason-bearing-400"])
def test_young_weather_is_deferred_until_its_exact_publication_age(
    weather: WeatherScenario, order: str, young_answer: str
) -> None:
    first = TODAY - 5 * DAY
    young = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    if order == "series-first":
        weather.clock.now = GATE_DAY + DAY + timedelta(minutes=30)
        success = WeatherKey(Model.ECMWF_AIFS025_SINGLE, GATE_DAY + 18 * HOUR)
    else:
        weather.clock.now = GATE_DAY + 5 * HOUR
        success = WeatherKey(Model.ECMWF_IFS025, GATE_DAY - 6 * HOUR)
    keys = {young} if order == "alone" else {young, success}
    plant = _missing_keys(weather, keys, first=first)
    load = _new_load(weather, plant)

    def respond(request: httpx.Request) -> httpx.Response:
        if request_key(request) != young:
            return weather_answer(request)
        if young_answer == "reason-bearing-400":
            return verified_absence(request)
        return weather_answer(request, empty=True)

    weather.answer = respond
    weather.slice(load.pk)
    expected = {
        "alone": [young],
        "young-first": [young, success],
        "series-first": [success, young],
    }
    assert [request_key(request) for _, request in weather.requests] == expected[order]
    load.refresh_from_db()
    assert (load.status, load.failures, load.calls) == ("finished", 0, len(keys))
    assert HostedRunRecheck.objects.filter(cause="young_deferral").count() == 1
    assert not HostedRunRecheck.objects.filter(cause="mature_confirmed_absence").exists()
    assert "weather_history_stopped" not in delivery_health(weather.clock.now).alarms
    deadline = GATE_DAY + DAY + 5 * HOUR
    for language, copy in (
        ("en", "Next attempt: 11 Dec 2026, 05:00 UTC"),
        ("tr", "Sonraki deneme: 11 Ara 2026, 05:00 UTC"),
    ):
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant, language)))
        assert copy in plain

    newly_ready = {WeatherKey(model, GATE_DAY + 18 * HOUR) for model in EVENING_MODELS} - keys
    seed_held(
        plant,
        newly_ready - complete_horizon(first, weather.clock.now.date()),
        fetched_at=deadline - 60 * SECOND,
    )
    next_icon = WeatherKey(Model.ICON_GLOBAL, GATE_DAY + DAY)
    if order != "series-first":
        seed_held(plant, {next_icon}, fetched_at=deadline)
    weather.clock.now = deadline - SECOND
    connections.close_all()
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == 1
    assert _allowance(AS_OF) == len(keys)
    weather.clock.now = deadline
    weather.answer = lambda request: weather_answer(request, empty=True)
    weather.reconcile()
    retry = weather.loads(plant).latest("pk")
    assert retry.pk != load.pk
    weather.slice(retry.pk)
    retry.refresh_from_db()
    assert (retry.stop_reason, retry.calls, retry.status) == ("", 1, "finished")
    assert (weather.requests[-1][0], request_key(weather.requests[-1][1])) == (deadline, young)
    assert _allowance(AS_OF) == len(keys) + 1
    assert list(
        HostedRunRecheck.objects.filter(cause="mature_confirmed_absence").values_list(
            "model", "first_hour", "recorded_at"
        )
    ) == [(young.model, young.first_hour, deadline)]
    assert delivery_health(deadline).counts["weather_history_stopped"] == 0
    assert 'value="retry_weather_history"' not in weather.page(plant)
    neighbor = _new_load(weather, _annual_plant(weather, name="Unblocked neighbor", longitude=36))
    weather.answer = weather_answer
    weather.slice(neighbor.pk)
    neighbor.refresh_from_db()
    assert neighbor.calls == 20


@pytest.mark.parametrize("outcome", ["success", "timeout", "refusal", "pre-send-crash", "rollback"])
def test_only_validated_recovery_suppresses_another_delivery(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    from pyracast.openmeteo import fetch

    first = TODAY - 10 * DAY
    partial = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 3 * DAY)
    other = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 4 * DAY)
    plant = _missing_keys(weather, {partial, other}, first=first)
    seed_held(plant, {partial}, fetched_at=partial.first_hour + 6 * HOUR, missing_hour=12)
    load = _new_load(weather, plant)
    assert load.planned == 2

    def response(request: httpx.Request) -> httpx.Response:
        if request_key(request) == partial:
            observation = committed_elsewhere(
                lambda: (
                    _allowance(AS_OF),
                    weather.loads(plant).get().calls,
                    int(weather.loads(plant).get().pending_attempt_token is not None),
                )
            )
            assert observation == (1, 1, 1)
            if outcome == "timeout":
                raise httpx.ReadTimeout("The recorder simulated a read timeout.", request=request)
            if outcome == "refusal":
                return httpx.Response(501)
        return weather_answer(request)

    def before_send(_: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        committed = committed_elsewhere(
            lambda: (
                _allowance(AS_OF),
                weather.loads(plant).get().calls,
                int(weather.loads(plant).get().pending_attempt_token is not None),
            )
        )
        assert committed == (1, 1, 1)
        assert weather.requests == []
        raise InterruptedDeliveryError

    allowance_table = history_rows("WeatherHistoryAllowance").model._meta.db_table

    def interrupt_reservation(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if sql.startswith("UPDATE") and allowance_table in sql:
            raise InterruptedDeliveryError
        return result

    weather.answer = response
    if outcome == "pre-send-crash":
        with monkeypatch.context() as crash:
            crash.setattr(fetch, "open_client", before_send)
            with pytest.raises(InterruptedDeliveryError):
                weather.slice(load.pk)
        weather.deliver(load.pk)
        assert weather.requests == []
    elif outcome == "rollback":
        with (
            database.execute_wrapper(interrupt_reservation),
            pytest.raises(InterruptedDeliveryError),
        ):
            weather.slice(load.pk)
        load.refresh_from_db()
        assert (load.calls, _allowance(AS_OF)) == (0, 0)
        assert load.pending_attempt_token is None
        assert weather.requests == []
    else:
        weather.slice(load.pk)

    load.refresh_from_db()
    if outcome != "success":
        if outcome == "refusal":
            _retry(weather, plant)
        elif outcome == "timeout":
            weather.clock.now = load.next_attempt_at
        else:
            weather.clock.advance(301 * SECOND)
        connections.close_all()
        weather.answer = weather_answer
        weather.slice(load.pk)
    load.refresh_from_db()
    sent = [request_key(request) for _, request in weather.requests]
    expected = 2 if outcome in {"timeout", "refusal"} else 1
    assert sent.count(partial) == expected
    assert sent.count(other) == 1
    assert (load.status, load.calls, _allowance(AS_OF)) == ("finished", expected + 1, expected + 1)
    assert HostedRunRecheck.objects.filter(recovery_observed_at__isnull=False).count() == 1
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    versions = HostedRun.objects.filter(model=partial.model, first_hour=partial.first_hour).count()
    assert versions == 2
    weather.reconcile()
    assert weather.publish() == []
    assert weather.loads(plant).count() == 1


def test_trash_fences_weather_during_http_and_restore_replans_remaining_gaps(
    weather: WeatherScenario,
) -> None:
    ready = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    still_missing = WeatherKey(Model.GFS_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {ready, still_missing})
    load = _new_load(weather, plant)
    access = _member(plant)
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    weather.limits(1, 10000)
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    weather.limits(2500, 10000)

    restored_page = ""

    def trash_and_restore(request: httpx.Request) -> httpx.Response:
        nonlocal restored_page

        def trash_committed() -> str:
            trash_region(access, tenant_id, region_id)
            return str(weather.loads(plant).get().status)

        assert committed_elsewhere(trash_committed) == "cancelled"
        assert (
            committed_elsewhere(lambda: restore_region(access, tenant_id, region_id).deleted_at)
            is None
        )
        weather.reconcile()
        assert not weather.loads(plant).filter(status="queued").exists()
        assert not EpiasConnection.objects.get(plant=plant).enabled
        restored_page = weather.page(plant)
        weather.connect(plant, measured=False)
        weather.reconcile()
        assert not weather.loads(plant).filter(status="queued").exists()
        assert weather.publish() == []
        return weather_answer(request)

    weather.answer = trash_and_restore
    weather.slice(load.pk)
    assert "Waiting for production data" in restored_page
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "cancelled",
        2,
        2,
        2,
    )
    assert HostedRun.objects.filter(model=ready.model, first_hour=ready.first_hour).exists()
    assert HostedRun.objects.filter(
        model=still_missing.model, first_hour=still_missing.first_hour
    ).exists()
    weather.reconcile()
    assert weather.loads(plant).count() == 1
    assert weather.publish() == []
    assert [request_key(request) for _, request in weather.requests] == [ready, still_missing]


@pytest.mark.parametrize(
    "change", ["moved-cell", "new-revision", "suspended", "source-disconnected"]
)
def test_weather_rechecks_approved_identity_before_a_second_request(
    weather: WeatherScenario, change: str
) -> None:
    from pyracast.regions.operations import correct_location
    from tests.support.metering import disconnect

    plant = _annual_plant(weather)
    load = _new_load(weather, plant)

    def invalidate(request: httpx.Request) -> httpx.Response:
        def update_scope() -> None:
            if change == "source-disconnected":
                assert disconnect(plant, weather.admin)
            elif change == "suspended":
                Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
            else:
                longitude = 36 if change == "moved-cell" else 35.001
                correct_location(
                    Platform(weather.admin),
                    plant.region_id,
                    expected_revision=plant.region.revision,
                    latitude=39,
                    longitude=longitude,
                    reason="Correct the recorded location",
                )

        committed_elsewhere(update_scope)
        return weather_answer(request)

    weather.answer = invalidate
    weather.slice(load.pk)
    weather.reconcile()
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF), len(weather.requests)) == (
        "cancelled",
        1,
        1,
        1,
    )


def test_pinned_weather_continues_after_the_horizon_and_purge_preserves_shared_evidence(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_reservations import LoadIdentity

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {key})
    load = _new_load(weather, plant)
    weather.clock.advance(2 * HOUR)
    weather.reconcile()
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.until, load.calls) == ("finished", AS_OF.replace(second=0), 1)
    keeper = weather.plant("Other tenant on the same cell", first=JUNE)
    weather.connect(keeper)
    observation = HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256("paid", Model.GFS_GLOBAL, "single_run"),
        latitude=39,
        longitude=35,
        mode="paid",
        model=Model.GFS_GLOBAL,
        kind="single_run",
        first_hour=GATE_DAY,
        recorded_at=weather.clock.now,
    )
    assert _quote(keeper, weather.clock.now).planned == 0
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    identity = LoadIdentity.for_load(load.pk)
    assert identity is not None
    trash_region(_member(plant), tenant_id, region_id)
    weather.clock.advance(RETENTION + SECOND)
    for _ in range(5):
        purge_expired(weather.clock.now)
        if not Plant.objects.filter(pk=plant.pk).exists():
            break
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert not weather.loads(plant).exists()
    assert Plant.objects.active().filter(pk=keeper.pk).exists()
    assert HostedRun.objects.filter(
        model=key.model, first_hour=key.first_hour, mode="paid"
    ).exists()
    assert HostedRunRecheck.objects.filter(pk=observation.pk).exists()
    assert _allowance(AS_OF) == 1
    with transaction.atomic():
        assert identity.lock() is None
    weather.deliver(load.pk)
    assert len(weather.requests) == 1


@pytest.mark.parametrize("status", [400, 401, 429, 501, 503])
def test_expired_weather_lease_only_applies_shared_feedback(
    weather: WeatherScenario, status: int
) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def late_error(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(301 * SECOND)
        return httpx.Response(status, json=REFUSED_RUN)

    weather.answer = late_error
    weather.slice(load.pk)
    load.refresh_from_db()
    hold = history_rows("WeatherHistoryHold").get()
    assert (load.status, load.failures, load.stop_reason, load.calls) == ("loading", 0, "", 1)
    assert hold.access_refused == (status in (401, 403))
    assert hold.until == (weather.clock.now + 60 * SECOND if status == 429 else None)
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    assert _allowance(AS_OF) == len(weather.requests) == 1


@pytest.mark.parametrize("status", [403, 429])
def test_expiry_while_locking_the_provider_hold_preserves_feedback(
    weather: WeatherScenario, status: int
) -> None:
    load = _new_load(weather, _annual_plant(weather))
    weather.answer = lambda _: httpx.Response(status)
    table = history_rows("WeatherHistoryHold").model._meta.db_table

    def expire_during_hold_lock(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if weather.requests and table in sql and "FOR UPDATE" in sql:
            weather.clock.advance(301 * SECOND)
        return result

    with database.execute_wrapper(expire_during_hold_lock):
        weather.slice(load.pk)
    load.refresh_from_db()
    hold = history_rows("WeatherHistoryHold").get()
    assert hold.access_refused == (status in (401, 403))
    assert hold.until == (AS_OF + 60 * SECOND if status == 429 else None)
    assert (load.status, load.calls, load.failures) == ("loading", 1, 0)


@pytest.mark.parametrize("arrival", ["before-claim", "during-first-request", "same-request"])
def test_another_acquisition_can_fill_missing_weather_while_history_is_queued_or_running(
    weather: WeatherScenario, arrival: str
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    first = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    second = WeatherKey(Model.GFS_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {first, second}, first=TODAY - 4 * DAY)
    load = _new_load(weather, plant)
    if arrival == "before-claim":
        seed_held(plant, {first, second})
        progress = weather_history_progress(plant, weather.clock.now)
        assert progress.state == "ready"
        assert progress.load_id == load.pk
    else:

        def another_acquisition(request: httpx.Request) -> httpx.Response:
            if len(weather.requests) == 1:
                committed_elsewhere(
                    lambda: (
                        seed_held(plant, {second})
                        if arrival == "during-first-request"
                        else store_answer(request, weather.clock.now)
                    )
                )
            return weather_answer(request)

        weather.answer = another_acquisition
    weather.slice(load.pk)
    sent = [request_key(request) for _, request in weather.requests]
    assert (
        sent
        == {"before-claim": [], "during-first-request": [first], "same-request": [first, second]}[
            arrival
        ]
    )
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF)) == ("finished", len(sent), len(sent))
    assert HostedRun.objects.filter(model=first.model, first_hour=first.first_hour).count() == 1


@pytest.mark.parametrize("change", ["pause", "suspend", "delete"])
def test_delayed_weather_message_observes_the_committed_load_state(
    weather: WeatherScenario, change: str
) -> None:
    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    assert [tuple(message.args) for message in weather.publish()] == [(load.pk,)]
    if change == "pause":
        history_rows("WeatherHistoryHold").update(until=AS_OF + HOUR)
    elif change == "suspend":
        Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    else:
        load_id = load.pk
        behind_open_transaction(load.delete, lambda: weather.deliver(load_id))
    if change != "delete":
        weather.deliver(load.pk)
        load.refresh_from_db()
        assert load.status == ("queued" if change == "pause" else "cancelled")
        assert load.dispatched_at is None
    assert _allowance(AS_OF) == len(weather.requests) == 0


@pytest.mark.parametrize(
    ("change", "decision"),
    [
        ("missing-load", "LOST"),
        ("concurrent-delete", "LOST"),
        ("different-lease", "LOST"),
        ("retired-scope", "LOST"),
        ("provider-hold", "PAUSE"),
        ("recheck-not-due", "SKIP"),
        ("live-meter", "PAUSE"),
    ],
)
def test_weather_reservation_requires_a_current_lease_scope_and_purchase(
    weather: WeatherScenario, change: str, decision: str
) -> None:
    from pyracast.method_forecasts.weather_history_reservations import (
        BusyItem,
        ReservationDecision,
        ReservedCall,
        reserve_weather_call,
    )

    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_DAY, HourWindow(GATE_DAY, GATE_DAY + 3 * DAY)
    )
    token = uuid4()
    load_id = load.pk
    rows = weather.loads(plant)
    rows.update(status="loading", lease_token=token, lease_expires_at=AS_OF + 300 * SECOND)
    if change == "missing-load":
        rows.delete()
    elif change == "different-lease":
        token = uuid4()
    elif change == "retired-scope":
        Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    elif change == "provider-hold":
        history_rows("WeatherHistoryHold").update(access_refused=True)
    elif change == "recheck-not-due":
        _observe_missing_run(plant, WeatherKey(item.model, item.window.start), AS_OF - DAY)

    def reserve() -> ReservationDecision | ReservedCall | BusyItem:
        return reserve_weather_call(load_id, token, item, now=lambda: AS_OF)

    def publish_meter_while_count_is_locked(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if "hosted_weather_weatherhistoryallowance" in sql and "FOR UPDATE" in sql:
            committed_elsewhere(
                lambda: MeterRequirement.objects.filter(
                    epiascollectionjob__plant=plant,
                    period__period_start=TODAY - DAY,
                    period__collection__source_kind=EpiasSourceKind.REALTIME_GENERATION,
                ).update(background=False, status="pending", available_at=AS_OF)
            )
        return result

    if change == "concurrent-delete":
        _, result = behind_open_transaction(rows.delete, reserve)
    elif change == "live-meter":
        install_store(weather.monkeypatch)
        with database.execute_wrapper(publish_meter_while_count_is_locked):
            result = reserve()
    else:
        result = reserve()
    assert result is ReservationDecision[decision]
    if change == "retired-scope":
        assert rows.get().status == "cancelled"
    assert _allowance(AS_OF) == sum(rows.values_list("calls", flat=True)) == 0
    assert weather.requests == []


@pytest.mark.parametrize("stage", ["before-claim", "after-claim", "after-reservation"])
def test_weather_worker_observes_the_morning_boundary_after_a_slow_database_step(
    weather: WeatherScenario, stage: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    load = _new_load(weather, _annual_plant(weather))
    assert len(weather.publish()) == 1
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=59)

    def enter_morning_after(operation: Callable[..., Any]) -> Callable[..., Any]:
        def perform(*args: Any, **kwargs: Any) -> Any:
            result = operation(*args, **kwargs)
            weather.clock.advance(SECOND)
            return result

        return perform

    step = {
        "before-claim": "delivery_scope",
        "after-claim": "delivery_items",
        "after-reservation": "reserve_weather_call",
    }[stage]
    weather.monkeypatch.setattr(delivery, step, enter_morning_after(getattr(delivery, step)))
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert load.status == "queued"
    assert load.dispatched_at is None
    assert load.calls == _allowance(AS_OF) == 0
    assert weather.requests == []


def test_retry_requires_the_displayed_load_and_an_active_approved_region(
    weather: WeatherScenario,
) -> None:
    from django.contrib.admin.models import LogEntry

    from pyracast.method_forecasts.weather_history_operations import retry_weather_history

    plant = _annual_plant(weather)
    load = _new_load(weather, plant)
    weather.loads(plant).update(status="stopped", stop_reason="request_refused")
    audit_before = LogEntry.objects.count()
    access = Platform(weather.admin)
    assert not retry_weather_history(
        access, plant.region.tenant_id, plant.pk, AS_OF, load_id=load.pk + 1
    )
    assert not retry_weather_history(
        access,
        plant.region.tenant_id,
        plant.pk,
        AS_OF,
        load_id=load.pk,
        expected_access_refused=True,
    )
    Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    assert not retry_weather_history(
        access, plant.region.tenant_id, plant.pk, AS_OF, load_id=load.pk
    )
    assert weather.loads(plant).get().status == "stopped"
    assert LogEntry.objects.count() == audit_before
    assert _allowance(AS_OF) == 0


@pytest.mark.parametrize("initial", ["stopped-refusal", "queued-refusal", "stopped-empty"])
def test_weather_load_resumes_through_its_existing_retry_or_queued_schedule(
    weather: WeatherScenario, initial: str
) -> None:
    from django.contrib.admin.models import LogEntry

    if initial == "stopped-empty":
        keys = [WeatherKey(Model.ICON_GLOBAL, midnight(JUNE))]
        plant = _missing_keys(weather, set(keys))
    else:
        plant, keys = _incident_pair(weather)
    queued = initial == "queued-refusal"
    calls, failures = (6, 3) if queued else (12, 6)
    scheduled = AS_OF + HOUR if queued else None
    reason = {
        "stopped-refusal": "request_refused",
        "queued-refusal": "",
        "stopped-empty": "provider_run_empty",
    }[initial]
    load = history_load(
        plant,
        "queued" if queued else "stopped",
        calls=calls,
        planned=len(keys),
        first_day=JUNE,
        attempts=failures,
        failures=failures,
        stop_reason=reason,
        next_attempt_at=scheduled,
    )
    other = _annual_plant(weather, name="Still stopped", longitude=36)
    other_load = history_load(other, "stopped", calls=1, stop_reason="request_refused")
    history_rows("WeatherHistoryAllowance").create(month=AS_OF.date().replace(day=1), calls=20)
    audit = LogEntry.objects.filter(
        user=weather.admin, content_type__model="region", object_id=str(plant.region_id)
    )
    audit_before = audit.count()
    assert weather.publish() == []
    assert _allowance(AS_OF) == 20
    assert delivery_health(AS_OF).counts["weather_history_stopped"] == (1 if queued else 2)

    form: dict[str, str] | None = None
    url = reverse("admin:workspace_plant", args=(plant.region_id,))
    if scheduled is not None:
        weather.clock.now = scheduled - timedelta(microseconds=1)
        assert weather.publish() == []
        weather.clock.now = scheduled
    else:
        if initial == "stopped-empty":
            assert "Stopped: The weather service returned no data" in weather.page(plant)
            assert "Durdu: Hava servisi veri döndürmedi" in weather.page(plant, "tr")
        action = "retry_weather_history"
        form = form_fields(weather.client.get(url).content, action) | {"action": action}
        assert form == {"action": action, "load_id": str(load.pk), "reason": "local"}
        result = weather.client.post(url, form, follow=True)
        assert result.redirect_chain == [(f"{url}#weather-history", 302)]
        assert b"Weather history will try again." in result.content
        load.refresh_from_db()
        assert (load.status, load.failures, load.attempts, load.calls) == ("queued", 0, 6, 12)
        assert load.next_attempt_at == AS_OF
        stale = weather.client.post(url, form, follow=True)
        assert b"Nothing to retry." in stale.content
        assert audit.count() == audit_before + 1
        assert (
            f"Weather history load {load.pk}: cleared {reason}."
            == audit.latest("pk").change_message
        )

    assert weather.requests == []
    assert _allowance(AS_OF) == 20
    if initial == "stopped-empty":
        weather.answer = lambda request: weather_answer(request, empty=True)
    else:
        weather.answer = verified_absence
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, load.attempts, load.failures, load.stop_reason) == (
        "finished",
        calls + len(keys),
        failures + 1,
        0,
        "",
    )
    assert list(weather.loads(plant).values_list("pk", flat=True)) == [load.pk]
    assert [request_key(request) for _, request in weather.requests] == keys
    assert _allowance(AS_OF) == 20 + len(keys)
    assert delivery_health(weather.clock.now).counts["weather_history_stopped"] == 1
    other_load.refresh_from_db()
    assert (other_load.status, other_load.calls, other_load.stop_reason) == (
        "stopped",
        1,
        "request_refused",
    )
    if form is not None:
        before = weather.loads(plant).values().get()
        stale = weather.client.post(url, form, follow=True)
        assert b"Nothing to retry." in stale.content
        assert weather.loads(plant).values().get() == before
    assert audit.count() == audit_before + int(not queued)
    assert len(weather.requests) == len(keys)
    assert _allowance(AS_OF) == 20 + len(keys)


def test_a_nighttime_gap_does_not_trigger_a_paid_recovery(weather: WeatherScenario) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 3 * DAY)
    plant = _missing_keys(weather, {key}, first=TODAY - 5 * DAY)
    seed_held(plant, {key}, fetched_at=key.first_hour + HOUR, missing_hour=0)
    assert _quote(plant, AS_OF).planned == 0
    weather.reconcile()
    assert not weather.loads(plant).exists()
    assert weather.requests == []


def test_unapproved_meter_readings_do_not_fund_an_initial_weather_estimate(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.plants.parameters import declaration

    plant = weather.plant(approved=False)
    record = declaration(plant)
    assert isinstance(record, PlantSubmission)
    assert plant.current_configuration_id is None
    EpiasConnection.objects.create(
        plant=plant, provider_plant_id=1, eic="40X0000000000001", name="Meter"
    )
    quote = quote_weather_history(plant, AS_OF, approval=record)
    assert (quote.planned, quote.waiting) == (0, True)
    assert weather.requests == []


def test_reconciliation_reports_both_failed_plants_and_continues_with_a_healthy_one(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.background.failures import ItemsFailedError
    from pyracast.method_forecasts import weather_history_reconcile as planner

    first = _new_load(weather, _annual_plant(weather))
    failed = _annual_plant(weather, name="Second", longitude=36)
    healthy = _annual_plant(weather, name="Third", longitude=37)

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("fixture failure")

    with monkeypatch.context() as fault:
        fault.setattr(planner, "delivery_scope", fail)
        fault.setattr(planner, "meter_evidence", fail)
        with pytest.raises(ItemsFailedError) as error:
            planner.reconcile_weather_history(AS_OF)
    assert error.value.count == 2
    assert "weather_history_cancel_failed" in caplog.text
    assert "weather_history_plan_failed" in caplog.text
    weather.reconcile()
    first.refresh_from_db()
    assert first.status == "queued"
    assert not weather.loads(failed).exists()
    assert weather.loads(healthy).get().status == "queued"
    assert weather.requests == []


def test_two_planners_leave_one_open_load_when_the_plant_lock_is_released(
    weather: WeatherScenario,
) -> None:
    from tests.support.weather_loads import history_load

    plant = _annual_plant(weather)

    def plan_first() -> int:
        Plant.objects.select_for_update().get(pk=plant.pk)
        return int(history_load(plant, "queued").pk)

    first, _ = behind_open_transaction(plan_first, weather.reconcile)
    assert list(weather.loads(plant).values_list("pk", flat=True)) == [first]
    assert weather.requests == []


def test_planning_yields_if_meter_selection_runs_into_the_morning_window(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner
    from pyracast.method_forecasts.weather_history_eligibility import (
        HistorySite,
        MeterEvidence,
        meter_evidence,
    )

    plant = _annual_plant(weather)

    def slow_selection(plant: Plant, site: HistorySite, now: datetime) -> MeterEvidence:
        evidence = meter_evidence(plant, site, now)
        weather.clock.now = AS_OF.replace(hour=5, minute=30, second=0) + DAY
        return evidence

    with monkeypatch.context() as slow:
        slow.setattr(planner, "meter_evidence", slow_selection)
        weather.reconcile()
    assert not weather.loads(plant).exists()
    weather.clock.now += HOUR
    weather.reconcile()
    assert weather.loads(plant).get().status == "queued"


def test_weather_load_lock_checks_every_parent_in_its_saved_identity(
    weather: WeatherScenario,
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.weather_history_reservations import LoadIdentity

    load = _new_load(weather, _annual_plant(weather))
    other = weather.plant(name="Other workspace")
    identity = LoadIdentity.for_load(load.pk)
    assert identity is not None
    with transaction.atomic():
        assert replace(identity, tenant_id=-1).lock() is None
        assert replace(identity, tenant_id=other.region.tenant_id).lock() is None
        assert replace(identity, plant_id=other.pk).lock() is None
        assert identity.lock() == (load, load.plant)


def test_history_cancellation_keeps_its_first_completion_time(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_state import cancel_load

    load = _new_load(weather, _annual_plant(weather))
    with transaction.atomic():
        cancel_load(load, AS_OF)
        cancel_load(load, AS_OF + HOUR)
    load.refresh_from_db()
    assert (load.status, load.finished_at, load.calls) == ("cancelled", AS_OF, 0)


def test_removing_a_weather_load_keeps_the_platform_response(
    weather: WeatherScenario,
) -> None:
    load = _new_load(weather, _annual_plant(weather))

    def remove_load(request: httpx.Request) -> httpx.Response:
        committed_elsewhere(lambda: weather.loads(load.plant).delete())
        return weather_answer(request)

    weather.answer = remove_load
    weather.slice(load.pk)
    assert not weather.loads(load.plant).exists()
    assert HostedRun.objects.count() == 1
    assert _allowance(AS_OF) == len(weather.requests) == 1


def test_mismatched_series_from_the_weather_adapter_cannot_be_stored(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from pyracast.hosted_weather.fetching import fetch_history_item
    from pyracast.openmeteo.series import ModelSeries

    load = _new_load(weather, _annual_plant(weather))

    def mismatched_series(*args: Any, **kwargs: Any) -> ModelSeries:
        series = fetch_history_item(*args, **kwargs)
        return replace(series, run=None)

    monkeypatch.setattr(
        "pyracast.method_forecasts.weather_history_delivery.fetch_history_item", mismatched_series
    )
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.stop_reason) == ("stopped", "unreadable_response")
    assert not HostedRun.objects.exists()
    assert _allowance(AS_OF) == len(weather.requests) == 1


def test_a_limited_load_with_no_remaining_production_days_waits_for_new_data(
    weather: WeatherScenario,
) -> None:
    plant = _annual_plant(weather, measured=False)
    load = _new_load(weather, plant)
    weather.loads(plant).update(status="limit")
    MeterRequirement.objects.filter(epiascollectionjob__plant=plant).update(status="superseded")
    EpiasCollectionJob.objects.filter(plant=plant).update(status="superseded")
    assert "Waiting for production data" in weather.page(plant)
    load.refresh_from_db()
    assert (load.status, load.calls) == ("limit", 0)
    assert weather.requests == []


def test_reconciliation_tolerates_a_region_purged_after_open_loads_are_listed(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner
    from tests.support.concurrency import paused_in

    plant = _annual_plant(weather)
    _new_load(weather, plant)

    def purge() -> None:
        trash_region(_member(plant), plant.region.tenant_id, plant.region_id)
        purge_expired(AS_OF + RETENTION + SECOND)

    paused_in(monkeypatch, planner, "lock_history_plant", weather.reconcile, purge)
    assert not Region.objects.filter(pk=plant.region_id).exists()
    assert not weather.loads(plant).exists()
    assert weather.requests == []


def test_a_worker_losing_its_lease_during_storage_keeps_the_acquisition(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import answers
    from pyracast.hosted_weather.store import insert_run

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {key}, first=TODAY - 3 * DAY)
    load = _new_load(weather, plant)

    def slow_store(*args: Any, **kwargs: Any) -> None:
        insert_run(*args, **kwargs)
        weather.clock.advance(301 * SECOND)

    with monkeypatch.context() as slow:
        slow.setattr(answers, "insert_run", slow_store)
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls) == ("loading", 1)
    assert HostedRun.objects.filter(
        model=key.model, kind=key.kind, first_hour=key.first_hour
    ).exists()
    assert _allowance(AS_OF) == 1
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, len(weather.requests), _allowance(AS_OF)) == (
        "finished",
        1,
        1,
        1,
    )
    assert (
        HostedRun.objects.get(model=key.model, kind=key.kind, first_hour=key.first_hour).version
        == 1
    )


def test_weather_redelivery_keeps_an_acquisition_committed_before_the_worker_stopped(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = _missing_keys(weather, {key}, first=TODAY - 3 * DAY)
    load = _new_load(weather, plant)

    def interrupt_finish(*args: object, **kwargs: object) -> None:
        raise InterruptedDeliveryError

    with monkeypatch.context() as interrupted:
        interrupted.setattr(delivery, "_finish_slice", interrupt_finish)
        with pytest.raises(InterruptedDeliveryError):
            weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, _allowance(AS_OF)) == ("loading", 1, 1)
    acquisition = HostedRun.objects.get(model=key.model, first_hour=key.first_hour)

    weather.clock.now = load.lease_expires_at
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.calls, len(weather.requests), _allowance(AS_OF)) == (
        "finished",
        1,
        1,
        1,
    )
    assert HostedRun.objects.get(model=key.model, first_hour=key.first_hour).pk == acquisition.pk


def test_weather_backfill_follows_widened_serving_predicate_and_buys_nothing_for_refused_layouts(
    weather: WeatherScenario,
) -> None:
    from pyracast.plants.capacity import (
        CapacityArray,
        OtherGenerationSpec,
        StorageSpec,
        record_capacity,
    )
    from pyracast.plants.models import (
        ArrayPlacement,
        CapacityOrigin,
        MeasurementBasis,
        MountKind,
        StorageCoupling,
        ThermalClass,
    )
    from tests.support.method_issues import TRACKING_ARRAYS

    fixed_declared = (
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.ROOF,
            mount=MountKind.FIXED,
            tilt=12.0,
            azimuth=180.0,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.SEMI_INTEGRATED,
        ),
    )
    custom_tracker = (
        CapacityArray(
            dc_share=Decimal("1.000000"),
            placement=ArrayPlacement.GROUND,
            mount=MountKind.SINGLE_AXIS,
            axis_azimuth=200.0,
            gcr=0.40,
            max_angle=60.0,
            backtrack=False,
            gamma_pdc=-0.0035,
            thermal_class=ThermalClass.FREESTANDING,
        ),
    )

    # 1. Declared fixed roof (net_export) gets a load.
    fixed_net = weather.plant("Fixed net roof", longitude=35.0, mounting="fixed")
    record_capacity(
        fixed_net,
        (Row(1, DECLARED_START, 12.0, 14.0, arrays=fixed_declared),),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=AS_OF,
        revision=2,
    )
    weather.connect(fixed_net)

    # 2. Declared fixed roof (ac_generation with imported observations) gets a load.
    fixed_ac = weather.plant(
        "Fixed AC roof",
        longitude=35.5,
        mounting="fixed",
        reference_days=(TODAY - 2 * DAY,),
    )
    assert fixed_ac.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=fixed_ac.current_configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    record_capacity(
        fixed_ac,
        (Row(1, DECLARED_START, None, 14.0, inverter_capacity_mw=14.0, arrays=fixed_declared),),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=AS_OF,
        revision=2,
    )
    _record_day(fixed_ac, TODAY - 2 * DAY)

    # 3. Custom single-axis tracker gets a load.
    custom = weather.plant("Custom tracker", longitude=36.0, mounting="tracking")
    record_capacity(
        custom,
        (Row(1, DECLARED_START, 50.0, 60.0, arrays=custom_tracker),),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=AS_OF,
        revision=2,
    )
    weather.connect(custom)

    for _ in range(3):
        weather.reconcile()
    for served in (fixed_net, fixed_ac, custom):
        load = weather.loads(served).get()
        assert load.status == "queued"
        assert load.planned > 0

    # 4. Every Ruling 3 refusal creates zero loads and makes zero provider requests.
    refused_specs: list[tuple[str, str, Row]] = [
        (
            "dual_axis",
            MeasurementBasis.NET_EXPORT,
            Row(
                1,
                DECLARED_START,
                70.0,
                90.0,
                arrays=(
                    CapacityArray(
                        dc_share=Decimal("1.000000"),
                        placement=ArrayPlacement.GROUND,
                        mount=MountKind.DUAL_AXIS,
                        gamma_pdc=-0.0035,
                        thermal_class=ThermalClass.FREESTANDING,
                    ),
                ),
            ),
        ),
        (
            "other_mount",
            MeasurementBasis.NET_EXPORT,
            Row(
                1,
                DECLARED_START,
                70.0,
                90.0,
                arrays=(
                    CapacityArray(
                        dc_share=Decimal("1.000000"),
                        placement=ArrayPlacement.GROUND,
                        mount=MountKind.OTHER,
                        other_description="Vertical panels",
                        gamma_pdc=-0.0035,
                        thermal_class=ThermalClass.FREESTANDING,
                    ),
                ),
            ),
        ),
        (
            "assumed_azimuth",
            MeasurementBasis.NET_EXPORT,
            Row(
                1,
                DECLARED_START,
                70.0,
                90.0,
                arrays=(
                    CapacityArray(
                        dc_share=Decimal("1.000000"),
                        placement=ArrayPlacement.ROOF,
                        mount=MountKind.FIXED,
                        tilt=15.0,
                        azimuth=180.0,
                        gamma_pdc=-0.0035,
                        thermal_class=ThermalClass.SEMI_INTEGRATED,
                        provenance={"azimuth": "assumed"},
                    ),
                ),
            ),
        ),
        (
            "net_zero_export",
            MeasurementBasis.NET_EXPORT,
            Row(1, DECLARED_START, 0.0, 90.0, arrays=TRACKING_ARRAYS),
        ),
        (
            "net_null_export",
            MeasurementBasis.NET_EXPORT,
            Row(1, DECLARED_START, None, 90.0, arrays=TRACKING_ARRAYS),
        ),
        (
            "ac_export_below_ac",
            MeasurementBasis.AC_GENERATION,
            Row(1, DECLARED_START, 60.0, 90.0, inverter_capacity_mw=80.0, arrays=TRACKING_ARRAYS),
        ),
        (
            "ac_zero_export",
            MeasurementBasis.AC_GENERATION,
            Row(1, DECLARED_START, 0.0, 90.0, inverter_capacity_mw=80.0, arrays=TRACKING_ARRAYS),
        ),
        (
            "ac_missing_ac",
            MeasurementBasis.AC_GENERATION,
            Row(1, DECLARED_START, 100.0, 90.0, inverter_capacity_mw=None, arrays=TRACKING_ARRAYS),
        ),
        (
            "net_storage",
            MeasurementBasis.NET_EXPORT,
            Row(
                1,
                DECLARED_START,
                70.0,
                90.0,
                arrays=TRACKING_ARRAYS,
                storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
            ),
        ),
        (
            "ac_dc_storage",
            MeasurementBasis.AC_GENERATION,
            Row(
                1,
                DECLARED_START,
                100.0,
                90.0,
                inverter_capacity_mw=80.0,
                arrays=TRACKING_ARRAYS,
                storage=StorageSpec(present=True, coupling=StorageCoupling.DC),
            ),
        ),
        (
            "ac_unknown_coupling_storage",
            MeasurementBasis.AC_GENERATION,
            Row(
                1,
                DECLARED_START,
                100.0,
                90.0,
                inverter_capacity_mw=80.0,
                arrays=TRACKING_ARRAYS,
                storage=StorageSpec(present=True, coupling=None),
            ),
        ),
        (
            "net_other_gen",
            MeasurementBasis.NET_EXPORT,
            Row(
                1,
                DECLARED_START,
                70.0,
                90.0,
                arrays=TRACKING_ARRAYS,
                other_generation=OtherGenerationSpec(present=True, kind="wind"),
            ),
        ),
    ]
    refused_plants: list[Plant] = []
    for index, (label, basis, refused_row) in enumerate(refused_specs, 1):
        refused_plant = weather.plant(
            f"Refused {label}",
            longitude=37.0 + index * 0.2,
            mounting="tracking",
            reference_days=(TODAY - 2 * DAY,),
        )
        assert refused_plant.current_configuration_id is not None
        PlantConfiguration.objects.filter(pk=refused_plant.current_configuration_id).update(
            measurement_basis=basis
        )
        record_capacity(
            refused_plant,
            (refused_row,),
            actor=weather.admin,
            origin=CapacityOrigin.PLATFORM,
            recorded_at=AS_OF,
            revision=2,
        )
        _record_day(refused_plant, TODAY - 2 * DAY)
        refused_plants.append(refused_plant)

    weather.reconcile()
    for refused_plant in refused_plants:
        assert weather.loads(refused_plant).count() == 0
    assert weather.requests == []

    # 5. Changing layout or measurement basis to a refused state cancels an open load.
    record_capacity(
        fixed_net,
        (
            Row(
                1,
                DECLARED_START,
                12.0,
                14.0,
                arrays=fixed_declared,
                storage=StorageSpec(present=True, coupling=StorageCoupling.AC),
            ),
        ),
        actor=weather.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=AS_OF + SECOND,
        revision=3,
    )
    assert custom.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=custom.current_configuration_id).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    weather.reconcile()
    assert weather.loads(fixed_net).get().status == "cancelled"
    assert weather.loads(custom).get().status == "cancelled"
    assert weather.loads(fixed_ac).get().status == "queued"
    assert weather.requests == []
