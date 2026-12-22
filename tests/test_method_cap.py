from dataclasses import fields
from datetime import date
from typing import Any, cast

import pytest

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.forecast_method.contract import (
    DatedFacts,
    DayDiagnostics,
    DayForecast,
    DayStatus,
    HourForecast,
    Member,
)
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import OutageReferenceDecision, OutageReferenceSource
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.inputs import prepare_recorded_issue
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.report_data import report_context
from pyracast.plants.capacity import Row, record_capacity
from pyracast.plants.issued_forecasts import issued_days
from pyracast.plants.method_outlook import method_outlook
from pyracast.plants.models import (
    CapacityOrigin,
    MeasurementBasis,
    PlantConfiguration,
)
from pyracast.plants.outage_signals import OutageSignal
from tests.support.method_issues import (
    HISTORY_FROM,
    TRACKING_ARRAYS,
    capacity_of,
    fake_version,
    sample_stages,
)
from tests.support.morning import (
    DAY,
    HOUR,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    Morning,
)
from tests.support.morning import morning as morning
from tests.support.outage_scan import decision_evidence

pytestmark = pytest.mark.django_db(transaction=True)


def _over_cap_day(
    day: date,
    status: DayStatus,
    members: tuple[Member, ...],
    hours: tuple[HourForecast, ...],
    diagnostics: DayDiagnostics,
) -> DayForecast:
    boosted = tuple(
        HourForecast(hour.start, 120.0 if (hour.power_mw or 0.0) > 0 else 0.0, hour.source)
        for hour in hours
    )
    return DayForecast(day, status, members, boosted, diagnostics, stages=sample_stages(len(hours)))


