"""Past-day estimates follow what a person corrected in the plant's records."""

from datetime import UTC, date, datetime, time

import pytest
from django.conf import LazySettings

from pyracast.accounts.models import Tenant
from pyracast.forecast_method.contract import Site
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import retrospective_freshness
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.retrospective import (
    read_selection,
    retrospective_page,
    selection_preview,
)
from pyracast.method_forecasts.retrospective_runtime import (
    deliver_retrospective_unit,
)
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.issued_forecasts import issue_at_current_basis
from pyracast.plants.models import (
    MethodIssue,
    ProductionObservation,
)
from pyracast.plants.past_start import PRODUCTION_DAYS_NEEDED
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import Source, weathernext_runs
from tests.support.centre_weather import stored_run
from tests.support.concurrency import committed_elsewhere
from tests.support.incidents import incident
from tests.support.meter_periods import Meter
from tests.support.metering import connect
from tests.support.method_issues import (
    count_stations,
    enroll,
    fake_version,
    neutral_plant,
)
from tests.support.morning import DAY as STEP
from tests.support.morning import HOUR, Morning
from tests.support.past_days import (
    LAST,
    PRODUCTION_FROM,
    QUALIFYING,
    confirmed_upload,
    correct,
    correct_meter_point,
    deliver,
    estimated_at_an_older_morning_time,
    estimated_days,
    inverters_at_the_export_limit,
    planned_days,
    plans_nothing,
    production_arrives,
    readings,
    upload_saved,
    weather_arrives,
)
from tests.support.past_days import site as site
from tests.support.provisional_measurements import acquisition
from tests.support.retrospective import NOW, held_issue

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = HOUR / 60


