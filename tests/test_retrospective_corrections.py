"""Past-day estimates follow what a person corrected in the plant's records."""

from datetime import UTC, date, datetime, time
from unittest.mock import Mock

import pytest
from django.conf import LazySettings

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Tenant
from pyracast.forecast_method.contract import Member
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import archived_weather, intraday, issue, retrospective_runtime
from pyracast.method_forecasts.models import RetrospectiveRequest, RetrospectiveUnit
from pyracast.method_forecasts.past_days_pass import deliver_past_days
from pyracast.method_forecasts.retrospective import (
    read_selection,
    retrospective_page,
    selection_preview,
    start_withdrawal_replacement,
)
from pyracast.method_forecasts.retrospective_runtime import deliver_retrospective_unit
from pyracast.orchestration.reconcile import reconcile
from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal, withdraw_hosted_run
from pyracast.plants.issued_forecasts import comparison_issues_by_id, issue_at_current_basis
from pyracast.plants.models import LicenceKind, MethodIssue, ProductionObservation
from pyracast.plants.past_start import PRODUCTION_DAYS_NEEDED
from pyracast.plants.performance import production_comparison
from pyracast.weather_centres import point_history
from pyracast.weather_centres.country_runs import COUNTS_AS_MISSING_AFTER
from pyracast.weather_centres.models import CountryRun
from pyracast.weather_centres.point_history import WeatherPoint
from pyracast.weather_centres.runs import Run, Source
from tests.support.concurrency import committed_elsewhere
from tests.support.incidents import incident
from tests.support.kept_archive import boxes_arrive, cut_for, five_days_kept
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
from tests.support.offers import record_licence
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
from tests.support.retrospective import NOW, held_issue, held_run

pytestmark = pytest.mark.django_db(transaction=True)
MINUTE = HOUR / 60


def filled(site: Morning) -> None:
    weather_arrives(site)
    production_arrives(site)
    planned_days(site)
    assert {outcome for _, outcome, _ in deliver(site)} == {"computed"}
    site.now += HOUR