@pytest.mark.parametrize(
    ("case_id", "basis", "rows_spec", "expected_caps", "active_cap"),
    [
        (
            "net_export_dated_ac_transition",
            MeasurementBasis.NET_EXPORT,
            (
                (HISTORY_FROM, 100.0, 110.0, 80.0),
                (date(2026, 11, 30), 100.0, 110.0, 90.0),
            ),
            (80.0, 90.0),
            90.0,
        ),
        (
            "net_export_below_ac",
            MeasurementBasis.NET_EXPORT,
            ((HISTORY_FROM, 70.0, 110.0, 90.0),),
            (70.0,),
            70.0,
        ),
        (
            "net_export_unknown_ac",
            MeasurementBasis.NET_EXPORT,
            ((HISTORY_FROM, 70.0, 110.0, None),),
            (70.0,),
            70.0,
        ),
        (
            "ac_generation_with_higher_export",
            MeasurementBasis.AC_GENERATION,
            ((HISTORY_FROM, 100.0, 110.0, 80.0),),
            (80.0,),
            80.0,
        ),
        (
            "ac_generation_without_export",
            MeasurementBasis.AC_GENERATION,
            ((HISTORY_FROM, None, 110.0, 80.0),),
            (80.0,),
            80.0,
        ),
    ],
    ids=lambda val: val if isinstance(val, str) else None,
)
def test_one_cap_function_serves_net_export_and_inverter_output_across_all_paths(
    morning: Morning,
    case_id: str,
    basis: str,
    rows_spec: tuple[tuple[date, float | None, float, float | None], ...],
    expected_caps: tuple[float, ...],
    active_cap: float,
) -> None:
    from pyracast.plants.layout import method_cap_mw

    assert tuple(f.name for f in fields(DatedFacts)) == ("first_day", "dc_mw", "export_limit_mw")

    assert morning.plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=morning.plant.current_configuration_id).update(
        measurement_basis=basis
    )
    morning.plant.refresh_from_db()
    configuration = morning.plant.current_configuration
    assert configuration is not None

    capacity_rows_in = tuple(
        Row(
            entry=index,
            first_day=first_day,
            export_limit_mw=export_mw,
            dc_capacity_mw=dc_mw,
            inverter_capacity_mw=ac_mw,
            arrays=TRACKING_ARRAYS,
        )
        for index, (first_day, export_mw, dc_mw, ac_mw) in enumerate(rows_spec, 1)
    )
    assert tuple(method_cap_mw(row, basis) for row in capacity_rows_in) == expected_caps

    record_capacity(
        morning.plant,
        capacity_rows_in,
        actor=morning.system.admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=REFERENCE - 3 * DAY,
        revision=capacity_of(morning.plant).revision + 1,
    )

    morning.now = REFERENCE - HOUR
    morning.meter_day(TODAY - 2 * DAY, 15.0)
    morning.meter_day(TODAY - DAY, 18.0)
    # Ongoing stop activates outage_scenarios at issue time; finishing it after hour 9 of TOMORROW
    # leaves 5 unstopped daylight hours whose cap exercises _limited_forecast(..., method=True).
    incident = save_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        kind="grid",
        title="Substation stop",
        notes="",
        starts_at=REFERENCE - HOUR,
        ends_at=None,
        effect="plant_stopped",
        stations_out=[],
        available_dc_mw=None,
    )

    morning.hold_previous()
    fake_version(morning.monkeypatch, make_day=_over_cap_day)
    morning.cycle(REFERENCE + TICK, deliver=False)
    deliver_method_issue(morning.job().pk)

    tomorrow_row = morning.rows().get(target_date=TOMORROW)
    assert tomorrow_row.status == "issued"

    # Path 1: DatedFacts.export_limit_mw (preserving dated AC transitions without collapsing).
    prepared = prepare_recorded_issue(tomorrow_row)
    assert tuple(fact.export_limit_mw for fact in prepared.inputs.plant.facts_by_date) == (
        expected_caps
    )
    assert tuple(fact.first_day for fact in prepared.inputs.plant.facts_by_date) == tuple(
        first_day for first_day, _, _, _ in rows_spec
    )

    # Path 2: MethodIssue payloads["60"]["limit_mw"] and clipped energy.
    assert tomorrow_row.payloads is not None
    payload_60 = tomorrow_row.payloads["60"]
    assert payload_60["limit_mw"] == active_cap
    assert payload_60["energy_mwh"] == pytest.approx(6.0 * active_cap)

    # Path 3a: Frozen outage_scenarios["60"]["result"]["limit_mw"].
    assert tomorrow_row.outage_scenarios is not None
    frozen_scenario = tomorrow_row.outage_scenarios["60"]
    assert frozen_scenario is not None
    assert frozen_scenario["status"] == "estimated"
    assert frozen_scenario["result"]["limit_mw"] == active_cap
    assert frozen_scenario["result"]["energy_mwh"] == 0.0

    # Schedule reminder delivery before advancing past TOMORROW.
    email_at = REFERENCE + 20 * MINUTE
    morning.cycle(email_at)
    delivery = NotificationDelivery.objects.get(
        schedule__region_id=morning.system.region.pk, scheduled_for=email_at
    )

    # Finish the stop after hour 9 of TOMORROW so hours 10..14 (5 hours) clip to active_cap.
    tomorrow_start, tomorrow_end = local_day_bounds(TOMORROW, configuration.timezone)
    morning.now = tomorrow_end
    finish_incident(
        WorkspaceMember(morning.system.member),
        morning.system.tenant.pk,
        morning.system.region.pk,
        morning.plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        ends_at=tomorrow_start + 10 * HOUR,
    )

    # Path 3b: Live method_outlook incident_scenario clips unstopped hours to active_cap.
    live_outlook = method_outlook(
        morning.plant,
        tomorrow_row,
        TOMORROW,
        tomorrow_end,
        resolution_minutes=60,
        past=False,
        selection=None,
    )
    assert live_outlook["outage_scenario"] is not None
    assert live_outlook["outage_scenario"]["result"]["limit_mw"] == active_cap
    assert live_outlook["outage_scenario"]["result"]["energy_mwh"] == pytest.approx(
        5.0 * active_cap
    )

    # Path 3c: Forecast email report_context incident_scenario clips unstopped hours to active_cap.
    issued = issued_days(morning.plant.pk, TODAY, TOMORROW, known_by=tomorrow_end)
    context = report_context(delivery, issued, plant=morning.plant, known_at=tomorrow_end)
    report_days = cast(list[dict[str, Any]], context["days"])
    tomorrow_report = next(item for item in report_days if item["date"] == TOMORROW.isoformat())
    assert tomorrow_report["outage"] is not None
    outage_dict = cast(dict[str, Any], tomorrow_report["outage"])
    assert outage_dict["limit_mw"] == active_cap
    assert outage_dict["energy_mwh"] == pytest.approx(5.0 * active_cap)

    # Path 4: outage_shadow replay matches archived MethodIssue under the same cap.
    morning.now = REFERENCE - HOUR
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    signal_day_start, _ = local_day_bounds(TODAY - 2 * DAY, configuration.timezone)
    starts = (signal_day_start + 9 * HOUR, signal_day_start + 10 * HOUR)
    signal = OutageSignal(
        kind="persistent_derating",
        starts_at=starts[0],
        ends_at=None,
        observed_through=starts[-1] + HOUR,
        severity=0.6,
        actual_mwh=4.0,
        expected_mwh=10.0,
        status="ongoing",
        evidence={
            "configuration_id": configuration.pk,
            "measurement_basis": configuration.measurement_basis,
            "meter_identity_revision_id": None,
            "reference_source": OutageReferenceSource.SOLCAST,
            "meter_sources": [],
            "comparison_intervals": [
                [begin.isoformat(), (begin + HOUR).isoformat()] for begin in starts
            ],
        },
        algorithm_version="trial-detector",
    )
    sync_signals(
        morning.plant.pk,
        signals=(signal,),
        evaluated_at=REFERENCE - HOUR,
        evidence_start=starts[0],
        evidence_end=REFERENCE - HOUR,
    )
    shadow_at = REFERENCE + 4 * DAY
    morning.now = shadow_at
    morning.meter_day(TOMORROW, 20.0)
    shadow = evaluate_outage_shadow(morning.plant, TOMORROW, TOMORROW, shadow_at)
    summary = cast(dict[str, Any], shadow["summary"])
    assert summary["status"] == "paired"
    days = cast(list[dict[str, Any]], shadow["days"])
    assert days[0]["status"] == "paired"


