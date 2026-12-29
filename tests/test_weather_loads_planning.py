from collections import OrderedDict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.db import transaction
from django.db.models import Q

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherFeed,
)
from pyracast.metering.jobs import run_epias_job
from pyracast.metering.market_priority import METER
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterCollection,
    MeterRequirement,
    MeterTransmission,
)
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.method_forecasts.weather_feed_planning import delivery_items, refresh_progress
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import Model
from pyracast.plants.capacity import Row
from pyracast.plants.measurements import Measurement, select_plant_meter
from pyracast.plants.models import (
    Plant,
    PlantConfiguration,
    PlantSubmission,
)
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import (
    change_production,
)
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import correct_location
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.job_states import complete_meter_requirements, fail_meter_requirements
from tests.support.method_issues import enrol_capacity
from tests.support.production_changes import edit
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    DECLARED_START,
    ENTRY_START,
    GATE_DAY,
    HOUR,
    JUNE,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    ZONE,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    midnight,
    missing_keys,
    new_load,
    plant_member,
    plant_without_weather,
    quote_has,
    quote_history,
    record_day,
    request_key,
    seed_facts,
    seed_held,
    shorten_history,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)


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
        seed_facts(weather, plant, JUNE if evidence == "facts" else DECLARED_START)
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
    quote = quote_history(plant, AS_OF)
    assert (quote.first_day, quote.planned) == (first, planned)
    assert all(item.kind in {"fixed_24h", "single_run"} for item in quote.keys)
    weather.reconcile()
    weather.reconcile()
    load = weather.feeds(plant).get()
    assert (
        load.entry_first_day,
        load.opened_at.replace(second=0),
        load.opened_at,
        len(delivery_items(load, weather.clock.now)),
    ) == (
        ANNUAL_FLOOR,
        AS_OF.replace(second=0),
        AS_OF,
        1984,
    )
    assert (load.mode, load.timezone, charged(load)) == ("paid", plant.region.timezone, 0)
    assert weather.requests == []


