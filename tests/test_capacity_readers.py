from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import reverse

from pyracast.accounts.authorization import Member, Platform
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.incidents.detection_state import (
    OutageDetectionScan,
    OutageReferenceSource,
)
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import outage_runtime
from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim
from pyracast.method_forecasts.retrospective import read_selection
from pyracast.method_forecasts.runtime import refusal
from pyracast.method_forecasts.status import retrospective_lines
from pyracast.plants.activation import activate_calibration
from pyracast.plants.availability import reference_intervals
from pyracast.plants.calibration_runs import calibration_capacity
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.forecast_archive import prepare_forecast_issuances
from pyracast.plants.forecasting import forecast_payload, power_intervals
from pyracast.plants.incident_forecasts import MethodDayPower, incident_scenario
from pyracast.plants.models import (
    CalibrationActivation,
    CalibrationRun,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantEvent,
    PlantMethodFacts,
)
from pyracast.plants.numerics import MODEL_VERSION, PowerInterval
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.outage_signals import DetectionHour, ReferencePiece, initial_checkpoint
from pyracast.plants.parameters import declared_parameters
from pyracast.plants.preparation import prepare_calibration
from pyracast.plants.production_changes import PreparedChange, capacity_warnings
from pyracast.plants.training import run_calibration
from pyracast.regions.models import Region
from pyracast.solar import daylight_window
from pyracast.trash import RETENTION, _BudgetSpentError, _delete, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.errors import raises_code
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of, enrol_capacity, neutral_plant, rows_at
from tests.support.outage_scan import (
    HEALTHY,
    J1_STOP_AT_END,
    J1_WEAK_THEN_STOP,
    STOP_AT_END,
    STOP_AT_START,
    STOP_THEN_RECOVERY,
    fresh_scan,
    listed,
    new_scan,
    outcome,
    scan_days,
    scan_through,
)
from tests.support.plant_capacity import (
    EARLIEST,
    FIRST,
    FUTURE,
    MORNING,
    SECOND,
    TODAY,
    CapacitySite,
    make_capacity_site,
    period,
    record_facts,
)
from tests.support.plant_capacity import (
    capacity_site as capacity_site,
)
from tests.support.plant_operations import (
    half_hours,
    ready_run,
    request_run,
    saved_actuals,
    snapshot_for,
)
from tests.support.plant_training import history
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


def incident_values(available_dc_mw: float) -> dict[str, Any]:
    return {
        "kind": "panels",
        "title": "Unavailable panels",
        "notes": "",
        "starts_at": datetime(2026, 3, 1, 10, tzinfo=UTC),
        "ends_at": None,
        "available_dc_mw": available_dc_mw,
        "available_export_mw": None,
        "available_inverter_mw": None,
    }


