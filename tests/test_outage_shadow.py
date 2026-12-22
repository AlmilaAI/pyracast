import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import OutageReferenceDecision, OutageReferenceSource
from pyracast.incidents.models import OutageCandidate, OutageCandidateEvidence, PlantIncident
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnectionRevision
from pyracast.method_forecasts import issue, outage_shadow_runtime
from pyracast.method_forecasts.assemble import hours_on
from pyracast.method_forecasts.inputs import WeatherSite, prepare
from pyracast.method_forecasts.outage_shadow import evaluate_outage_shadow
from pyracast.method_forecasts.runtime import plant_facts
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import MethodIssue, Plant, PlantConfiguration, ProductionObservation
from pyracast.plants.outage_signals import OutageSignal
from tests.support.domain import System
from tests.support.invariants import stored_again
from tests.support.meter_periods import Meter
from tests.support.metering import connect, disconnect
from tests.support.method_issues import (
    LIVE_SLOT,
    accept_any_record,
    capacity_of,
    enroll,
    neutral_plant,
)

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
TARGET = LIVE_SLOT.date() + DAY
NOW = LIVE_SLOT + 3 * DAY


@dataclass(frozen=True)
class Archived:
    system: System
    plant: Plant
    configuration: PlantConfiguration
    row: MethodIssue
    forecast: Callable[[str, MethodInput], MethodOutput]
    training: tuple[datetime, datetime, datetime]


@pytest.fixture
def archived(monkeypatch: pytest.MonkeyPatch) -> Archived:
    system, plant = neutral_plant(monkeypatch)
    plant = Plant.objects.select_related("region", "current_configuration__binding").get(
        pk=plant.pk
    )
    facts = enroll(system, plant, monkeypatch)
    assert plant.current_configuration is not None
    configuration = plant.current_configuration
    zone = configuration.timezone
    start, _ = local_day_bounds(LIVE_SLOT.date() - 2 * DAY, zone)
    training = (start + 9 * HOUR, start + 10 * HOUR, start + 11 * HOUR)
    monkeypatch.setattr(timezone, "now", lambda: LIVE_SLOT - DAY)
    for at in training:
        ProductionObservation.objects.create(
            plant=plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=at,
            ends_at=at + HOUR,
            energy_mwh=1,
            source="operator readings",
            recorded_by=system.member,
        )

    def model(version: str, inputs: MethodInput) -> MethodOutput:
        starts = {hour.start for hour in inputs.meter}
        # Withholding the two supported hours must keep their unsupported middle hour.
        power = 2 if starts == {training[1]} else 4
        diagnostics = DayDiagnostics({}, {}, None, 24, 1)
        return MethodOutput(
            version,
            tuple(
                DayForecast(
                    day,
                    "issued",
                    (Member.ICON_GLOBAL,),
                    tuple(HourForecast(begin, power, "blend") for begin in hours_on(day, zone)),
                    diagnostics,
                    stages=None,
                )
                for day in inputs.target_days
            ),
        )

    accept_any_record(monkeypatch)
    monkeypatch.setattr(issue, "forecast", model)
    monkeypatch.setattr(timezone, "now", lambda: LIVE_SLOT)
    site = WeatherSite(
        plant_facts(plant.region, facts),
        facts,
        capacity_of(facts.plant),
        LIVE_SLOT,
        Mode.PAID,
        "net_export",
    )
    prepared = prepare(site, LIVE_SLOT, {}, target_days=(TARGET,))
    assert tuple(hour.start for hour in prepared.inputs.meter) == training
    [row] = issue.compute_rows(site, configuration, prepared, lambda: 0.0)
    assert row.status == "issued"
    row.save()
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return Archived(system, plant, configuration, row, model, training)