@pytest.mark.parametrize(
    ("hour", "minute", "second", "expected_models", "planned"),
    [
        (4, 59, 59, (), 264),
        (5, 0, 0, (Model.ICON_GLOBAL,), 265),
        (5, 0, 5, (Model.ICON_GLOBAL,), 265),
        (5, 29, 59, (Model.ICON_GLOBAL,), 265),
        (5, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 266),
        (6, 29, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL), 266),
        (6, 30, 0, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 267),
        (7, 59, 59, (Model.ICON_GLOBAL, Model.GFS_GLOBAL, Model.ECMWF_AIFS025_SINGLE), 267),
        (8, 0, 0, MIDNIGHT_MODELS, 268),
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
    plant = plant_without_weather(weather)
    quote = quote_history(plant, weather.clock.now)
    assert quote.planned == planned
    assert {
        model for model in MIDNIGHT_MODELS if quote_has(quote, WeatherKey(model, GATE_DAY))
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
            wrong_source = plant.pk + 1
            MeterCollection.objects.filter(metersubscription__connection=link).update(
                provider_plant_id=wrong_source
            )
            EpiasCollectionJob.objects.filter(connection=link).update(
                provider_plant={"id": wrong_source, "eic": "replaced"}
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
        record_day(plant, TODAY - DAY, quality="invalid")
    elif evidence == "superseded":
        first = datetime.combine(TODAY - DAY, datetime.min.time(), ZONE)
        identifiers = record_day(plant, TODAY - DAY)
        assert plant.current_configuration_id is not None
        change_production(
            plant_member(plant),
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
    assert quote_history(plant, AS_OF).planned == 0
    weather.reconcile()
    assert weather.feeds(plant).exists() == (evidence != "fixed")
    assert weather.requests == []


def test_manual_days_leave_gaps_and_paid_held_runs_are_shared(weather: WeatherScenario) -> None:
    first, last = TODAY - 14 * DAY, TODAY - DAY
    plant = weather.plant()
    record_day(plant, first)
    record_day(plant, last)
    gap = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - 7 * DAY))
    quote = quote_history(plant, AS_OF)
    assert quote.first_day == first
    assert quote.planned > 0
    assert not quote_has(quote, gap)
    load = new_load(weather, plant)
    assert (load.entry_first_day, len(delivery_items(load, weather.clock.now))) == (
        ANNUAL_FLOOR,
        1984,
    )

    second = weather.plant("Second workspace")
    record_day(second, first)
    record_day(second, last)
    named = {WeatherKey(item.model, item.window.start, item.kind) for item in quote.keys}
    seed_held(plant, named, mode="free")
    assert quote_history(second, AS_OF).planned == quote.planned
    seed_held(plant, named)
    weather.reconcile()
    weather.reconcile()
    assert quote_history(second, AS_OF).planned == 0
    assert weather.feeds(second).get() == load
    assert len(delivery_items(load, AS_OF)) == 1984 - quote.planned


def test_reapproval_quotes_production_at_the_reviewed_point(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.plants.parameters import declaration
    from tests.support.plant_operations import set_plant_inverter

    plant = plant_without_weather(weather, history_from=None)
    set_plant_inverter(plant, 100.0)
    seed_held(plant, complete_horizon(ANNUAL_FLOOR))
    assert quote_history(plant, AS_OF).planned == 0
    correct_location(
        Platform(weather.admin),
        plant.region_id,
        expected_revision=plant.region.revision,
        latitude=39,
        longitude=36,
        reason="Correct the recorded location",
    )
    plant = revise_plant(
        plant_member(plant),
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
    assert not weather.feeds(plant).exists()
    assert weather.requests == []
    approve_region(weather.admin, plant.region_id, AS_OF, verified_market_code=False)
    plant.refresh_from_db()
    load = new_load(weather, plant)
    assert (load.entry_first_day, len(delivery_items(load, weather.clock.now))) == (
        quote.first_day,
        quote.planned,
    )
    assert weather.requests == []


def test_only_private_preparation_waits_for_the_first_current_meter_day(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather)
    plant = weather.plant()
    link = weather.connect(plant, measured=False)
    jobs = EpiasCollectionJob.objects.filter(connection=link)
    fail_meter_requirements(
        MeterRequirement.objects.filter(epiascollectionjob__in=jobs, status="pending"),
        now=weather.clock.now,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    original_req = MeterRequirement.objects.get(
        period__collection__metersubscription__connection=link,
        period__collection__source_kind=EpiasSourceKind.REALTIME_GENERATION,
        period__period_start=TODAY - DAY,
    )
    assert original_req.status == "failed"
    assert MeterTransmission.objects.filter(requirement=original_req, status="settled").exists()
    jobs.filter(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION).update(
        status=EpiasJobStatus.FAILED
    )
    jobs.filter(source_kind=EpiasSourceKind.REALTIME_GENERATION).update(
        status=EpiasJobStatus.SUPERSEDED
    )
    weather.reconcile()
    assert "Waiting for production data" in weather.page(plant)
    original = weather.feeds(plant).get()
    assert allowance_used(AS_OF) == 0
    next_night = datetime(2026, 12, 11, 1, 0, tzinfo=ZONE).astimezone(UTC)
    weather.clock.now = next_night
    enqueue_due_epias_jobs(now=next_night)
    nightly_reqs = list(
        MeterRequirement.objects.filter(
            period__collection__metersubscription__connection=link,
            period__collection__source_kind=EpiasSourceKind.REALTIME_GENERATION,
            status="pending",
            background=False,
        ).select_related("period")
    )
    yesterday_req = next(req for req in nightly_reqs if req.period.period_start == TODAY)
    target_req = next(req for req in nightly_reqs if req.period.period_start == TODAY - DAY)
    other_fg = list(
        MeterRequirement.objects.filter(status="pending", background=False)
        .exclude(pk__in=(yesterday_req.pk, target_req.pk))
        .order_by("available_at", "pk")
    )
    complete_meter_requirements(
        [yesterday_req, target_req],
        now=next_night,
        extra_live_due=lambda *_: False,
        competing=[(METER, req.pk) for req in other_fg],
        expect_next=(METER, other_fg[0].pk) if other_fg else None,
    )
    for req in (yesterday_req, target_req):
        projection = EpiasCollectionJob.objects.get(connection=link, requirement=req)
        assert run_epias_job(projection.pk, now=next_night + SECOND)
    original_req.refresh_from_db()
    target_req.refresh_from_db()
    assert original_req.status == "failed"
    assert target_req.pk != original_req.pk
    assert target_req.status == "completed"
    assert target_req.receipt_id is not None
    assert EpiasSnapshot.objects.filter(
        connection=link,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=TODAY - DAY,
        complete=True,
    ).exists()
    assert "Waiting for production data" not in weather.page(plant)
    load = new_load(weather, plant)
    assert (load.entry_first_day, load.opened_at, charged(load)) == (ENTRY_START, AS_OF, 0)
    assert load == original
    assert allowance_used(next_night) == 0
    assert weather.requests == []


def test_weather_purchases_ignore_a_committed_meter_correction(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts import weather_history_eligibility as eligibility

    day = TODAY - DAY
    plant = weather.plant()
    identifiers = record_day(plant, day)
    missing = {
        WeatherKey(Model.ICON_GLOBAL, midnight(TODAY)),
        WeatherKey(Model.GFS_GLOBAL, midnight(TODAY)),
    }
    seed_held(
        plant,
        complete_horizon(ANNUAL_FLOOR) - missing,
    )
    load = new_load(weather, plant)
    assert len(delivery_items(load, weather.clock.now)) == 2
    scans = 0

    def count_scan(*args: Any, **kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return select_plant_meter(*args, **kwargs)

    def correct_measurements() -> None:
        first = datetime.combine(day, datetime.min.time(), ZONE)
        assert plant.current_configuration_id is not None
        change_production(
            plant_member(plant),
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
    assert (load.status, charged(load), allowance_used(AS_OF)) == ("active", 2, 2)
    assert len(weather.requests) == 2
    first_request, second_request = [request_key(request) for _, request in weather.requests]
    assert HostedRun.objects.filter(
        model=first_request.model, first_hour=first_request.first_hour
    ).exists()
    assert HostedRun.objects.filter(
        model=second_request.model, first_hour=second_request.first_hour
    ).exists()
    assert scans == 0


def test_weather_recomputes_meter_days_after_eviction_and_rollback(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts import weather_history_eligibility as eligibility

    first_day, second_day = TODAY - 2 * DAY, TODAY - DAY
    first = weather.plant("First meter")
    second = weather.plant("Second meter", longitude=36)
    record_day(first, first_day)
    record_day(second, second_day)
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


def test_an_empty_weather_scope_quotes_no_work(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_eligibility import history_site
    from pyracast.method_forecasts.weather_history_planning import (
        WeatherHistoryQuote,
        WeatherScope,
        quote_scope,
    )

    site = history_site(weather.plant(), AS_OF)
    assert site is not None
    assert quote_scope(WeatherScope(site, frozenset()), AS_OF) == WeatherHistoryQuote()


def test_weather_preparation_never_attributes_shared_calls_to_a_plant(
    weather: WeatherScenario,
) -> None:
    plant = missing_keys(weather, set())
    feed = weather_feed(plant, calls=14)
    for _ in range(2):
        weather.clock.advance(31 * SECOND)
        weather.reconcile()
        assert weather.feeds(plant).get().entry_complete_at is not None
    assert "Calls in previous load: 14" not in weather.page(plant)
    weather.clock.advance(31 * SECOND)
    assert charged(feed) == 14
    assert "0 calls in this load" not in weather.page(plant)


def test_a_nighttime_gap_does_not_trigger_a_paid_recovery(weather: WeatherScenario) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY - 3 * DAY)
    plant = missing_keys(weather, {key}, first=TODAY - 5 * DAY)
    seed_held(plant, {key}, fetched_at=key.first_hour + HOUR, missing_hour=0)
    assert quote_history(plant, AS_OF).planned == 0
    weather.reconcile()
    assert weather.feeds(plant).get().entry_complete_at == AS_OF
    assert weather.publish() == []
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

    first = new_load(weather, plant_without_weather(weather))
    failed = plant_without_weather(weather, name="Second", longitude=36)
    healthy = plant_without_weather(weather, name="Third", longitude=37)

    def fail(feed: WeatherFeed, now: datetime) -> None:
        if feed.longitude in (35, 36):
            raise RuntimeError("fixture failure")
        refresh_progress(feed, now)

    with monkeypatch.context() as fault:
        fault.setattr(planner, "refresh_progress", fail)
        with pytest.raises(ItemsFailedError) as error:
            planner.reconcile_weather_feeds(AS_OF)
    assert error.value.count == 2
    assert caplog.text.count("weather_feed_reconcile_failed") == 2
    assert weather.feeds(healthy).get().next_work_at == AS_OF
    weather.reconcile()
    first.refresh_from_db()
    assert first.status == "active"
    assert weather.feeds(failed).get().status == "active"
    assert weather.feeds(healthy).get().status == "active"
    assert weather.requests == []


def test_two_planners_leave_one_open_load_when_the_plant_lock_is_released(
    weather: WeatherScenario,
) -> None:
    from tests.support.weather_loads import weather_feed

    plant = plant_without_weather(weather)

    def plan_first() -> int:
        Plant.objects.select_for_update().get(pk=plant.pk)
        return int(weather_feed(plant, "active").pk)

    first, _ = behind_open_transaction(plan_first, weather.reconcile)
    assert list(weather.feeds(plant).values_list("pk", flat=True)) == [first]
    assert weather.requests == []


def test_planning_yields_if_qualification_runs_into_the_morning_window(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner

    plant = plant_without_weather(weather)
    weather.feeds(plant).delete()
    from pyracast.method_forecasts.weather_feeds import qualifying_feed_site as qualify

    def slow_selection(plant: Plant, now: datetime) -> bool:
        result = qualify(plant, now)
        weather.clock.now = AS_OF.replace(hour=5, minute=30, second=0) + DAY
        return result

    with monkeypatch.context() as slow:
        slow.setattr(planner, "qualifying_feed_site", slow_selection)
        weather.reconcile()
    assert not weather.feeds(plant).exists()
    weather.clock.now += 5 * HOUR
    weather.reconcile()
    assert weather.feeds(plant).get().status == "active"


def test_discovery_locks_all_parents_before_qualifying_a_plant(weather: WeatherScenario) -> None:
    from pyracast.method_forecasts.weather_history_state import lock_history_plant

    plant = plant_without_weather(weather)
    other = weather.plant(name="Other workspace")
    tenant = plant.region.tenant_id
    region = plant.region_id
    with transaction.atomic():
        assert lock_history_plant(-1, region, plant.pk) is None
        assert lock_history_plant(other.region.tenant_id, region, plant.pk) is None
        assert lock_history_plant(tenant, region, other.pk) is None
        assert lock_history_plant(tenant, region, plant.pk) == plant


def test_a_limited_load_with_no_remaining_production_days_waits_for_new_data(
    weather: WeatherScenario,
) -> None:
    plant = plant_without_weather(weather, measured=False)
    load = new_load(weather, plant)
    weather.feeds(plant).update(entry_limit_reached=True)
    MeterRequirement.objects.filter(epiascollectionjob__plant=plant).update(status="superseded")
    EpiasCollectionJob.objects.filter(plant=plant).update(status="superseded")
    assert "Initial limit reached" in weather.page(plant)
    assert quote_history(plant, AS_OF).waiting
    load.refresh_from_db()
    assert (load.status, charged(load)) == ("active", 0)
    assert load.entry_limit_reached
    assert weather.requests == []


def test_reconciliation_tolerates_a_region_purged_after_open_loads_are_listed(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_reconcile as planner
    from tests.support.concurrency import paused_in

    plant = plant_without_weather(weather)
    new_load(weather, plant)

    def purge() -> None:
        trash_region(plant_member(plant), plant.region.tenant_id, plant.region_id)
        purge_expired(AS_OF + RETENTION + SECOND)

    paused_in(monkeypatch, planner, "_progress", weather.reconcile, purge)
    assert not Region.objects.filter(pk=plant.region_id).exists()
    assert weather.feeds(plant).get().status == "active"
    assert weather.requests == []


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
    record_day(fixed_ac, TODAY - 2 * DAY)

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
        load = weather.feeds(served).get()
        assert load.status == "active"
        assert len(delivery_items(load, weather.clock.now)) > 0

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
            mounting="fixed",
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
        record_day(refused_plant, TODAY - 2 * DAY)
        refused_plants.append(refused_plant)

    weather.reconcile()
    for refused_plant in refused_plants:
        assert weather.feeds(refused_plant).count() == 0
    assert weather.requests == []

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
    assert weather.feeds(fixed_net).get().status == "active"
    assert weather.feeds(custom).get().status == "active"
    assert weather.feeds(fixed_ac).get().status == "active"
    assert weather.requests == []
