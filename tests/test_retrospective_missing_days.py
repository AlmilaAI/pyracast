from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.core import mail
from django.db import OperationalError, connections
from django.db.models import F
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import Member as Operator
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError
from pyracast.forecast_method.contract import Member
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WeatherFeed,
    WithdrawalReplacementState,
)
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasCollectionJob, MeterCollection, MeterRequirement
from pyracast.metering.requirements import seed_collection
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import day_ahead_slot, start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import (
    ForecastSeries,
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionImportJob,
)
from pyracast.plants.performance import plant_production_comparison
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.incident_calibration import incident
from tests.support.job_states import fail_meter_requirements, seed_completed_meter_history
from tests.support.meter_periods import Meter
from tests.support.metering import PROVIDER_PLANT, connect, run_admitted_epias_job
from tests.support.method_issues import (
    capacity_of,
    count_stations,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.retrospective import (
    NOW,
    TIMES,
    held_issue,
    held_run,
    retrospective_plant,
)
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)

LAST = date(2026, 12, 1)
QUALIFYING = [LAST, LAST - STEP, LAST - 2 * STEP]
# The sixtieth day with production is the day before the first qualifying day.
PRODUCTION_FROM = QUALIFYING[-1] - 60 * STEP
OLDER_MORNING = timedelta(hours=1, minutes=10)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    system, plant, facts = retrospective_plant(monkeypatch)
    CollectionJob.objects.update(status="succeeded")
    count_stations(plant, system.admin, NOW)
    scenario = Morning(system, plant, facts, monkeypatch, now=NOW + STEP)
    monkeypatch.setattr(timezone, "now", lambda: scenario.now)
    recorded_access(monkeypatch, settings)
    scenario.transport()
    fake_version(monkeypatch)
    for day in (*QUALIFYING, QUALIFYING[-1] - STEP):
        for member in (Member.ICON_GLOBAL, Member.GFS):
            held_run(
                datetime.combine(day - STEP, datetime.min.time(), UTC),
                fetched_at=NOW,
                member=member,
            )
    return scenario


def weather_arrives(site: Morning) -> None:
    weather_feed(site.plant, entry_complete_at=NOW, recent_entry_complete_at=NOW)


def production_arrives(site: Morning, first: date = PRODUCTION_FROM, last: date = LAST) -> None:
    for offset in range((last - first).days):
        site.meter_day(first + offset * STEP)


def planned_days(site: Morning) -> list[date]:
    reconcile(site.now)
    request = RetrospectiveRequest.objects.get(plant=site.plant, status="open")
    assert (request.origin, request.actor_id) == ("automatic", None)
    return list(
        request.units.filter(status="pending")
        .order_by("-target_date")
        .values_list("target_date", flat=True)
    )


def plans_nothing(site: Morning) -> None:
    before = RetrospectiveRequest.objects.count()
    for _ in range(2):
        reconcile(site.now)
    assert RetrospectiveRequest.objects.count() == before


def deliver(site: Morning) -> list[tuple[date, str, str]]:
    units = RetrospectiveUnit.objects.filter(request__plant=site.plant, status="pending")
    ids = list(units.order_by("-target_date").values_list("pk", flat=True))
    for unit in ids:
        deliver_retrospective_unit(unit)
    return list(
        RetrospectiveUnit.objects.filter(pk__in=ids)
        .order_by("-target_date")
        .values_list("target_date", "outcome", "reason")
    )


def estimated_days(site: Morning) -> list[date]:
    return list(
        MethodIssue.objects.filter(plant=site.plant, origin=MethodIssueOrigin.RETROSPECTIVE)
        .order_by("-target_date")
        .values_list("target_date", flat=True)
    )


