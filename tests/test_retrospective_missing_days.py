from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from threading import Barrier

import pytest
from django.core import mail
from django.db import OperationalError, connections
from django.db.models import F
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import Member as Operator
from pyracast.accounts.models import Tenant
from pyracast.errors import ConflictError
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WeatherFeed,
    WithdrawalReplacementState,
)
from pyracast.local_time import local_day_bounds
from pyracast.metering.collection_models import Coverage
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobError,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
)
from pyracast.metering.requirements import seed_collection
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import day_ahead_slot, start_retrospective
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.method_forecasts.retrospective_throttle import live_priority
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.api import OFFICIAL_PLAN_READ
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.performance import plant_production_comparison
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from pyracast.weather_centres.runs import cloud_run
from tests.support.centre_weather import keep, keep_point_history_gaps
from tests.support.immutable_rows import replace_rows
from tests.support.incidents import incident
from tests.support.job_states import (
    background_meter_competing,
    fail_meter_requirements,
    seed_completed_meter_history,
)
from tests.support.meter_periods import Meter, collected
from tests.support.metering import (
    PROVIDER_PLANT,
    connect,
    run_admitted_epias_job,
    shorten_meter_history,
)
from tests.support.method_issues import (
    capacity_of,
    count_stations,
    enroll,
    fake_version,
    neutral_plant,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.past_days import (
    LAST,
    OLDER_MORNING,
    PRODUCTION_FROM,
    QUALIFYING,
    confirmed_upload,
    deliver,
    estimated_at_an_older_morning_time,
    estimated_days,
    planned_days,
    plans_nothing,
    production_arrives,
    upload_saved,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.retrospective import (
    NOW,
    TIMES,
    held_issue,
)
from tests.support.trash_operations import sibling_plant
from tests.support.weather_loads import weather_feed

pytestmark = pytest.mark.django_db(transaction=True)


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
    latitude, longitude = site.plant.region.latitude, site.plant.region.longitude
    keep_point_history_gaps(latitude, longitude, site.now, without_clouds=LAST)
    plans_nothing(site)

    keep(Site(latitude, longitude, 0), cloud_run(LAST))
    assert planned_days(site) == QUALIFYING
    assert [outcome for _, outcome, _ in deliver(site)] == ["computed"] * len(QUALIFYING)
    plans_nothing(site)


def test_days_are_planned_while_another_plant_waits_for_the_market(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    connect(sibling_plant(site.system), site.system.admin)
    MeterRequirement.objects.update(background=False, available_at=site.now)
    assert live_priority(site.now)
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
    upload = confirmed_upload(site, status)
    plans_nothing(site)
    upload_saved(site, upload)
    assert planned_days(site) == QUALIFYING


def test_production_of_the_former_meter_point_plans_nothing(site: Morning) -> None:
    weather_arrives(site)
    first = site.plant.current_configuration
    assert first is not None
    corrected = PlantConfiguration.objects.get(pk=first.pk)
    corrected.pk = None
    corrected.revision = first.revision + 1
    corrected.created_at = site.now
    corrected.save(force_insert=True)
    replace_rows(PlantConfiguration.objects.filter(pk=first.pk), measurement_basis="ac_generation")
    site.plant.refresh_from_db()
    production_arrives(site)
    Plant.objects.filter(pk=site.plant.pk).update(current_configuration=corrected)
    site.plant.refresh_from_db()
    plans_nothing(site)
    production_arrives(site)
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


def test_past_days_are_shown_once_the_months_are_settled_and_the_weather_is_in(
    site: Morning,
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    months = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    *earlier, newest = months.order_by("target_date")
    collected(earlier, site.now)
    weather_arrives(site)
    # Real-time days of the newest month are still the only word on them.
    plans_nothing(site)

    collected([newest], site.now)
    covered = EpiasCollectionJob.objects.filter(source_kind="realtime_generation")
    assert set(covered.values_list("status", flat=True)) == {"pending"}
    days = planned_days(site)
    assert days[:3] == QUALIFYING
    unit = RetrospectiveUnit.objects.get(target_date=QUALIFYING[1])
    deliver_retrospective_unit(unit.pk)
    issue = MethodIssue.objects.get(plant=site.plant, target_date=QUALIFYING[1])
    assert issue.origin == MethodIssueOrigin.RETROSPECTIVE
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


@pytest.mark.parametrize("lost", ["withdrawn", "refused"])
def test_past_days_wait_for_the_real_time_days_of_a_month_the_plant_does_not_hold(
    site: Morning, lost: str
) -> None:
    connect(site.plant, site.system.admin, Meter(settlement=77))
    jobs = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    collected(jobs, site.now)
    weather_arrives(site)
    newest = date(2026, 11, 1)
    if lost == "withdrawn":
        months = MeterPeriod.objects.filter(collection__source_kind="settlement_injection")
        months.filter(period_start=newest).update(coverage_state=Coverage.WITHDRAWN)
    else:
        jobs.filter(target_date=newest).update(
            status="failed", last_error=EpiasJobError.RESPONSE_CHANGED
        )
    plans_nothing(site)


def test_a_market_reading_that_never_comes_stops_holding_the_days_back(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    shorten_meter_history(site.monkeypatch)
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
    shorten_meter_history(site.monkeypatch)
    connect(site.plant, site.system.admin, Meter())
    older_reqs = list(
        MeterRequirement.objects.filter(
            status="pending", period__period_start__lt=LAST - METER_LAG_DAYS * STEP + STEP
        )
    )
    bg_competing, bg_next = background_meter_competing(site.now, after=older_reqs)
    fail_meter_requirements(
        older_reqs,
        now=site.now,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=bg_competing,
        expect_next=bg_next,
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
    replace_rows(settings, region_revision=current + 1)
    plans_nothing(site)
    replace_rows(settings, region_revision=current)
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
        issued_at=day_ahead_slot(QUALIFYING[1]).slot_at,
    )
    assert planned_days(site) == [QUALIFYING[0], QUALIFYING[2]]


def test_another_workspace_gains_nothing_from_this_plants_production(site: Morning) -> None:
    system, plant = neutral_plant(site.monkeypatch, label="other")
    enroll(system, plant, site.monkeypatch, with_feed=False)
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