def test_outages_use_the_panel_capacity_in_force_when_they_start(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scope = (
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
    )
    with raises_code("incident_capacity_exceeded"):
        save_incident(*scope, **incident_values(122))
    incident = save_incident(*scope, **incident_values(60))
    assert incident.declared_dc_mw == 121.08
    result = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert result.status_code == 200, result.content
    incident.refresh_from_db()
    assert incident.declared_dc_mw == 121.08


@pytest.mark.parametrize("change", ["capacity", "inverter", "meter"])
def test_outage_scenarios_scale_panels_and_recognize_technical_changes(
    capacity_site: CapacitySite,
    change: str,
) -> None:
    site = capacity_site
    scope = (
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
    )
    save_incident(*scope, **incident_values(60))
    target = date(2026, 3, 9)
    if change != "capacity":
        parameters = declared_parameters(site.plant)
        assert parameters is not None
        site.plant.current_configuration = revise_plant(
            *scope,
            replace(parameters, inverter_capacity_mw=110)
            if change == "inverter"
            else replace(parameters, measurement_basis="ac_generation"),
        ).current_configuration
    configuration = site.plant.current_configuration
    assert configuration is not None
    snapshot = snapshot_for(site.system, target, power_kw=1, collected_at=MORNING)
    normal = forecast_payload(
        configuration,
        snapshot,
        None,
        target,
        60,
        model_version=MODEL_VERSION,
        rows=rows_at(site.plant.pk, snapshot.collected_at),
    )
    outlook = {
        "plant_id": site.plant.pk,
        "configuration_id": configuration.pk,
        "calibration_id": None,
        "result": normal,
    }
    background = incident_scenario(outlook, target, 60, MORNING).scenario
    assert background is not None
    background_result = cast(dict[str, Any], background["result"])
    changed = change in ("inverter", "meter")
    assert ("outage_configuration_changed" in background_result["quality_flags"]) == changed
    assert ("unknown_outage_impact" in background_result["quality_flags"]) == changed
    if changed:
        assert background["status"] == "unknown_impact"
        assert background_result["energy_mwh"] is None
        return
    expected = 60 * 130.48 / 121.08
    assert background["status"] == "estimated"
    assert background_result["intervals"][12]["mean_power_mw"] == pytest.approx(expected)

    start, end = local_day_bounds(target, configuration.timezone)
    method_day = MethodDayPower(
        tuple(
            PowerInterval(start + index * HOUR, start + (index + 1) * HOUR, 130.48)
            for index in range((end - start) // HOUR)
        ),
        daylight_window(
            target, configuration.timezone, configuration.latitude, configuration.longitude
        ),
        capacity_rows(capacity_of(site.plant))[-1],
    )
    scenario = incident_scenario(outlook, target, 60, MORNING, method_day=method_day).scenario
    assert scenario is not None
    assert scenario["status"] == "estimated"
    assert cast(dict[str, Any], scenario["result"])["intervals"][12][
        "mean_power_mw"
    ] == pytest.approx(expected)


def test_resaving_an_outage_declared_under_another_panel_value_rescales_its_issued_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(0, power_mw=50)
    system = read.system
    start, _ = local_day_bounds(local_day(0), system.region.timezone)
    values = incident_values(40) | {"starts_at": start + 9 * HOUR}
    scope = (Member(system.member), system.tenant.pk, system.region.pk, read.plant.pk)
    incident = save_incident(*scope, **values)
    # As the cutover leaves an outage declared under a configuration of 115 MWp; the list has 92.
    PlantIncident.objects.filter(pk=incident.pk).update(declared_dc_mw=115)
    revision = incident.revisions.get()
    stored_again(revision, snapshot={**revision.snapshot, "declared_dc_mw": 115})

    def outage_hour() -> float:
        scenario = read.forecast(0)["outage_scenario"]
        return cast(float, scenario["result"]["intervals"][10]["mean_power_mw"])

    assert outage_hour() == pytest.approx(50 * 40 / 115)
    save_incident(
        *scope,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        **(values | {"notes": "Panels inspected"}),
    )
    assert PlantIncident.objects.get(pk=incident.pk).declared_dc_mw == 92
    assert outage_hour() == pytest.approx(50 * 40 / 92)


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf"), float("nan")])
def test_declared_panel_capacity_requires_a_positive_finite_value(
    capacity_site: CapacitySite,
    value: float,
) -> None:
    site = capacity_site
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        **incident_values(60),
    )
    with (
        pytest.raises(IntegrityError, match="plantincident_declared_dc_mw_chk"),
        transaction.atomic(),
    ):
        PlantIncident.objects.filter(pk=incident.pk).update(declared_dc_mw=value)
    incident.refresh_from_db()
    assert incident.declared_dc_mw == 121.08


def processed_scan(site: CapacitySite, **changes: Any) -> OutageDetectionScan:
    assert site.plant.current_configuration_id is not None
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=site.plant,
        defaults={
            "configuration_id": site.plant.current_configuration_id,
            "next_scan_at": MORNING,
            "processed_through": TODAY - DAY,
            **changes,
        },
    )
    return scan