def filled(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    assert {outcome for _, outcome, _ in deliver(site)} == {"computed"}
    site.now += HOUR


def archived_run_arrives(site: Morning, day: date) -> None:
    CentreRun.objects.filter(source=Source.WEATHERNEXT, day=day).delete()
    place = Site(site.plant.region.latitude, site.plant.region.longitude, 0)
    run = stored_run(place, weathernext_runs(day)[0], 0.5)
    run.read_at = site.now
    run.save()


def test_a_run_from_before_the_archive_renews_no_day(
    site: Morning, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    filled(site)
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    monkeypatch.setattr(
        retrospective_freshness, "WEATHERNEXT_LIVE_FROM", datetime.combine(LAST, time(), UTC)
    )
    first = LAST - 10 * STEP
    monkeypatch.setattr(retrospective_freshness, "FIRST_ARCHIVED_DAY", first)
    archived_run_arrives(site, first - STEP)
    plans_nothing(site)
    archived_run_arrives(site, first)
    assert planned_days(site) == QUALIFYING


def test_an_archived_weathernext_run_renews_its_day_once_all_are_in(
    site: Morning, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    filled(site)
    day = LAST - STEP
    runs = CentreRun.objects.filter(source=Source.WEATHERNEXT)
    archived_run_arrives(site, day)
    # A run of the live days changes no estimate, nor does the archive before the switch.
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    plans_nothing(site)
    settings.PYRACAST_WEATHERNEXT_PAST = ""
    monkeypatch.setattr(
        retrospective_freshness, "WEATHERNEXT_LIVE_FROM", datetime.combine(LAST, time(), UTC)
    )
    plans_nothing(site)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    others = list(runs.filter(day=day - 40 * STEP))
    runs.filter(day=day - 40 * STEP).delete()
    plans_nothing(site)
    CentreRun.objects.bulk_create(others)

    # The next day learns from it.
    assert planned_days(site) == [LAST, day]
    assert deliver(site) == [(LAST, "replaced", ""), (day, "replaced", "")]
    site.now += HOUR
    plans_nothing(site)

    # So does every day after a run that comes later, though it reads its own already.
    archived_run_arrives(site, day - 2 * STEP)
    renewed = [LAST, day, day - STEP]
    assert planned_days(site) == renewed
    assert deliver(site) == [(late, "replaced", "") for late in renewed]
    site.now += HOUR
    plans_nothing(site)


def offered(site: Morning) -> int:
    site.plant.refresh_from_db()
    selection = read_selection(site.plant, site.now)
    assert selection is not None
    return selection_preview(selection, QUALIFYING[-1], LAST).to_calculate


def test_corrections_wait_until_the_records_have_rested(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    assert offered(site) == 3
    page = retrospective_page(site.system.region.pk, site.now)
    assert page is not None
    assert page.default_days is not None
    site.now += HOUR - MINUTE
    plans_nothing(site)
    correct(site, PRODUCTION_FROM + STEP, 11)
    site.now += HOUR - MINUTE
    plans_nothing(site)
    site.now += MINUTE
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    assert offered(site) == 0
    plans_nothing(site)


def test_corrected_days_wait_until_a_confirmed_upload_is_saved(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    upload = confirmed_upload(site, "queued")
    site.now += HOUR
    plans_nothing(site)
    upload_saved(site, upload)
    assert planned_days(site) == QUALIFYING


def test_only_estimates_that_learnt_from_the_corrected_day_are_renewed(site: Morning) -> None:
    filled(site)
    # The estimate of a day reads production up to two days before it.
    correct(site, LAST - STEP, 11)
    site.now += HOUR
    plans_nothing(site)
    correct(site, LAST - 2 * STEP, 11)
    site.now += HOUR
    assert planned_days(site) == [LAST]


def withdraw(site: Morning, day: date) -> None:
    for row in readings(site, day):
        ProductionObservation.objects.filter(pk=row.pk).update(is_current=False)
        row.pk, row.supersedes_id, row.is_reverted = None, row.pk, True
        row.save(force_insert=True)


def test_withdrawn_production_renews_the_estimates(site: Morning) -> None:
    production_arrives(site, first=PRODUCTION_FROM - STEP, last=PRODUCTION_FROM)
    filled(site)
    withdraw(site, PRODUCTION_FROM)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING


def test_an_outage_edit_renews_estimates_that_a_correction_left_with_a_short_record(
    site: Morning,
) -> None:
    filled(site)
    for offset in range(20):
        withdraw(site, PRODUCTION_FROM + offset * STEP)
    site.now += HOUR
    plans_nothing(site)
    starts_at = local_day_bounds(PRODUCTION_FROM + 30 * STEP, site.system.region.timezone)[0]
    incident(site.system, site.plant, starts_at, starts_at + HOUR)
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    plans_nothing(site)


def test_a_file_sent_again_and_market_readings_renew_nothing(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 12)
    connection = connect(site.plant, site.system.admin, Meter())
    site.plant.refresh_from_db()
    configuration = site.plant.current_configuration
    assert configuration is not None
    for kind in ("realtime_generation", "settlement_injection"):
        acquisition(
            (configuration, connection),
            kind,
            day=PRODUCTION_FROM,
            collected_at=site.now,
            available_at=site.now,
        )
    site.now += HOUR
    assert offered(site) == 0
    plans_nothing(site)


def test_a_correction_during_the_pass_is_followed_too(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    first = RetrospectiveRequest.objects.latest("pk")

    def edit() -> None:
        site.now += MINUTE
        committed_elsewhere(lambda: correct(site, PRODUCTION_FROM, 10))

    fake_version(site.monkeypatch, before_return=edit)
    running = first.units.get(target_date=LAST)
    deliver_retrospective_unit(running.pk)
    fake_version(site.monkeypatch)
    reconcile(site.now)
    first.refresh_from_db()
    assert first.status == "finished"
    assert set(first.units.values_list("outcome", "reason")) == {
        ("not_computed", "superseded_inputs")
    }
    plans_nothing(site)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    plans_nothing(site)


def test_missing_days_still_waiting_read_the_corrected_production(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    first = RetrospectiveRequest.objects.get()
    deliver_retrospective_unit(first.units.get(target_date=LAST).pk)
    site.now += MINUTE
    correct(site, PRODUCTION_FROM, 11)
    reconcile(site.now)
    first.refresh_from_db()
    assert first.status == "finished"
    site.now += HOUR / 2
    correct(site, PRODUCTION_FROM + STEP, 11)
    site.now += HOUR - MINUTE
    plans_nothing(site)
    site.now += MINUTE
    assert planned_days(site) == QUALIFYING[1:]
    deliver(site)
    assert planned_days(site) == [LAST]
    assert deliver(site) == [(LAST, "replaced", "")]
    plans_nothing(site)


def test_waiting_days_stay_queued_when_a_day_they_do_not_read_is_corrected(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    request = RetrospectiveRequest.objects.get()
    deliver_retrospective_unit(request.units.get(target_date=LAST).pk)
    site.now += MINUTE
    correct(site, LAST - STEP, 11)
    reconcile(site.now)
    assert planned_days(site) == QUALIFYING[1:]
    assert {outcome for _, outcome, _ in deliver(site)} == {"computed"}


def test_an_outage_edit_beside_a_correction_renews_the_estimates_once(site: Morning) -> None:
    filled(site)
    correct(site, PRODUCTION_FROM, 11)
    starts_at = local_day_bounds(PRODUCTION_FROM + STEP, site.system.region.timezone)[0]
    incident(site.system, site.plant, starts_at, starts_at + HOUR)
    site.now += HOUR - MINUTE
    plans_nothing(site)
    site.now += MINUTE
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    site.now += HOUR
    plans_nothing(site)


def test_a_capacity_edit_waits_until_a_confirmed_upload_is_saved(site: Morning) -> None:
    filled(site)
    upload = confirmed_upload(site, "queued")
    count_stations(site.plant, site.system.admin, site.now, 30)
    plans_nothing(site)
    upload_saved(site, upload)
    assert planned_days(site) == QUALIFYING


def test_an_estimate_of_an_older_morning_time_is_renewed_only_when_corrected(
    site: Morning,
) -> None:
    inverters_at_the_export_limit(site)
    weather_arrives(site)
    production_arrives(site)
    older = estimated_at_an_older_morning_time(site, QUALIFYING[1])
    assert planned_days(site) == [QUALIFYING[0], QUALIFYING[2]]
    deliver(site)
    plans_nothing(site)

    def renewed() -> None:
        assert planned_days(site) == QUALIFYING
        assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
        assert estimated_days(site) == QUALIFYING
        assert MethodIssue.objects.get(target_date=QUALIFYING[1]).slot_at == older.slot_at
        plans_nothing(site)

    site.now += HOUR
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    renewed()
    site.now += HOUR
    correct_meter_point(site)
    production_arrives(site)
    site.now += HOUR
    renewed()


def test_estimates_of_an_internal_workspace_follow_corrections(site: Morning) -> None:
    filled(site)
    Tenant.objects.filter(pk=site.system.tenant.pk).update(is_internal=True)
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING


def test_two_plants_share_the_cycle(site: Morning) -> None:
    filled(site)
    system, plant = neutral_plant(site.monkeypatch, label="other")
    facts = enroll(system, plant, site.monkeypatch)
    count_stations(plant, system.admin, NOW)
    plant.refresh_from_db()
    held_issue(facts, day=LAST, slot=MethodIssue.objects.get(target_date=LAST).slot_at)
    site.monkeypatch.setattr("django.utils.timezone.now", lambda: site.now)
    other = Morning(system, plant, facts, site.monkeypatch, now=site.now)
    for offset in range(PRODUCTION_DAYS_NEEDED + 1):
        other.meter_day(PRODUCTION_FROM + offset * STEP)
    correct(site, PRODUCTION_FROM, 11)
    site.now += HOUR
    plants = []
    for count in (1, 2):
        reconcile(site.now)
        assert RetrospectiveRequest.objects.filter(status="open").count() == count
        plants.append(RetrospectiveRequest.objects.latest("pk").plant_id)
    assert set(plants) == {site.plant.pk, plant.pk}


def test_estimates_follow_a_corrected_meter_point_once_its_production_is_in(
    site: Morning,
) -> None:
    inverters_at_the_export_limit(site)
    filled(site)
    visible = MethodIssue.objects.filter(issue_at_current_basis(), origin="retrospective")
    correct_meter_point(site)
    assert not visible.exists()
    site.now += HOUR
    plans_nothing(site)
    production_arrives(site)
    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    assert visible.count() == 3
    assert RetrospectiveUnit.objects.filter(outcome="not_computed").count() == 0
    plans_nothing(site)


def test_edits_beside_a_corrected_meter_point_wait_for_its_production(
    site: Morning,
) -> None:
    inverters_at_the_export_limit(site)
    filled(site)
    correct_meter_point(site)
    count_stations(site.plant, site.system.admin, site.now, 30)
    starts_at = local_day_bounds(PRODUCTION_FROM + STEP, site.system.region.timezone)[0]
    incident(site.system, site.plant, starts_at, starts_at + HOUR)
    plans_nothing(site)
    site.now += HOUR
    plans_nothing(site)
    production_arrives(site, last=PRODUCTION_FROM + 40 * STEP)
    site.now += HOUR
    plans_nothing(site)
    production_arrives(site, first=PRODUCTION_FROM + 40 * STEP)
    site.now += HOUR - MINUTE
    plans_nothing(site)
    site.now += MINUTE
    assert planned_days(site) == QUALIFYING
    assert {outcome for _, outcome, _ in deliver(site)} == {"replaced"}
    plans_nothing(site)