def publish(
    archived: Archived,
    monkeypatch: pytest.MonkeyPatch,
    starts: tuple[datetime, ...],
    *,
    at: datetime = LIVE_SLOT - HOUR,
    configuration_id: int | None = None,
    meter_identity_revision_id: int | None = None,
    source: OutageReferenceSource = OutageReferenceSource.SOLCAST,
    meter_sources: tuple[str, ...] = (),
) -> None:
    signal = OutageSignal(
        kind="persistent_derating",
        starts_at=starts[0],
        ends_at=None,
        observed_through=starts[-1] + HOUR,
        severity=0.6,
        actual_mwh=4,
        expected_mwh=10,
        status="ongoing",
        evidence={
            "configuration_id": configuration_id or archived.configuration.pk,
            "measurement_basis": archived.configuration.measurement_basis,
            "meter_identity_revision_id": meter_identity_revision_id,
            "reference_source": source,
            "meter_sources": list(meter_sources),
            "comparison_intervals": [
                [begin.isoformat(), (begin + HOUR).isoformat()] for begin in starts
            ],
        },
        algorithm_version="trial-detector",
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        sync_signals(
            archived.plant.pk,
            signals=(signal,),
            evaluated_at=at,
            evidence_start=starts[0],
            evidence_end=at,
        )


def score(archived: Archived, now: datetime = NOW) -> dict[str, Any]:
    return evaluate_outage_shadow(archived.plant, TARGET, TARGET, now)


def test_operator_pairs_only_valid_daylight_and_never_writes(
    archived: Archived, monkeypatch: pytest.MonkeyPatch
) -> None:
    at_first, gap, at_last = archived.training
    publish(archived, monkeypatch, (at_first, at_last))
    publish(archived, monkeypatch, (at_first, gap, at_last), at=LIVE_SLOT)
    local_start, _ = local_day_bounds(TARGET, archived.configuration.timezone)
    for hour, quality in ((0, "valid"), (9, "valid"), (10, "invalid"), (11, "curtailed")):
        at = local_start + hour * HOUR
        ProductionObservation.objects.create(
            plant=archived.plant,
            configuration=archived.configuration,
            measurement_basis=archived.configuration.measurement_basis,
            starts_at=at,
            ends_at=at + HOUR,
            energy_mwh=1,
            quality=quality,
            source="operator readings",
            recorded_by=archived.system.member,
        )
    before = list(MethodIssue.objects.values())
    output = StringIO()
    call_command(
        "evaluate_outage_shadow",
        "--username",
        archived.system.admin.username,
        "--plant-id",
        str(archived.plant.pk),
        "--from",
        TARGET.isoformat(),
        stdout=output,
    )
    data = json.loads(output.getvalue())
    [day] = data["days"]
    assert day["date"] == TARGET.isoformat()
    assert day["status"] == "paired"
    assert day["issue_id"] == archived.row.pk
    assert day["reference_at"] == LIVE_SLOT.isoformat()
    assert day["missing_paired_hours"] == day["daylight_hours"] - 1 > 0
    assert data["summary"] == {
        "status": "paired",
        "requested_days": 1,
        "paired_days": 1,
        "excluded_training_hours": 2,
        "paired_hours": 1,
        "provisional_paired_hours": 0,
        "daylight_hours": day["daylight_hours"],
        "missing_paired_hours": day["missing_paired_hours"],
        "baseline_hourly_mae_mwh": 3.0,
        "shadow_hourly_mae_mwh": 1.0,
        "delta_hourly_mae_mwh": -2.0,
    }
    assert list(MethodIssue.objects.values()) == before
    assert OutageCandidate.objects.get().review_status == "pending"
    assert OutageCandidateEvidence.objects.count() == 2
    assert not PlantIncident.objects.exists()


@pytest.mark.parametrize(
    ("change_at", "reconnect", "matching_revision"),
    [
        (-30, "same", True),
        (-30, "replacement", False),
        (0, "same", True),
        (30, "same", True),
        (-30, None, False),
        (30, None, True),
    ],
)
def test_shadow_scope_uses_the_meter_at_the_forecast_reference(
    archived: Archived,
    monkeypatch: pytest.MonkeyPatch,
    change_at: int,
    reconnect: str | None,
    matching_revision: bool,
) -> None:
    actor, plant = archived.system.admin, archived.plant
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: LIVE_SLOT - 4 * DAY)
        meter = connect(plant, actor)
    first_identity = EpiasConnectionRevision.objects.get(connection=meter)
    publish(
        archived,
        monkeypatch,
        (archived.training[0], archived.training[2]),
        meter_identity_revision_id=first_identity.pk,
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: LIVE_SLOT + timedelta(minutes=change_at))
        assert disconnect(plant, actor)
        if reconnect is not None:
            returned = Meter() if reconnect == "same" else Meter(realtime=8)
            replacement = connect(plant, actor, returned, identity=returned.identity)
            assert replacement.eic == meter.eic
            assert replacement.revision > first_identity.revision

    [day] = score(archived)["days"]
    assert day["status"] == ("no_paired_hours" if matching_revision else "no_candidates")
    assert day["excluded_training_hours"] == (2 if matching_revision else 0)
    with CaptureQueriesContext(connection) as queries:
        admitted = outage_shadow_runtime._new_pairs(NOW)
    assert len(queries) == 1
    assert admitted == ([(plant.pk, TARGET)] if matching_revision else [])