def test_a_capacity_recheck_restarts_the_scan_at_the_history_limit_without_its_derating(
    capacity_site: CapacitySite,
) -> None:
    stop = datetime(2026, 3, 6, 9, tzinfo=UTC)
    scan = processed_scan(
        capacity_site,
        checkpoint={
            "meter_identity": None,
            "detector": initial_checkpoint()
            | {"active": {"start": stop.isoformat(), "windows": []}},
        },
    )
    response = capacity_site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.processed_through == TODAY - timedelta(days=401)
    assert scan.checkpoint["detector"] == initial_checkpoint()
    assert "recheck_until" not in scan.checkpoint


@pytest.mark.parametrize(
    ("change", "rechecked"),
    [({"inverter_station_count": 28}, False), ({"dc_capacity_mw": 131}, True)],
    ids=["station-count", "panel-capacity"],
)
def test_only_a_changed_limit_rechecks_scanned_history_while_every_save_supersedes_runs(
    capacity_site: CapacitySite, change: dict[str, Any], rechecked: bool
) -> None:
    site = capacity_site
    scan = processed_scan(site)
    held = (scan.processed_through, scan.checkpoint, scan.next_scan_at)
    run = request_run(site.system, site.plant)
    response = site.save("correct", entry=2, **(SECOND | change))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    if rechecked:
        assert scan.processed_through == TODAY - timedelta(days=401)
    else:
        assert (scan.processed_through, scan.checkpoint, scan.next_scan_at) == held
    run.refresh_from_db()
    assert run.status == "superseded"


def test_capacity_added_before_scan_history_rewinds_to_the_history_limit(
    capacity_site: CapacitySite,
) -> None:
    scan = processed_scan(capacity_site)
    response = capacity_site.save(
        "add",
        first_day="2025-10-30",
        dc_capacity_mw=80,
        export_limit_mw=70,
    )
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.processed_through == TODAY - timedelta(days=401)
    assert "recheck_until" not in scan.checkpoint


def decided_candidates(site: CapacitySite) -> list[dict[str, Any]]:
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        **incident_values(60),
    )
    for index, status in enumerate(("confirmed", "rejected")):
        start = datetime(2026, 3, 7 + index, 9, tzinfo=UTC)
        end = start + 2 * HOUR
        candidate = OutageCandidate.objects.create(
            plant=site.plant,
            kind="short_stop",
            status="stale",
            priority="red",
            starts_at=start,
            observed_through=end,
            actual_mwh=0,
            expected_mwh=100,
            severity=1,
            evidence={"configuration_id": site.plant.current_configuration_id},
            evidence_start=start,
            evidence_end=end,
            evaluated_at=MORNING,
            algorithm_version="recorded",
            tracked_from=start,
            tracked_through=end,
            review_status=status,
            reviewed_at=MORNING,
            reviewed_by=site.system.member,
            incident=incident if status == "confirmed" else None,
        )
        OutageCandidateEvidence.objects.create(candidate=candidate, revision=1, support=[])
    return [
        dict(row)
        for row in OutageCandidate.objects.filter(plant=site.plant).order_by("pk").values()
    ]