def test_a_new_plant_fills_its_qualifying_days_and_then_rests(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    assert planned_days(site) == QUALIFYING
    assert deliver(site) == [(day, "computed", "") for day in QUALIFYING]
    assert RetrospectiveRequest.objects.get().status == "finished"
    compared = plant_production_comparison(
        Operator(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        start_date=QUALIFYING[1],
        end_date=QUALIFYING[1],
        official_plan_read=OFFICIAL_PLAN_READ,
    )
    assert any(hour.forecast_energy_mwh is not None for hour in compared.days[0].hours)
    plans_nothing(site)
    assert site.received == []
    assert mail.outbox == []
    assert not NotificationDelivery.objects.exists()


def test_an_outage_entered_half_way_leaves_no_qualifying_day_empty(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    newest = RetrospectiveUnit.objects.get(target_date=LAST)
    deliver_retrospective_unit(newest.pk)
    assert estimated_days(site) == [LAST]
    first = MethodIssue.objects.get(origin=MethodIssueOrigin.RETROSPECTIVE)
    site.now += HOUR
    starts_at = datetime(2026, 11, 25, 9, tzinfo=UTC)
    row = incident(site.system, site.plant, starts_at, starts_at + HOUR)
    for _ in range(6):
        reconcile(site.now)
        deliver(site)
    assert estimated_days(site) == QUALIFYING
    issues = MethodIssue.objects.filter(origin=MethodIssueOrigin.RETROSPECTIVE)
    assert not issues.filter(pk=first.pk).exists()
    for issue in issues:
        assert issue.inputs["incident_revision_ids"] == [row.revisions.get().pk]
    plans_nothing(site)


def test_days_wait_for_the_whole_weather_history(site: Morning) -> None:
    production_arrives(site)
    weather_feed(site.plant)
    plans_nothing(site)
    WeatherFeed.objects.update(
        entry_complete_at=NOW, recent_entry_complete_at=NOW, entry_remaining_items=0
    )
    assert planned_days(site) == QUALIFYING


def test_a_short_file_plans_nothing_until_older_production_arrives(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site, first=LAST - 14 * STEP)
    plans_nothing(site)
    production_arrives(site, first=LAST - 61 * STEP, last=LAST - 14 * STEP)
    assert planned_days(site) == QUALIFYING[:2]
    deliver(site)
    production_arrives(site, first=PRODUCTION_FROM, last=LAST - 61 * STEP)
    assert planned_days(site) == QUALIFYING[2:]


@pytest.mark.parametrize("status", ["queued", "writing"])
def test_days_wait_until_a_confirmed_upload_is_saved(site: Morning, status: str) -> None:
    weather_arrives(site)
    production_arrives(site)
    configuration = site.plant.current_configuration
    assert configuration is not None
    lease = (
        {"lease_token": uuid4(), "lease_expires_at": site.now + HOUR} if status == "writing" else {}
    )
    upload = ProductionImportJob.objects.create(
        plant=site.plant,
        configuration=configuration,
        actor=site.system.member,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        capacity_revision=capacity_of(site.plant).revision,
        file_name="meter.csv",
        file_sha256="f" * 64,
        file_size=10,
        file_format="csv",
        status=status,
        cutoff_at=site.now,
        available_at=site.now + HOUR,
        expires_at=site.now + STEP,
        **lease,
    )
    plans_nothing(site)
    ProductionImportJob.objects.filter(pk=upload.pk).update(
        status="succeeded", finished_at=site.now, lease_token=None, lease_expires_at=None
    )
    assert planned_days(site) == QUALIFYING


def test_production_of_another_measurement_than_the_calculation_reads_plans_nothing(
    site: Morning,
) -> None:
    weather_arrives(site)
    first = site.plant.current_configuration
    assert first is not None
    corrected = PlantConfiguration.objects.get(pk=first.pk)
    corrected.pk = None
    corrected.revision = first.revision + 1
    corrected.created_at = site.now
    corrected.save(force_insert=True)
    Plant.objects.filter(pk=site.plant.pk).update(current_configuration=corrected)
    site.plant.refresh_from_db()
    production_arrives(site)
    first_settings = PlantConfiguration.objects.filter(pk=first.pk)
    first_settings.update(measurement_basis="ac_generation")
    plans_nothing(site)
    first_settings.update(measurement_basis=corrected.measurement_basis)
    assert planned_days(site) == QUALIFYING


def test_a_market_plant_waits_for_its_readings_and_counts_them(site: Morning) -> None:
    weather_arrives(site)
    assert PROVIDER_PLANT.eic is not None
    feed = MeterCollection.objects.create(
        eic=PROVIDER_PLANT.eic,
        provider_plant_id=PROVIDER_PLANT.id,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    seed_collection(feed, NOW)
    seed_completed_meter_history(MeterRequirement.objects.filter(status="pending"), now=NOW)
    connect(site.plant, site.system.admin, Meter())
    jobs = list(EpiasCollectionJob.objects.order_by("target_date").values_list("pk", flat=True))
    assert len(jobs) == 89
    for job in jobs[1:]:
        assert run_admitted_epias_job(job, now=site.now)
    plans_nothing(site)
    assert run_admitted_epias_job(jobs[0], now=site.now)
    site.now += HOUR
    stopped = date(2026, 9, 10)
    incident(site.system, site.plant, *local_day_bounds(stopped, site.system.region.timezone))
    # The delivered days run from 3 September and one of them stood still, so sixty days with
    # readings lie before 3 November.
    assert planned_days(site) == [LAST - offset * STEP for offset in range(29)]


def test_a_market_reading_that_never_comes_stops_holding_the_days_back(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    connect(site.plant, site.system.admin, Meter())
    plans_nothing(site)
    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=site.now,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert planned_days(site) == QUALIFYING


def test_a_file_reading_counts_while_the_market_still_owes_the_same_day(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site, first=LAST - 60 * STEP)
    connect(site.plant, site.system.admin, Meter())
    fail_meter_requirements(
        MeterRequirement.objects.filter(
            status="pending", period__period_start__lt=LAST - METER_LAG_DAYS * STEP + STEP
        ),
        now=site.now,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert MeterRequirement.objects.filter(status="pending").exists()
    assert planned_days(site) == [LAST]


def test_internal_workspaces_are_left_to_the_administrator(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    Tenant.objects.filter(pk=site.system.tenant.pk).update(is_internal=True)
    plans_nothing(site)
    Tenant.objects.filter(pk=site.system.tenant.pk).update(is_internal=False)
    assert planned_days(site) == QUALIFYING


def test_settings_from_before_a_move_plan_nothing(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    configuration = site.plant.current_configuration
    assert configuration is not None
    settings = PlantConfiguration.objects.filter(pk=configuration.pk)
    current = settings.values_list("region_revision", flat=True).get()
    settings.update(region_revision=current + 1)
    plans_nothing(site)
    settings.update(region_revision=current)
    assert planned_days(site) == QUALIFYING


@pytest.mark.parametrize("state", ["suspended", "trashed"])
def test_a_plant_that_left_service_plans_nothing(site: Morning, state: str) -> None:
    weather_arrives(site)
    production_arrives(site)
    if state == "suspended":
        Region.objects.filter(pk=site.system.region.pk).update(status="suspended")
    else:
        trash_region(Operator(site.system.member), site.system.tenant.pk, site.system.region.pk)
    plans_nothing(site)


def test_details_whose_weather_was_withdrawn_are_left_to_the_administrator(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    run = HostedRun.objects.earliest("pk")

    def revise(revision: int, altitude: float, source: HostedRun | None) -> None:
        PlantMethodFacts.objects.create(
            plant=site.plant,
            revision=revision,
            latitude=39,
            longitude=35,
            history_from=site.facts.history_from,
            altitude_m=altitude,
            recorded_at=NOW,
            source_run=source,
            origin="system" if source else "person",
            actor=None if source else site.system.admin,
            reason="" if source else "Surveyed altitude",
        )

    revise(2, run.elevation_m, run)
    HostedRunWithdrawal.objects.create(
        run=run,
        withdrawn_at=NOW,
        actor=site.system.admin,
        reason="Corrupted grid",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    plans_nothing(site)
    revise(3, 1200, None)
    assert planned_days(site) == QUALIFYING


def test_a_refused_day_waits_for_new_details(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    fake_version(site.monkeypatch, status="missing_hours")
    assert deliver(site) == [(day, "not_computed", "missing_hours") for day in QUALIFYING]
    plans_nothing(site)
    count_stations(site.plant, site.system.admin, site.now, 30)
    assert planned_days(site) == QUALIFYING


def estimated_at_an_older_morning_time(site: Morning, day: date) -> MethodIssue:
    return held_issue(
        site.facts,
        day=day,
        slot=day_ahead_slot(day).slot_at + OLDER_MORNING,
        version=ForecastSeries.OPEN_BLEND_V2,
    )


def test_a_day_estimated_at_an_older_morning_time_is_not_planned(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    estimated_at_an_older_morning_time(site, QUALIFYING[1])
    assert planned_days(site) == [QUALIFYING[0], QUALIFYING[2]]
    assert deliver(site) == [(day, "computed", "") for day in (QUALIFYING[0], QUALIFYING[2])]
    assert estimated_days(site) == QUALIFYING
    plans_nothing(site)


def test_an_outage_replaces_an_estimate_of_an_older_morning_time_without_a_second_one(
    site: Morning,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    old = [estimated_at_an_older_morning_time(site, day) for day in QUALIFYING]
    plans_nothing(site)
    site.now += HOUR
    starts_at = datetime(2026, 11, 25, 9, tzinfo=UTC)
    incident(site.system, site.plant, starts_at, starts_at + HOUR)
    assert planned_days(site) == QUALIFYING
    assert deliver(site) == [(day, "replaced", "") for day in QUALIFYING]
    assert estimated_days(site) == QUALIFYING
    assert not MethodIssue.objects.filter(pk__in=[issue.pk for issue in old]).exists()
    plans_nothing(site)


def test_a_day_refused_at_an_older_morning_time_is_tried_once_at_the_present_one(
    site: Morning,
) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    fake_version(site.monkeypatch, status="missing_hours")
    deliver(site)
    RetrospectiveUnit.objects.update(slot_at=F("slot_at") + OLDER_MORNING)
    assert planned_days(site) == QUALIFYING
    assert deliver(site) == [(day, "not_computed", "missing_hours") for day in QUALIFYING]
    plans_nothing(site)


def test_an_administrator_can_still_request_a_day_estimated_at_an_older_time(
    site: Morning,
) -> None:
    estimated_at_an_older_morning_time(site, LAST)
    request = start_retrospective(
        site.system.admin,
        site.system.region.pk,
        LAST,
        LAST,
        TIMES,
        expected_facts=site.facts.pk,
        expected_capacity=capacity_of(site.plant).pk,
        now=site.now,
    )
    unit = request.units.get()
    assert (unit.slot_at, unit.status) == (day_ahead_slot(LAST).slot_at, "pending")


def test_a_day_held_by_a_live_forecast_is_not_planned(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    held_issue(
        site.facts,
        day=QUALIFYING[1],
        slot=day_ahead_slot(QUALIFYING[1]).slot_at,
        origin=MethodIssueOrigin.LIVE,
        issued_at=NOW,
        cutoff_at=NOW - HOUR,
    )
    assert planned_days(site) == [QUALIFYING[0], QUALIFYING[2]]


def test_another_workspace_gains_nothing_from_this_plants_production(site: Morning) -> None:
    system, plant = neutral_plant(site.monkeypatch, label="other")
    enroll(system, plant, site.monkeypatch, with_feed=False)
    CollectionJob.objects.update(status="succeeded")
    site.monkeypatch.setattr(timezone, "now", lambda: site.now)
    weather_arrives(site)
    production_arrives(site)
    for _ in range(3):
        reconcile(site.now)
    deliver(site)
    assert set(RetrospectiveRequest.objects.values_list("plant_id", flat=True)) == {site.plant.pk}
    assert not MethodIssue.objects.filter(plant=plant).exists()


def test_two_scans_and_a_manual_start_share_one_request_for_missing_days(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    barrier = Barrier(3)

    def start(auto: bool) -> None:
        try:
            barrier.wait(timeout=10)
            if auto:
                reconcile(site.now)
                return
            try:
                start_retrospective(
                    site.system.admin,
                    site.system.region.pk,
                    LAST,
                    LAST,
                    TIMES,
                    expected_facts=site.facts.pk,
                    expected_capacity=capacity_of(site.plant).pk,
                    now=site.now,
                )
            except OperationalError as error:
                if not isinstance(error.__cause__, LockNotAvailable):
                    raise
            except ConflictError:
                assert RetrospectiveRequest.objects.filter(status="open").exists()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(start, [True, True, False]))
    assert RetrospectiveRequest.objects.filter(status="open").count() == 1