@pytest.mark.parametrize(
    ("decision_at", "exclusions"),
    [(-30, 1), (0, 2), (30, 2)],
)
def test_shadow_scope_uses_only_the_reference_source_selected_at_that_time(
    archived: Archived,
    monkeypatch: pytest.MonkeyPatch,
    decision_at: int,
    exclusions: int,
) -> None:
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: LIVE_SLOT - 4 * DAY)
        meter = connect(archived.plant, archived.system.admin)
        identity = EpiasConnectionRevision.objects.get(connection=meter)
        OutageReferenceDecision.objects.create(
            configuration=archived.configuration,
            meter_identity=identity,
            source=OutageReferenceSource.SOLCAST,
            evidence={},
        )
    publish(
        archived,
        monkeypatch,
        (archived.training[0], archived.training[2]),
        meter_identity_revision_id=identity.pk,
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: LIVE_SLOT + timedelta(minutes=decision_at))
        OutageReferenceDecision.objects.create(
            configuration=archived.configuration,
            meter_identity=identity,
            source=OutageReferenceSource.SATELLITE,
            evidence={},
        )
    [old_only] = score(archived)["days"]
    if decision_at < 0:
        assert old_only["status"] == "no_candidates"
        assert outage_shadow_runtime._new_pairs(NOW) == []
    publish(
        archived,
        monkeypatch,
        (archived.training[1],),
        at=LIVE_SLOT - timedelta(minutes=15),
        meter_identity_revision_id=identity.pk,
        source=OutageReferenceSource.SATELLITE,
    )
    [day] = score(archived)["days"]
    assert day["excluded_training_hours"] == exclusions
    assert outage_shadow_runtime._new_pairs(NOW) == [(archived.plant.pk, TARGET)]