def test_scan_uses_each_days_grid_limit_in_its_outage_evidence(
    capacity_site: CapacitySite,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = date(2026, 3, 7)
    scan = processed_scan(capacity_site, processed_through=before - DAY)
    claim = _claim(scan.pk, MORNING)
    assert claim is not None

    def reference_day(
        configuration: object,
        day: date,
        *args: object,
        **kwargs: object,
    ) -> tuple[DetectionHour, ...]:
        start = datetime.combine(day, datetime.min.time(), UTC) + 9 * HOUR
        return tuple(
            DetectionHour(
                start + index * HOUR,
                start + (index + 1) * HOUR,
                (ReferencePiece(1, 150, None),),
                measured,
            )
            for index, measured in enumerate((0, 0, 95))
        )

    monkeypatch.setattr(outage_runtime, "comparable_day", reference_day)
    batch = replace(
        claim,
        start_day=before,
        end_day=before + DAY,
        reference_source=OutageReferenceSource.SOLCAST,
    )
    result = evaluate_claim(batch, MORNING)
    assert result.processed_through == before + DAY
    assert [signal.expected_mwh for signal in result.signals] == pytest.approx([186.02, 200])


def test_capacity_history_corrections_restart_the_scan_and_keep_decided_candidates(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scan = processed_scan(site)
    candidates = decided_candidates(site)
    response = site.save("correct", entry=2, **(SECOND | {"first_day": "2026-03-06"}))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.processed_through == TODAY - timedelta(days=401)
    assert "recheck_until" not in scan.checkpoint
    assert (
        list(OutageCandidate.objects.filter(plant=site.plant).order_by("pk").values()) == candidates
    )
    before = scan.checkpoint
    response = site.save("add", revision=2, **FUTURE)
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.checkpoint == before


@pytest.mark.parametrize(
    ("operation", "values"),
    [("add", FUTURE), ("correct", {"entry": 2, **SECOND, "inverter_station_count": 28})],
    ids=["planned-row", "station-count"],
)
def test_a_scan_claimed_before_a_capacity_save_cannot_publish(
    capacity_site: CapacitySite, operation: str, values: dict[str, Any]
) -> None:
    site = capacity_site
    assert site.plant.current_configuration_id is not None
    scan, _ = OutageDetectionScan.objects.update_or_create(
        plant=site.plant,
        defaults={
            "configuration_id": site.plant.current_configuration_id,
            "next_scan_at": MORNING,
            "processed_through": TODAY - 2 * DAY,
        },
    )
    claim = _claim(scan.pk, MORNING)
    assert claim is not None
    evaluated = evaluate_claim(claim, MORNING)
    response = site.save(operation, **values)
    assert response.status_code == 200, response.content
    _publish(claim, evaluated, MORNING)
    scan.refresh_from_db()
    assert scan.processed_through == TODAY - 2 * DAY
    assert scan.next_scan_at <= MORNING
    assert scan.claimed_until is None


def test_calibration_window_cannot_start_before_the_current_capacity_row(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration_id = site.plant.current_configuration_id
    assert configuration_id is not None
    with pytest.raises(ValidationError, match=r"Choose a period that starts on .+ or later\."):
        request_calibration(
            Platform(site.system.admin),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            configuration_id=configuration_id,
            start_date=date(2026, 3, 1),
            end_date=date(2026, 3, 10),
        )


def test_a_calibration_of_an_older_capacity_list_cannot_be_activated(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    old = ready_run(site.system, site.plant)
    response = site.save("add", **FUTURE)
    assert response.status_code == 200, response.content
    with pytest.raises(ValidationError, match="calculated for earlier technical details"):
        activate_calibration(
            Platform(site.system.admin),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            old.pk,
        )
    run = request_run(site.system, site.plant)
    assert run.capacity is not None
    assert run.capacity.revision == 2


def test_repeating_the_activation_of_a_fit_from_before_the_cutover_keeps_it_active(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scope = (
        Platform(site.system.admin),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
    )
    active_run = ready_run(site.system, site.plant)
    active = activate_calibration(*scope, active_run.pk)
    inactive_run = ready_run(site.system, site.plant)
    CalibrationRun.objects.filter(pk__in=(active_run.pk, inactive_run.pk)).update(capacity_id=None)
    assert activate_calibration(*scope, active_run.pk) == active
    with raises_code("configuration_changed"):
        activate_calibration(*scope, inactive_run.pk)
    assert CalibrationActivation.objects.filter(plant=site.plant).count() == 1


def test_a_run_without_a_capacity_pin_is_superseded_at_claim(capacity_site: CapacitySite) -> None:
    site = capacity_site
    run = request_run(site.system, site.plant)
    type(run).objects.filter(pk=run.pk).update(capacity_id=None)
    run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.status == "superseded"
    completion = PlantEvent.objects.get(plant=site.plant, action="calibration_completed")
    assert completion.details["reason"] == "capacity_changed"


def test_a_run_pinned_to_an_earlier_list_is_superseded_at_claim(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    run = request_run(site.system, site.plant)
    rows = capacity_rows(capacity_of(site.plant))
    enrol_capacity(
        site.plant, site.system.admin, MORNING, (rows[0], replace(rows[1], dc_capacity_mw=131))
    )
    run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.status == "superseded"
    completion = PlantEvent.objects.get(plant=site.plant, action="calibration_completed")
    assert completion.details["reason"] == "capacity_changed"


def test_calibration_normalizes_by_the_current_capacity_row(capacity_site: CapacitySite) -> None:
    site = capacity_site
    history(site.system, site.plant)
    run = request_run(site.system, site.plant)
    assert run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.result["normalization_mw"] == 130.48


def test_production_plausibility_uses_the_ceiling_on_each_observed_day(
    capacity_site: CapacitySite,
) -> None:
    configuration = capacity_site.plant.current_configuration
    assert configuration is not None
    before, after = (datetime(2026, 3, day, 10, tzinfo=UTC) for day in (1, 9))
    rows = [
        PreparedChange(start, start + HOUR, 120, "valid", "operator", False, None)
        for start in (before, after)
    ]
    assert capacity_warnings(configuration, rows) == [
        {"code": "energy_exceeds_capacity", "starts_at": before, "ends_at": before + HOUR}
    ]


def test_background_intervals_scale_by_the_panels_in_force_on_each_day(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    days = [datetime(2026, 3, day, 10, tzinfo=UTC) for day in (7, 8, 9)]
    snapshot = snapshot_for(site.system, days[0].date(), collected_at=MORNING)
    intervals = tuple(
        {"start": start.isoformat(), "end": (start + HOUR).isoformat(), "power_kw": 1}
        for start in days
    )
    power = power_intervals(
        snapshot,
        configuration,
        model_version=MODEL_VERSION,
        rows=rows_at(site.plant.pk, snapshot.collected_at),
        source_intervals=intervals,
    )
    assert [interval.power_mw for interval in power] == [121.08, 130.48, 130.48]


def test_workspace_console_displays_the_current_row_panel_capacity(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    operator, _ = verified_admin()
    url = reverse("admin:workspace_tenant", args=(site.system.tenant.pk,))
    response = operator.get(url)
    assert response.status_code == 200, response.content
    assert b"130.48" in response.content


def test_a_purge_stopped_after_a_trashed_plants_capacity_keeps_the_workspace_console(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(date(2026, 1, 5), 40, 57.25)])
    trashed = sibling_plant(site.system)
    trash_region(Member(site.system.member), site.system.tenant.pk, trashed.region_id)

    def stop_after_capacity(queryset: Any, budget: Any) -> None:
        _delete(queryset, budget)
        if queryset.model is PlantCapacity:
            raise _BudgetSpentError

    monkeypatch.setattr("pyracast.trash._delete", stop_after_capacity)
    assert purge_expired(MORNING + RETENTION) == {"regions": 0, "plants": 0}
    assert Plant.objects.filter(pk=trashed.pk).exists()
    assert not PlantCapacity.objects.filter(plant=trashed).exists()
    operator, _ = verified_admin()
    response = operator.get(reverse("admin:workspace_tenant", args=(site.system.tenant.pk,)))
    assert response.status_code == 200, response.content
    assert b"57.25" in response.content


def test_production_before_the_earliest_row_has_no_reference_or_warning(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    day = EARLIEST - DAY
    saved_actuals(site.system, day)
    assert reference_intervals(configuration, day, MORNING) == ()
    start = datetime.combine(day, datetime.min.time(), UTC) + 10 * HOUR
    change = PreparedChange(start, start + HOUR, 500, "valid", "operator", False, None)
    assert capacity_warnings(configuration, [change]) == []


def test_a_forecast_collected_before_the_capacity_list_has_no_issue_or_scenario(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    day = date(2026, 11, 20)
    before_list = snapshot_for(
        site.system, day, collected_at=datetime(2026, 11, 19, 12, tzinfo=UTC)
    )
    assert prepare_forecast_issuances(before_list) == ()
    earlier_day = EARLIEST - DAY
    before_rows = snapshot_for(site.system, earlier_day, collected_at=MORNING - DAY)
    for target, snapshot in ((day, before_list), (earlier_day, before_rows)):
        start, _ = local_day_bounds(target, configuration.timezone)
        save_incident(
            Member(site.system.member),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            **incident_values(60) | {"starts_at": start + 9 * HOUR, "ends_at": start + 12 * HOUR},
        )
        outlook = {
            "plant_id": site.plant.pk,
            "configuration_id": configuration.pk,
            "calibration_id": None,
            "result": {"provenance": {"snapshot_id": snapshot.pk}},
        }
        assert incident_scenario(outlook, target, 60, MORNING).scenario is None


def test_moments_before_the_capacity_list_select_nothing(capacity_site: CapacitySite) -> None:
    site = capacity_site
    before = MORNING - 5 * DAY
    assert read_selection(site.plant, before) is None
    with pytest.raises(CommandError, match=r"The plant has no capacity list."):
        list(retrospective_lines(site.plant, [], stored=False, now=before))


def test_a_list_starting_after_plant_local_today_offers_no_current_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = make_capacity_site(monkeypatch, [period(TODAY, 100, 130)])
    configuration_id = site.plant.current_configuration_id
    assert configuration_id is not None
    behind = "Pacific/Pago_Pago"
    PlantConfiguration.objects.filter(pk=configuration_id).update(timezone=behind)
    with raises_code("configuration_unavailable"):
        request_calibration(
            Platform(site.system.admin),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            configuration_id=configuration_id,
            start_date=TODAY - 10 * DAY,
            end_date=TODAY - 3 * DAY,
        )
    assert prepare_calibration(site.plant.pk) is None
    Region.objects.filter(pk=site.system.region.pk).update(timezone=behind)
    operator, _ = verified_admin()
    response = operator.get(reverse("admin:workspace_tenant", args=(site.system.tenant.pk,)))
    assert response.status_code == 200, response.content
    assert (
        b'<td data-label="Panel capacity (MWp)"><span class="muted">Not set</span></td>'
        in response.content
    )


def test_the_archive_skips_a_day_before_the_list_and_prepares_the_covered_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    configuration = PlantConfiguration.objects.filter(plant=plant)
    # The only row is entered at 00:00 on its first day in Kiritimati (UTC+14); after a move to
    # Pago Pago (UTC-11) a snapshot collected at 03:00 local on the day before has no capacity.
    configuration.update(timezone="Pacific/Kiritimati", latitude=1.9, longitude=-157.5)
    record_facts(
        system,
        plant,
        [period(TODAY, 100, 130)],
        recorded_at=datetime.combine(TODAY - DAY, time(10), UTC),
    )
    configuration.update(timezone="Pacific/Pago_Pago", latitude=-14.3, longitude=-170.7)
    collected = datetime.combine(TODAY - DAY, time(14), UTC)
    start = datetime.combine(TODAY - DAY, time(11), UTC)
    snapshot = snapshot_for(
        system,
        TODAY,
        collected_at=collected,
        normalized_intervals=half_hours(start, start + 2 * DAY, 0.4),
    )
    prepared = prepare_forecast_issuances(snapshot)
    assert [item.target_date for item in prepared] == [TODAY]


def test_every_outage_recheck_restarts_the_scan_at_the_history_limit(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    scan = processed_scan(site)
    earliest = TODAY - timedelta(days=400)
    response = site.save("correct", entry=2, **(SECOND | {"first_day": "2026-03-06"}))
    assert response.status_code == 200, response.content
    OutageDetectionScan.objects.filter(pk=scan.pk).update(processed_through=date(2026, 1, 10))
    response = site.save("correct", revision=2, entry=1, **(FIRST | {"dc_capacity_mw": 122}))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    assert scan.processed_through == earliest - DAY
    assert "recheck_until" not in scan.checkpoint
    stale = processed_scan(site, processed_through=earliest - 2 * DAY, checkpoint={})
    response = site.save("correct", revision=3, entry=1, **(FIRST | {"dc_capacity_mw": 123}))
    assert response.status_code == 200, response.content
    stale.refresh_from_db()
    assert stale.processed_through == earliest - DAY
    assert stale.checkpoint["detector"] == initial_checkpoint()
    assert "recheck_until" not in stale.checkpoint


def reference_from(*days: date) -> dict[str, Any]:
    windows = [
        {"day": day.isoformat(), "ends": datetime.combine(day, time(15), UTC).isoformat()}
        for day in days
    ]
    return {
        "meter_identity": None,
        "detector": initial_checkpoint() | {"baseline": {"factor": 1.0, "windows": windows}},
    }


def pending_candidate(site: CapacitySite, start: datetime) -> OutageCandidate:
    end = start + 2 * HOUR
    candidate = OutageCandidate.objects.create(
        plant=site.plant,
        kind="short_stop",
        status="recovered",
        priority="red",
        starts_at=start,
        ends_at=end,
        observed_through=end,
        actual_mwh=0,
        expected_mwh=80,
        severity=1,
        evidence={"configuration_id": site.plant.current_configuration_id},
        evidence_start=start,
        evidence_end=end,
        evaluated_at=MORNING,
        algorithm_version="recorded",
        tracked_from=start,
        tracked_through=end,
    )
    OutageCandidateEvidence.objects.create(candidate=candidate, revision=1, support=[])
    return candidate


@pytest.mark.parametrize("processed_through", [TODAY - DAY, date(2025, 11, 28)])
def test_a_later_first_capacity_day_drops_the_scan_reference_and_retires_earlier_candidates(
    capacity_site: CapacitySite, processed_through: date
) -> None:
    site = capacity_site
    moved = date(2025, 12, 1)
    scan = processed_scan(
        site,
        processed_through=processed_through,
        checkpoint=reference_from(date(2025, 11, 20), date(2025, 11, 25)),
    )
    candidate = pending_candidate(site, datetime(2025, 11, 22, 9, tzinfo=UTC))
    response = site.save("correct", entry=1, **(FIRST | {"first_day": moved.isoformat()}))
    assert response.status_code == 200, response.content
    scan.refresh_from_db()
    candidate.refresh_from_db()
    assert scan.processed_through == moved - DAY
    assert scan.checkpoint["detector"]["baseline"] is None
    assert "recheck_until" not in scan.checkpoint
    assert candidate.retired_at == MORNING
    assert (candidate.revision, candidate.status) == (1, "recovered")
    assert "recheck_requested_at" not in candidate.evidence


def published(site: CapacitySite) -> list[tuple[str, datetime, float, float]]:
    return sorted(
        (
            row["kind"],
            datetime.fromisoformat(row["starts_at"]),
            row["expected_mwh"],
            row["actual_mwh"],
        )
        for row in listed(site)
    )


def test_a_later_first_capacity_day_rebuilds_the_seed_like_a_fresh_scan(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    moved = date(2025, 12, 1)
    seeded = {moved - offset * DAY: HEALTHY for offset in range(1, 14)}
    scan_days(monkeypatch, seeded | {moved: HEALTHY, moved + DAY: STOP_THEN_RECOVERY})
    scan = new_scan(site)
    scan_through(scan, moved - DAY)
    assert len(scan.checkpoint["detector"]["seed"]) == 13
    response = site.save("correct", entry=1, **(FIRST | {"first_day": moved.isoformat()}))
    assert response.status_code == 200, response.content
    scan_through(scan, moved + DAY)
    after_change = published(site)
    stop = datetime.combine(moved + DAY, time(9), UTC)
    assert after_change == [("short_stop", stop, 90.0, 0.0)]
    fresh_scan(site, moved + DAY)
    assert after_change == published(site)


def candidates(site: CapacitySite) -> list[tuple[datetime, datetime | None, float]]:
    return sorted(
        (
            datetime.fromisoformat(row["starts_at"]),
            row["ends_at"] and datetime.fromisoformat(row["ends_at"]),
            row["expected_mwh"],
        )
        for row in listed(site)
    )


def test_a_later_first_capacity_day_does_not_continue_a_stop_from_before_it(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    moved = date(2025, 12, 1)
    days = {moved - DAY: STOP_AT_END}
    scan_days(monkeypatch, days)
    scan = new_scan(site)
    scan_through(scan, moved)
    days[moved] = STOP_AT_START
    response = site.save("correct", entry=1, **(FIRST | {"first_day": moved.isoformat()}))
    assert response.status_code == 200, response.content
    scan_through(scan, moved)
    stop = datetime.combine(moved, time(9), UTC)
    assert candidates(site) == [(stop, datetime.combine(moved, time(11), UTC), 90.0)]
    restarted = outcome(site)
    assert restarted == fresh_scan(site, moved)


def test_a_stop_continues_across_two_covered_days_scanned_in_separate_batches(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    day = date(2025, 12, 1)
    scan_days(monkeypatch, {day - DAY: STOP_AT_END, day: STOP_AT_START})
    scan = new_scan(site)
    scan_through(scan, day - DAY)
    scan_through(scan, day)
    continued = published(site)
    start = datetime.combine(day - DAY, time(11), UTC)
    assert continued == [("short_stop", start, 180.0, 0.0)]
    fresh_scan(site, day)
    assert continued == published(site)


def test_a_lower_limit_on_the_second_day_splits_a_joined_stop_like_a_fresh_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2025, 11, 26)
    second = period(day + DAY, 93.01, 121.08)
    site = make_capacity_site(monkeypatch, [FIRST, second, SECOND])
    scan_days(monkeypatch, {day: J1_STOP_AT_END, day + DAY: J1_WEAK_THEN_STOP})
    scan = new_scan(site)
    scan_through(scan, day)
    scan_through(scan, day + DAY)
    first_stop = datetime.combine(day, time(11), UTC)
    recovered = datetime.combine(day + DAY, time(12), UTC)
    assert candidates(site) == [(first_stop, recovered, 225.0)]
    response = site.save("correct", entry=2, **(second | {"export_limit_mw": 35}))
    assert response.status_code == 200, response.content
    scan_through(scan, day)
    scan_through(scan, day + DAY)
    after_change = candidates(site)
    assert after_change == [
        (first_stop, recovered, 90.0),
        (datetime.combine(day + DAY, time(10), UTC), recovered, 70.0),
    ]
    fresh_scan(site, day, day + DAY)
    assert candidates(site) == after_change


def test_stored_outage_evidence_needs_a_positive_declared_panel_capacity(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    incident = save_incident(
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        **incident_values(60),
    )
    revision = incident.revisions.get()
    stored_again(revision, snapshot={**revision.snapshot, "declared_dc_mw": 0})
    start = datetime(2026, 3, 1, tzinfo=UTC)
    with pytest.raises(DamagedStoredDataError) as damage:
        select_incidents(site.plant.pk, start, start + DAY, MORNING)
    assert (damage.value.kind, damage.value.fault) == ("incident_revision", "ValueError")


def test_rules_for_a_missing_capacity_pin() -> None:
    tracking = PlantConfiguration(mounting_type=MountingType.TRACKING, timezone="UTC")
    assert (
        refusal(tracking, None, PlantMethodFacts(), Region()) == MethodIssueStatus.FACTS_INCOMPLETE
    )
    with pytest.raises(ValueError, match="requires a capacity revision"):
        calibration_capacity(CalibrationRun(), tracking)
