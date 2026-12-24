from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.urls import reverse

from pyracast.accounts.authorization import Member, Platform
from pyracast.forecast_method.contract import DatedFacts
from pyracast.forecasts.faults import DamagedStoredDataError
from pyracast.incidents.capacity_in_service import dated_facts_in_service
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import live_partial_outages, save_incident
from pyracast.irradiance import local_day_bounds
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
    MeasurementBasis,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantEvent,
    PlantMethodFacts,
)
from pyracast.plants.numerics import MODEL_VERSION, PowerInterval
from pyracast.plants.operations import request_calibration, revise_plant
from pyracast.plants.parameters import declared_parameters
from pyracast.plants.preparation import prepare_calibration
from pyracast.plants.production_changes import PreparedChange, capacity_warnings
from pyracast.plants.training import run_calibration
from pyracast.regions.models import Region
from pyracast.solar import daylight_window
from pyracast.trash import RETENTION, _BudgetSpentError, _delete, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.domain import with_provider_site
from tests.support.errors import raises_code
from tests.support.invariants import stored_again
from tests.support.method_issues import capacity_of, enrol_capacity, neutral_plant, rows_at
from tests.support.plant_capacity import (
    EARLIEST,
    FUTURE,
    MORNING,
    SECOND,
    STEP,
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
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


FIRST_OUT = datetime(2026, 2, 28, 21, tzinfo=UTC)


@pytest.fixture
def provider_capacity_site(capacity_site: CapacitySite) -> CapacitySite:
    system = with_provider_site(capacity_site.system)
    capacity_site.plant.refresh_from_db()
    return replace(capacity_site, system=system)


def incident_values(available_dc_mw: float) -> dict[str, Any]:
    """Panels out from the local midnight of 1 March 2026, under the first row of 121.08 MWp."""
    return {
        "kind": "panels",
        "title": "Unavailable panels",
        "notes": "",
        "starts_at": FIRST_OUT,
        "ends_at": None,
        "effect": "reduced_capacity",
        "stations_out": [],
        "available_dc_mw": available_dc_mw,
    }


def test_a_panel_figure_is_below_the_first_days_panels_and_stays_absolute(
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
        save_incident(*scope, **incident_values(121.08))
    incident = save_incident(*scope, **incident_values(60))
    result = site.save("correct", entry=2, **(SECOND | {"dc_capacity_mw": 131}))
    assert result.status_code == 200, result.content
    incident.refresh_from_db()
    assert incident.available_dc_mw == 60
    rows = capacity_rows(capacity_of(site.plant))
    assert dated_facts_in_service(
        rows, live_partial_outages(site.plant.pk), "Europe/Istanbul", MeasurementBasis.NET_EXPORT
    ) == (
        DatedFacts(EARLIEST, 121.08, 93.01),
        DatedFacts(date(2026, 3, 1), 60, 93.01),
        DatedFacts(STEP, 60, 100),
    )


@pytest.mark.parametrize("change", ["capacity", "inverter", "meter"])
def test_a_panel_record_gives_no_outage_scenario_on_either_path(
    provider_capacity_site: CapacitySite,
    change: str,
) -> None:
    site = provider_capacity_site
    scope = (
        Member(site.system.member),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
    )
    save_incident(*scope, **incident_values(60))
    target = date(2026, 3, 9)
    if change != "capacity":
        from pyracast.method_forecasts.capacity_save import revise_plant_declaration

        parameters = declared_parameters(site.plant)
        assert parameters is not None
        if change == "inverter":
            site.plant.current_configuration = revise_plant_declaration(
                *scope, parameters, inverter_capacity_mw=110
            ).plant.current_configuration
        else:
            site.plant.current_configuration = revise_plant(
                *scope,
                replace(parameters, measurement_basis="ac_generation"),
            ).current_configuration
    configuration = site.plant.current_configuration
    assert configuration is not None
    snapshot = snapshot_for(
        with_provider_site(site.system), target, power_kw=1, collected_at=MORNING
    )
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
    assert incident_scenario(outlook, target, 60, MORNING).scenario is None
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
    assert incident_scenario(outlook, target, 60, MORNING, method_day=method_day).scenario is None


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf"), float("nan")])
def test_a_panel_record_requires_a_positive_finite_value(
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
        pytest.raises(IntegrityError, match="plantincident_effect_shape_chk"),
        transaction.atomic(),
    ):
        PlantIncident.objects.filter(pk=incident.pk).update(available_dc_mw=value)
    incident.refresh_from_db()
    assert incident.available_dc_mw == 60


def test_calibration_window_cannot_start_before_the_current_capacity_row(
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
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
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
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
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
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


@pytest.mark.parametrize("change", [{"inverter_station_count": 28}, {"dc_capacity_mw": 131}])
def test_every_corrected_capacity_supersedes_the_open_run(
    provider_capacity_site: CapacitySite, change: dict[str, Any]
) -> None:
    site = provider_capacity_site
    run = request_run(site.system, site.plant)
    response = site.save("correct", entry=2, **(SECOND | change))
    assert response.status_code == 200, response.content
    run.refresh_from_db()
    assert run.status == "superseded"


def test_a_run_without_a_capacity_pin_is_superseded_at_claim(
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
    run = request_run(site.system, site.plant)
    type(run).objects.filter(pk=run.pk).update(capacity_id=None)
    run_calibration(run.pk, MORNING)
    run.refresh_from_db()
    assert run.status == "superseded"
    completion = PlantEvent.objects.get(plant=site.plant, action="calibration_completed")
    assert completion.details["reason"] == "capacity_changed"


def test_a_run_pinned_to_an_earlier_list_is_superseded_at_claim(
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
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
    system = with_provider_site(site.system)
    history(system, site.plant)
    run = request_run(system, site.plant)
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
        PreparedChange(start, start + HOUR, Decimal(120), "valid", "operator", False, None)
        for start in (before, after)
    ]
    assert capacity_warnings(configuration, rows) == [
        {"code": "energy_exceeds_capacity", "starts_at": before, "ends_at": before + HOUR}
    ]


def test_background_intervals_scale_by_the_panels_in_force_on_each_day(
    provider_capacity_site: CapacitySite,
) -> None:
    site = provider_capacity_site
    configuration = site.plant.current_configuration
    assert configuration is not None
    days = [datetime(2026, 3, day, 10, tzinfo=UTC) for day in (7, 8, 9)]
    snapshot = snapshot_for(with_provider_site(site.system), days[0].date(), collected_at=MORNING)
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
    saved_actuals(with_provider_site(site.system), day)
    assert reference_intervals(configuration, day, MORNING) == ()
    start = datetime.combine(day, datetime.min.time(), UTC) + 10 * HOUR
    change = PreparedChange(start, start + HOUR, Decimal(500), "valid", "operator", False, None)
    assert capacity_warnings(configuration, [change]) == []


def test_a_forecast_collected_before_the_capacity_list_has_no_issue_or_scenario(
    capacity_site: CapacitySite,
) -> None:
    site = capacity_site
    system = with_provider_site(site.system)
    configuration = site.plant.current_configuration
    assert configuration is not None
    day = date(2026, 11, 20)
    before_list = snapshot_for(system, day, collected_at=datetime(2026, 11, 19, 12, tzinfo=UTC))
    assert prepare_forecast_issuances(before_list) == ()
    earlier_day = EARLIEST - DAY
    PlantConfiguration.objects.filter(pk=configuration.pk).update(production_start=earlier_day)
    before_rows = snapshot_for(system, earlier_day, collected_at=MORNING - DAY)
    for target, snapshot in ((day, before_list), (earlier_day, before_rows)):
        start, _ = local_day_bounds(target, configuration.timezone)
        save_incident(
            Member(site.system.member),
            site.system.tenant.pk,
            site.system.region.pk,
            site.plant.pk,
            **incident_values(60)
            | {
                "starts_at": start + 9 * HOUR,
                "ends_at": start + 12 * HOUR,
                "effect": "plant_stopped",
                "available_dc_mw": None,
            },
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
    with_provider_site(site.system)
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
    system = with_provider_site(system)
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


def test_stored_outage_evidence_needs_a_positive_panel_figure(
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
    stored_again(revision, snapshot={**revision.snapshot, "available_dc_mw": 0})
    start = datetime(2026, 3, 1, tzinfo=UTC)
    with pytest.raises(DamagedStoredDataError) as damage:
        select_incidents(site.plant.pk, start, start + DAY, MORNING)
    assert (damage.value.kind, damage.value.fault) == ("incident_revision", "ValueError")


def test_rules_for_a_missing_capacity_pin() -> None:
    tracking = PlantConfiguration(timezone="UTC")
    assert (
        refusal(tracking, None, PlantMethodFacts(), Region(), MORNING.date())
        == MethodIssueStatus.FACTS_INCOMPLETE
    )
    with pytest.raises(ValueError, match="requires a capacity revision"):
        calibration_capacity(CalibrationRun(), tracking)