@pytest.mark.parametrize("provider", ["settlement_injection", "realtime_generation"])
def test_shadow_scope_does_not_guess_the_meter_of_unpinned_provider_evidence(
    archived: Archived, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    publish(
        archived,
        monkeypatch,
        (archived.training[0],),
        meter_sources=(provider,),
    )
    [day] = score(archived)["days"]
    assert day["status"] == "no_candidates"
    assert outage_shadow_runtime._new_pairs(NOW) == []


@pytest.mark.parametrize(
    ("scenario", "status", "detail"),
    [
        ("no_candidates", "no_candidates", None),
        ("too_late", "no_candidates", None),
        ("different_scope", "no_candidates", None),
        ("different_hours", "no_training_hours_excluded", None),
        ("no_manifest", "inputs_unavailable", None),
        ("digest", "baseline_mismatch", "input_digests"),
        ("prediction", "baseline_mismatch", "archived_hourly_forecast"),
        ("prediction_len", "baseline_mismatch", "archived_hourly_forecast"),
        ("prediction_time", "baseline_mismatch", "archived_hourly_forecast"),
        ("no_baseline", "baseline_mismatch", "archived_hourly_forecast"),
        ("wrong_version", "invalid_data", None),
        ("wrong_targets", "invalid_data", None),
        ("incomplete_baseline", "invalid_data", None),
        ("invalid", "invalid_data", None),
        ("binding", "binding_mismatch", None),
        ("shadow_unavailable", "shadow_unavailable", "short_meter_history"),
        ("no_actual", "no_paired_hours", None),
    ],
)
def test_unavailable_comparisons_keep_their_reason(
    archived: Archived,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    status: str,
    detail: str | None,
) -> None:
    at_first, _, at_last = archived.training
    if scenario != "no_candidates":
        publish(
            archived,
            monkeypatch,
            (at_first - DAY,) if scenario == "different_hours" else (at_first, at_last),
            at=LIVE_SLOT if scenario == "too_late" else LIVE_SLOT - HOUR,
            configuration_id=archived.configuration.pk + 1
            if scenario == "different_scope"
            else None,
        )
    if scenario == "no_manifest":
        stored_again(archived.row, inputs={})
    elif scenario == "digest":
        stored_again(archived.row, inputs=archived.row.inputs | {"meter_sha256": "0" * 64})
    elif scenario.startswith("prediction"):
        payload = archived.row.payloads
        assert payload is not None
        intervals = payload["60"]["intervals"]
        if scenario == "prediction_len":
            intervals.pop()
        elif scenario == "prediction_time":
            intervals[0]["start"] = (
                datetime.fromisoformat(intervals[0]["start"]) + HOUR
            ).isoformat()
        else:
            intervals[0]["energy_mwh"] = 5
        stored_again(archived.row, payloads=payload)
    elif scenario == "invalid":
        stored_again(archived.row, inputs=archived.row.inputs | {"as_of": "not a time"})
    elif scenario == "binding":
        stored = archived.row.inputs
        stored_again(archived.row, inputs=stored | {"site": stored["site"] | {"latitude": 38.0}})
    elif scenario in {
        "shadow_unavailable",
        "no_baseline",
        "wrong_version",
        "wrong_targets",
        "incomplete_baseline",
    }:

        def changed_model(version: str, inputs: MethodInput) -> MethodOutput:
            result = archived.forecast(version, inputs)
            [day] = result.days
            if scenario == "wrong_version":
                return replace(result, version="changed")
            if scenario == "wrong_targets":
                return replace(result, days=())
            if scenario == "incomplete_baseline":
                return replace(result, days=(replace(day, hours=day.hours[:-1]),))
            if scenario == "shadow_unavailable" and len(inputs.meter) == 3:
                return result
            return replace(result, days=(replace(day, status="short_meter_history", hours=()),))

        monkeypatch.setattr(issue, "forecast", changed_model)

    data = score(archived)
    [day] = data["days"]
    assert (day["status"], day["detail"]) == (status, detail)
    assert data["summary"]["status"] == "no_paired_hours"
    assert data["summary"]["paired_hours"] == 0
    assert data["summary"]["delta_hourly_mae_mwh"] is None


def test_missing_day_ahead_issue_and_invalid_operator_requests(archived: Archived) -> None:
    historical: dict[str, Any] = evaluate_outage_shadow(archived.plant, TARGET - DAY, TARGET, NOW)
    assert [header["status"] for header in historical["days"]] == [
        "no_day_ahead_issue",
        "no_candidates",
    ]
    args: tuple[str, ...] = ("--plant-id", str(archived.plant.pk), "--from", TARGET.isoformat())
    with pytest.raises(CommandError, match="active platform administrator"):
        call_command("evaluate_outage_shadow", *args, "--username", archived.system.member.username)
    args = (*args, "--username", archived.system.admin.username)
    with pytest.raises(CommandError, match="consecutive days"):
        call_command("evaluate_outage_shadow", *args, "--to", (TARGET + 7 * DAY).isoformat())
    with pytest.raises(CommandError, match="current day"):
        call_command("evaluate_outage_shadow", *args, "--to", NOW.date().isoformat())


def test_a_same_day_issue_is_outside_the_trial(archived: Archived) -> None:
    start, _ = local_day_bounds(TARGET, archived.configuration.timezone)
    same_day = start + HOUR
    stored_again(archived.row, reference_at=same_day, slot_at=same_day, issued_at=same_day)
    assert score(archived)["days"][0]["status"] == "no_day_ahead_issue"


def test_the_historical_local_day_must_be_complete(archived: Archived) -> None:
    _, end = local_day_bounds(TARGET, archived.configuration.timezone)
    archived.plant.region.timezone = "Asia/Tokyo"
    assert score(archived, now=end - HOUR)["days"][0]["status"] == "target_not_complete"


def test_outage_shadow_selects_only_current_basis_issues_after_basis_switch(
    archived: Archived, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.accounts.authorization import Member as WorkspaceMember
    from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
    from pyracast.method_forecasts.models import OutageShadowSample
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.domain import declared_start
    from tests.support.plant_operations import set_plant_inverter

    at_first, _, at_last = archived.training
    publish(archived, monkeypatch, (at_first, at_last))

    # Pre-existing stored sample remains untouched across a later basis switch.
    existing_sample = OutageShadowSample.objects.create(
        plant=archived.plant,
        target_date=TARGET - DAY,
        next_attempt_at=NOW,
        evaluated_at=NOW,
        result={"summary": {"status": "paired"}},
    )

    set_plant_inverter(archived.plant, 70.0)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(minutes=10))
        plant = revise_plant(
            WorkspaceMember(archived.system.member),
            archived.system.tenant.pk,
            archived.system.region.pk,
            archived.plant.pk,
            PlantParameters(
                name=archived.plant.name,
                production_start=declared_start(archived.plant),
                measurement_basis=MeasurementBasis.AC_GENERATION,
            ),
        )
    plant = Plant.objects.select_related("region", "current_configuration").get(pk=plant.pk)
    c2 = plant.current_configuration
    assert c2 is not None
    assert c2.measurement_basis == MeasurementBasis.AC_GENERATION

    # With only the earlier net_export issue, both fresh evaluation and enrollment skip it.
    old_only = evaluate_outage_shadow(plant, TARGET, TARGET, NOW)
    old_days = old_only["days"]
    assert isinstance(old_days, list)
    assert old_days[0]["status"] == "no_day_ahead_issue"
    assert outage_shadow_runtime._new_pairs(NOW) == []

    # Recorded replay and previously stored sample decisions remain intact.
    replayed = prepare_recorded_issue(archived.row)
    assert recorded_inputs_match(archived.row, replayed)
    existing_sample.refresh_from_db()
    assert existing_sample.result == {"summary": {"status": "paired"}}

    # Add an eligible ac_generation issue at an earlier slot than the old net_export issue so
    # selecting without the basis filter would pick the newer net_export issue instead.
    earlier_slot = LIVE_SLOT - timedelta(minutes=30)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: LIVE_SLOT - DAY)
        for at in archived.training:
            ProductionObservation.objects.create(
                plant=plant,
                configuration=c2,
                measurement_basis=MeasurementBasis.AC_GENERATION,
                starts_at=at,
                ends_at=at + HOUR,
                energy_mwh=1.5,
                source="operator readings",
                recorded_by=archived.system.member,
            )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: earlier_slot)
        ac_site = WeatherSite(
            plant_facts(plant.region, archived.row.facts),
            archived.row.facts,
            capacity_of(plant),
            earlier_slot,
            Mode.PAID,
            MeasurementBasis.AC_GENERATION,
        )
        ac_prepared = prepare(ac_site, earlier_slot, {}, target_days=(TARGET,))
        [ac_issue] = issue.compute_rows(ac_site, c2, ac_prepared, lambda: 0.0)
        assert ac_issue.status == "issued"
        ac_issue.save()
    ac_signal = OutageSignal(
        kind="persistent_derating",
        starts_at=at_first,
        ends_at=None,
        observed_through=at_last + HOUR,
        severity=0.6,
        actual_mwh=4,
        expected_mwh=10,
        status="ongoing",
        evidence={
            "configuration_id": c2.pk,
            "measurement_basis": MeasurementBasis.AC_GENERATION,
            "meter_identity_revision_id": None,
            "reference_source": OutageReferenceSource.SOLCAST,
            "meter_sources": [],
            "comparison_intervals": [
                [begin.isoformat(), (begin + HOUR).isoformat()] for begin in (at_first, at_last)
            ],
        },
        algorithm_version="trial-detector",
    )
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: earlier_slot - HOUR)
        sync_signals(
            plant.pk,
            signals=(ac_signal,),
            evaluated_at=earlier_slot - HOUR,
            evidence_start=at_first,
            evidence_end=earlier_slot - HOUR,
        )

    both = evaluate_outage_shadow(plant, TARGET, TARGET, NOW)
    both_days = both["days"]
    assert isinstance(both_days, list)
    [day] = both_days
    assert day["issue_id"] == ac_issue.pk
    assert day["status"] == "no_paired_hours"
    assert day["excluded_training_hours"] == 2
    assert outage_shadow_runtime._new_pairs(NOW) == [(plant.pk, TARGET)]