@pytest.fixture
def archive(site: Morning, monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> list[Run]:
    return five_days_kept(monkeypatch, settings, LAST, site.now)


def closings(site: Morning) -> dict[date, str | None]:
    """The market closing that each past day was calculated for."""
    rows = MethodIssue.objects.filter(plant=site.plant, origin="retrospective")
    return {row.target_date: row.inputs.get("weather_until") for row in rows}


def test_past_days_are_renewed_for_the_closing_once_the_whole_archive_is_cut(
    site: Morning, settings: LazySettings, archive: list[Run]
) -> None:
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    filled(site)
    last, *others = archive
    boxes_arrive(site.now, *others)
    cut_for(site.plant, site.now, *others)
    plans_nothing(site)
    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    plans_nothing(site)
    boxes_arrive(site.now, last)
    plans_nothing(site)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    cut_for(site.plant, site.now, last)
    plans_nothing(site)
    assert set(closings(site).values()) == {None}

    settings.PYRACAST_WEATHERNEXT_PAST = "all"
    assert planned_days(site) == QUALIFYING
    assert deliver(site) == [(day, "replaced", "") for day in QUALIFYING]
    # Half past twelve in Istanbul, when the sale closes.
    until = {day: f"{day - STEP}T09:30:00+00:00" for day in QUALIFYING}
    assert closings(site) == until

    site.now += HOUR
    plans_nothing(site)
    settings.PYRACAST_WEATHERNEXT_PAST = "read"
    plans_nothing(site)
    assert closings(site) == until


def test_one_job_asks_for_the_archive_once_however_many_days_it_renews(
    site: Morning, monkeypatch: pytest.MonkeyPatch, archive: list[Run]
) -> None:
    filled(site)
    boxes_arrive(site.now, *archive)
    cut_for(site.plant, site.now, *archive)
    assert planned_days(site) == QUALIFYING
    asked: list[datetime] = []
    answer = point_history.points_with_the_archive

    def counted(as_of: datetime, points: set[WeatherPoint]) -> set[WeatherPoint]:
        asked.append(as_of)
        return answer(as_of, points)

    monkeypatch.setattr(archived_weather, "points_with_the_archive", counted)
    request = RetrospectiveRequest.objects.get(plant=site.plant, status="open")
    deliver_past_days(request.units.latest("target_date").pk)
    assert None not in closings(site).values()
    # For the records of now, and for the weather of the request.
    assert len(asked) == 2


def test_a_day_calculated_while_the_archive_is_cut_keeps_the_morning_and_is_renewed_after_it(
    site: Morning, archive: list[Run]
) -> None:
    weather_arrives(site)
    production_arrives(site)
    assert planned_days(site) == QUALIFYING
    site.now += MINUTE
    boxes_arrive(site.now, *archive)
    cut_for(site.plant, site.now, *archive)
    # Its weather is that of the request, which the archive came after.
    assert {outcome for _, outcome, _ in deliver(site)} == {"computed"}
    assert set(closings(site).values()) == {None}

    site.now += HOUR
    assert planned_days(site) == QUALIFYING
    deliver(site)
    assert None not in closings(site).values()


def test_a_failed_renewal_for_the_closing_is_not_tried_again_at_once(
    site: Morning, archive: list[Run], monkeypatch: pytest.MonkeyPatch
) -> None:
    filled(site)
    boxes_arrive(site.now, *archive)
    cut_for(site.plant, site.now, *archive)
    planned_days(site)

    def refused(*_args: object, **_options: object) -> None:
        raise ValueError

    with monkeypatch.context() as broken:
        broken.setattr(retrospective_runtime, "prepare", refused)
        assert {outcome for _, outcome, _ in deliver(site)} == {"not_computed"}
    assert estimated_days(site) == QUALIFYING
    site.now += HOUR
    plans_nothing(site)
    site.now += 2 * STEP
    assert set(QUALIFYING) <= set(planned_days(site))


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


def _withdraw_run(site: Morning, run: int) -> None:
    access = Platform(site.system.admin)
    preview = preview_run_withdrawal(access, run, now=site.now)
    withdraw_hosted_run(access, run, reason="Bad sensor", preview_token=preview.token, now=site.now)


def _missing_near(site: Morning, day: date) -> None:
    CountryRun.objects.create(
        source=Source.WEATHERNEXT,
        starts_at=datetime.combine(day - STEP, time(18), UTC),
        failures=COUNTS_AS_MISSING_AFTER,
        next_ask_at=site.now + STEP,
        read_at=site.now,
    )


@pytest.fixture
def closing(site: Morning, archive: list[Run]) -> MethodIssue:
    boxes_arrive(site.now, *archive)
    cut_for(site.plant, site.now, *archive)
    filled(site)
    held_run(
        datetime.combine(LAST - STEP, time(18), UTC), fetched_at=site.now, member=Member.IFS025
    )
    _missing_near(site, LAST)
    plans_nothing(site)
    record_licence(site.plant, LicenceKind.LICENSED, site.system.member)
    return MethodIssue.objects.get(plant=site.plant, target_date=LAST)


def test_only_ready_closings_gain_an_intraday_forecast(
    site: Morning, closing: MethodIssue, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = MethodIssue.objects.filter(plant=site.plant, origin="retrospective")
    before = {r.pk: (r.inputs, r.payloads, r.issued_at) for r in rows}
    latest, empty, waiting = QUALIFYING
    evening = datetime.combine(latest - STEP, time(18), UTC)
    _missing_near(site, empty)
    assert planned_days(site) == [latest, empty]
    calculations = fake_version(monkeypatch)
    assert deliver(site) == [(day, "replaced", "") for day in (latest, empty)]
    assert {r.pk: (r.inputs, r.payloads, r.issued_at) for r in rows.all()} == before
    look = rows.get(target_date=latest).diagnostics["intraday"]
    assert look["inputs"]["target_runs"][Member.IFS025]["initialised_at"] == evening.isoformat()
    assert look["inputs"]["weather_until"] == f"{latest}T03:35:00+00:00"
    assert rows.get(target_date=empty).diagnostics["intraday"] == {}
    assert "intraday" not in rows.get(target_date=waiting).diagnostics
    assert all(c.target_days != (waiting,) for c in calculations)
    plans_nothing(site)

    _missing_near(site, waiting)
    assert planned_days(site) == [waiting]
    scope = retrospective_runtime.unit_scope(RetrospectiveUnit.objects.get(status="pending").pk)
    assert scope
    lease = retrospective_runtime.claim_unit(scope)
    assert lease
    committed_elsewhere(lambda: rows.filter(target_date=waiting).delete())
    result = retrospective_runtime.compute_unit(lease, lambda: 0)
    retrospective_runtime.finish_unit(scope, lease, result, deadline=60)
    assert not rows.filter(target_date=waiting).exists()


def test_comparison_follows_a_calculated_look_until_withdrawal(
    site: Morning, closing: MethodIssue
) -> None:
    assert planned_days(site) == [LAST]
    assert deliver(site) == [(LAST, "replaced", "")]
    site.meter_day(LAST)
    site.plant.refresh_from_db()
    shown = production_comparison(site.plant, start_date=LAST, end_date=LAST, gate="intraday")
    (day,) = shown.days
    assert day.forecast_calculated_afterwards
    assert day.forecast_name == "intraday"
    closing.refresh_from_db()
    look = closing.diagnostics["intraday"]
    eight = next(hour for hour in day.hours if hour.start == datetime.combine(LAST, time(5), UTC))
    assert eight.forecast_slot_at == datetime.fromisoformat(look["at"])
    assert eight.forecast_energy_mwh is not None
    plan = comparison_issues_by_id(site.plant.pk, [closing.pk])[closing.pk]
    assert "intraday" not in plan.diagnostics
    _withdraw_run(site, look["inputs"]["target_runs"][Member.IFS025]["id"])
    closing.refresh_from_db()
    assert "intraday" not in closing.diagnostics
    assert "intraday" not in production_comparison(site.plant, start_date=LAST, end_date=LAST).gates


@pytest.mark.parametrize("manual", [False, True])
def test_withdrawal_before_the_look(site: Morning, closing: MethodIssue, manual: bool) -> None:
    run = closing.inputs["target_runs"][Member.ICON_GLOBAL]["id"]
    _withdraw_run(site, run)
    if manual:
        start_withdrawal_replacement(
            site.system.admin,
            run,
            site.plant.region_id,
            expected_facts=closing.facts_id,
            expected_capacity=closing.capacity_id,
            now=site.now,
        )
    else:
        assert planned_days(site) == [LAST]
    assert deliver(site) == [(LAST, "replaced", "")]
    row = MethodIssue.objects.get(plant=site.plant, target_date=LAST)
    if manual:
        assert row.pk != closing.pk
        assert run not in row.inputs["weather_ids"]
    else:
        assert row.pk == closing.pk
        assert row.diagnostics["intraday"]
        plans_nothing(site)


def test_a_look_retries_a_passing_fault(site: Morning, closing: MethodIssue) -> None:
    assert planned_days(site) == [LAST]
    unit = RetrospectiveUnit.objects.get(status="pending")
    with site.monkeypatch.context() as patch:
        failure = Mock(return_value=[MethodIssue(status="method_error")])
        patch.setattr(issue, "compute_rows", failure)
        deliver_retrospective_unit(unit.pk)
    unit.refresh_from_db()
    assert unit.status == "retry"
    site.now = unit.available_at
    deliver_retrospective_unit(unit.pk)
    closing.refresh_from_db()
    assert closing.diagnostics["intraday"]


def test_unreadable_inputs_refuse_only_the_look(site: Morning, closing: MethodIssue) -> None:
    assert planned_days(site) == [LAST]
    site.monkeypatch.setattr(intraday, "prepare", Mock(side_effect=ValueError))
    assert deliver(site) == [(LAST, "not_computed", "method_error")]
    closing.refresh_from_db()
    assert "intraday" not in closing.diagnostics