def test_method_cap_and_dated_facts_reject_invalid_capacities() -> None:
    from pyracast.incidents.capacity_in_service import dated_facts_in_service
    from pyracast.incidents.capacity_timeline import CapacityInServiceError, PartialOutage
    from pyracast.plants.layout import method_cap_mw

    bad_net_inv = Row(1, HISTORY_FROM, 50.0, 60.0, inverter_capacity_mw=0.0, arrays=TRACKING_ARRAYS)
    with pytest.raises(ValueError, match="positive inverter capacity"):
        method_cap_mw(bad_net_inv, MeasurementBasis.NET_EXPORT)

    missing_ac_inv = Row(
        1, HISTORY_FROM, 50.0, 60.0, inverter_capacity_mw=None, arrays=TRACKING_ARRAYS
    )
    with pytest.raises(ValueError, match="positive inverter capacity"):
        method_cap_mw(missing_ac_inv, MeasurementBasis.AC_GENERATION)

    export_below_inv = Row(
        1, HISTORY_FROM, 40.0, 60.0, inverter_capacity_mw=50.0, arrays=TRACKING_ARRAYS
    )
    with pytest.raises(ValueError, match="below inverter capacity"):
        method_cap_mw(export_below_inv, MeasurementBasis.AC_GENERATION)

    row_with_stations = Row(
        1,
        HISTORY_FROM,
        50.0,
        60.0,
        inverter_station_count=2,
        inverter_capacity_mw=50.0,
        arrays=TRACKING_ARRAYS,
    )
    day_start, day_end = local_day_bounds(TODAY, "Europe/Istanbul")
    all_out = (PartialOutage(day_start, day_end, frozenset({1, 2}), None),)
    with pytest.raises(CapacityInServiceError):
        dated_facts_in_service(
            (row_with_stations,), all_out, "Europe/Istanbul", MeasurementBasis.NET_EXPORT
        )
