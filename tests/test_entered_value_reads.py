import hashlib
import math
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.epias import EpiasPlant
from pyracast.errors import ConflictError, ErrorCode
from pyracast.forecast_method.contract import MeterHour, PlantFacts, Site
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.irradiance import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.method_forecasts.assemble import meter_digest
from pyracast.method_forecasts.checking import meter_day_complete
from pyracast.method_forecasts.inputs import (
    WeatherSite,
    prepare,
    recorded_call,
    recorded_inputs_match,
    undated_plant_facts,
)
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.weather_history_eligibility import (
    history_site,
    manual_days,
    meter_evidence,
)
from pyracast.openmeteo import fetch as openmeteo_fetch
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import open_client
from pyracast.openmeteo.series import VARIABLES, Model
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.calibration_data import build_calibration_dataset
from pyracast.plants.capacity import Values, latest_capacity
from pyracast.plants.measurement_policy import MEASUREMENT_POLICY
from pyracast.plants.measurements import (
    MeterHourPolicy,
    MeterHoursBySource,
    meter_hours_by_source,
    select_measurements,
    select_plant_meter,
    select_production_measurements,
    selection_fingerprint,
)
from pyracast.plants.models import (
    CalibrationRun,
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountingType,
    Plant,
    PlantMethodFacts,
    PlantSubmission,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import production_history
from pyracast.plants.production_changes import (
    ObservationInput,
    change_production,
)
from pyracast.regions.operations import submit_region
from tests.support.approvals import approve_region
from tests.support.domain import NOW, declared_start
from tests.support.hosted_weather import seed_hosted_runs
from tests.support.metering import PROVIDER_PLANT, FixtureClient, connect
from tests.support.method_issues import SLOT, capacity_of, enroll, neutral_plant, recorded_access
from tests.support.plant_operations import make_plant, make_provider_plant, saved_actuals
from tests.support.production_changes import edit, revert_token, write
from tests.support.production_files import enter_observations
from tests.support.provisional_measurements import DAY, acquisition
from tests.support.retrospective import held_issue, held_run

pytestmark = pytest.mark.django_db(transaction=True)

HALF = timedelta(minutes=30)
HOUR = timedelta(hours=1)
PAIR_START = datetime(2026, 11, 27, 10, tzinfo=UTC)
V2_POLICY = "manual-over-settlement-over-provisional-hour-v2"
V3_POLICY = "manual-over-settlement-over-provisional-hour-v3"
V4_POLICY = "manual-over-settlement-over-provisional-hour-v4"
CODE_B = EpiasPlant(8, "40W000000000788C", "Solar plant B", "Solar")


class _DualCodeClient(FixtureClient):
    def list_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        return (PROVIDER_PLANT, CODE_B)


def _interval_by_start(history: dict[str, object], start: datetime) -> dict[str, object]:
    intervals = history["intervals"]
    assert isinstance(intervals, list)
    for row in intervals:
        if row["starts_at"] == start:
            return dict(row)
    raise AssertionError(f"Interval {start.isoformat()} not found")


def test_same_scope_reapproval_keeps_entered_values_across_screen_calibration_method_and_editor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_provider_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    start, end = local_day_bounds(DAY, c1.timezone)
    saved_actuals(system, DAY)
    slot10 = start + 10 * HOUR
    slot11 = start + 11 * HOUR
    obs10_id = write(system, plant, [edit(slot10, 2.5)])["ids"][0]
    obs11_id = enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=c1.pk,
        unit="MWh",
        observations=[ObservationInput(slot11, slot11 + HOUR, Decimal("3.0"), "valid", "meter")],
    )["ids"][0]

    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Revised plant",
        ),
    )
    plant.refresh_from_db()
    c2 = plant.current_configuration
    assert c2 is not None
    assert c2.pk != c1.pk
    assert (c2.measurement_basis, c2.code_run) == (c1.measurement_basis, c1.code_run)

    history = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    row10 = _interval_by_start(history, slot10)
    assert row10["effective"] is not None
    assert isinstance(row10["effective"], dict)
    assert row10["effective"]["energy_mwh"] == 2.5
    assert isinstance(row10["observation"], dict)
    assert row10["observation"]["id"] == obs10_id
    assert row10["observation"]["measurement_basis"] == MeasurementBasis.NET_EXPORT
    assert row10["other_basis_observations"] == []
    assert row10["can_edit"] is True
    assert row10["can_revert"] is True
    assert row10["edit_unavailable_reason"] is None

    selected, _ = select_measurements(c2, start, end, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in selected] == [
        (slot10, 2.5),
        (slot11, 3.0),
    ]
    meter_rows, dropped = select_plant_meter(plant, start, end, NOW)
    assert dropped == 0
    assert [(row.starts_at, row.energy_mwh) for row in meter_rows] == [
        (slot10, 2.5),
        (slot11, 3.0),
    ]

    # Calibration dataset counts a late C1 observation beyond the watermark under v3.
    run = CalibrationRun.objects.create(
        plant=plant,
        configuration=c2,
        binding=system.binding,
        capacity=capacity_of(plant),
        requested_by=system.member,
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
        code_run=c2.code_run,
        observation_id_cutoff=obs10_id,
        measurement_selection_policy=MEASUREMENT_POLICY,
    )
    dataset = build_calibration_dataset(run, c2)
    assert dataset.selection["recorded_after_cutoff"] == 1

    # Editing an earlier same-scope observation, even submitting the older C1 configuration_id,
    # succeeds and writes under C2.
    edited = change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=c1.pk,
        unit="MWh",
        changes=[edit(slot10, 4.0, revision_id=obs10_id)],
    )
    edited_obs = ProductionObservation.objects.get(pk=edited["ids"][0])
    assert edited_obs.configuration_id == c2.pk
    assert edited_obs.supersedes_id == obs10_id

    # Reverting that observation under C2 also succeeds.
    reverted = change_production(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=c2.pk,
        unit="MWh",
        changes=[
            edit(
                slot10,
                0,
                revision_id=edited_obs.pk,
                action="revert",
                expected_revert_token=revert_token(plant, slot10),
            )
        ],
    )
    assert ProductionObservation.objects.get(pk=reverted["ids"][0]).is_reverted is True

    # Re-importing the identical C1 observation under C2 is idempotent.
    reimported = enter_observations(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=c2.pk,
        unit="MWh",
        observations=[ObservationInput(slot11, slot11 + HOUR, Decimal("3.0"), "valid", "meter")],
    )
    assert reimported == {"created": 0, "existing": 1, "count": 1, "ids": [obs11_id]}


def test_cross_configuration_half_hours_pair_into_one_hour_under_v3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    write(system, plant, [edit(PAIR_START, 0.0, minutes=30)])
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HALF)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant) - timedelta(days=1),
        ),
    )
    c2 = plant.current_configuration
    assert c2 is not None
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    write(system, plant, [edit(PAIR_START + HALF, 1.25, minutes=30)])

    rows, dropped = select_plant_meter(plant, PAIR_START, PAIR_START + HOUR, SLOT)
    assert dropped == 0
    assert [(row.starts_at, row.energy_mwh) for row in rows] == [(PAIR_START, 1.25)]
    selected, _ = select_measurements(c2, PAIR_START, PAIR_START + HOUR, SLOT)
    assert [(row.starts_at, row.energy_mwh) for row in selected] == [
        (PAIR_START, 0.0),
        (PAIR_START + HALF, 1.25),
    ]


def test_basis_switch_isolates_method_history_meter_scores_checking_and_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    capacity = capacity_of(plant)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(hours=2))
    connection = connect(plant, system.admin)
    plant.refresh_from_db()
    c1 = plant.current_configuration
    assert c1 is not None
    meter_day = date(2026, 11, 27)
    start, end = local_day_bounds(meter_day, c1.timezone)
    slot10 = start + 10 * HOUR
    slot11 = start + 11 * HOUR
    acquisition((c1, connection), "realtime_generation", day=meter_day, values=["20"] * 24)
    acquisition((c1, connection), "settlement_injection", day=meter_day, values=["19"] * 24)
    net_export_obs_id = write(system, plant, [edit(slot10, 2.0)])["ids"][0]

    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    c2 = plant.current_configuration
    assert c2 is not None
    assert c2.measurement_basis == MeasurementBasis.AC_GENERATION
    assert EpiasConnection.objects.get(pk=connection.pk).enabled is True

    ac_obs_id = write(system, plant, [edit(slot10, 4.5)])["ids"][0]

    meter_rows, dropped = select_plant_meter(plant, start, end, SLOT)
    assert dropped == 0
    assert [(row.starts_at, row.energy_mwh) for row in meter_rows] == [(slot10, 4.5)]

    site = WeatherSite(
        PlantFacts(Site(39, 35, 1000), c2.timezone, (), ()),
        facts,
        capacity,
        SLOT,
        Mode.PAID,
        MeasurementBasis.AC_GENERATION,
    )
    assert meter_day_complete(site) is False
    assert meter_hours_by_source(plant, start, end, SLOT) == MeterHoursBySource({}, {})

    history = production_history(
        plant, start_date=meter_day, end_date=meter_day, native_intervals=True
    )
    row10 = _interval_by_start(history, slot10)
    assert isinstance(row10["effective"], dict)
    assert row10["effective"]["energy_mwh"] == 4.5
    assert isinstance(row10["observation"], dict)
    assert row10["observation"]["id"] == ac_obs_id
    assert row10["observation"]["measurement_basis"] == MeasurementBasis.AC_GENERATION
    assert row10["can_edit"] is True
    assert row10["can_revert"] is True
    other = row10["other_basis_observations"]
    assert isinstance(other, list)
    assert len(other) == 1
    assert other[0]["id"] == net_export_obs_id
    assert other[0]["measurement_basis"] == MeasurementBasis.NET_EXPORT
    assert other[0]["energy_mwh"] == 2.0

    row11 = _interval_by_start(history, slot11)
    assert row11["effective"] is None
    assert row11["provider_originals"] == []
    assert row11["other_basis_observations"] == []
    assert history["days"][0]["total_mwh"] is None


def test_weather_history_eligibility_isolates_epias_and_observations_by_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.capacity import Row
    from tests.support.method_issues import enrol_capacity

    system, plant = neutral_plant(monkeypatch)
    enrol_capacity(
        plant,
        system.member,
        NOW,
        (Row(1, date(2025, 10, 23), 100, 130, inverter_capacity_mw=100),),
    )
    connection = connect(plant, system.admin)
    plant.refresh_from_db()
    c1 = plant.current_configuration
    assert c1 is not None
    acquisition(
        (c1, connection), "settlement_injection", day=DAY, values=["12"] * 24, complete=True
    )
    obs_day = DAY - timedelta(days=1)
    start, _ = local_day_bounds(obs_day, c1.timezone)
    write(system, plant, [edit(start + 10 * HOUR, 1.5)])
    from pyracast.method_forecasts.readiness import plant_forecast_reasons

    assert all(r.code != "no_production_data" for r in plant_forecast_reasons(plant, now=NOW))

    submission = PlantSubmission.objects.create(
        plant=plant,
        base_configuration=c1,
        production_start=c1.production_start,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        submitted_by=system.member,
    )
    preview_site = history_site(plant, NOW, approval=submission)
    assert preview_site is not None
    assert preview_site.measurement_basis == MeasurementBasis.AC_GENERATION
    preview_evidence = meter_evidence(plant, preview_site, NOW)
    assert preview_evidence.expected == frozenset()
    assert preview_evidence.observation_id is None
    assert manual_days(plant, preview_site, preview_evidence, NOW) == frozenset()

    submission.delete()
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    live_site = history_site(plant, NOW)
    assert live_site is not None
    assert live_site.measurement_basis == MeasurementBasis.AC_GENERATION
    live_evidence = meter_evidence(plant, live_site, NOW)
    assert live_evidence.expected == frozenset()
    assert live_evidence.observation_id is None
    assert manual_days(plant, live_site, live_evidence, NOW) == frozenset()
    missing = next(
        r for r in plant_forecast_reasons(plant, now=NOW) if r.code == "no_production_data"
    )
    assert missing.remedy == "production_file"


def test_recorded_v2_method_issue_replays_unchanged_while_new_issues_pin_v4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    capacity = capacity_of(plant)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HOUR)
    write(system, plant, [edit(PAIR_START, 0.0, minutes=30)])
    monkeypatch.setattr(timezone, "now", lambda: SLOT - HALF)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant) - timedelta(days=1),
        ),
    )
    c2 = plant.current_configuration
    assert c2 is not None
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=15))
    write(system, plant, [edit(PAIR_START + HALF, 1.25, minutes=30)])

    held_run(datetime(2026, 11, 28, 0, tzinfo=UTC), fetched_at=SLOT - timedelta(minutes=30))
    site = WeatherSite(
        PlantFacts(Site(39, 35, 1000), c2.timezone, (), ()),
        facts,
        capacity,
        SLOT,
        Mode.PAID,
        c2.measurement_basis,
    )
    prepared = prepare(site, SLOT, {}, meter_known_by=SLOT)
    assert prepared.manifest["measurement_selection_policy"] == V4_POLICY
    assert prepared.inputs.meter == (MeterHour(PAIR_START, 1.25),)

    target_day = prepared.inputs.target_days[0]
    v3 = prepare(site, SLOT, {}, meter_known_by=SLOT, measurement_selection_policy=V3_POLICY)
    assert v3.manifest["measurement_selection_policy"] == V3_POLICY
    assert v3.inputs.meter == prepared.inputs.meter
    v3_issue = held_issue(
        facts,
        day=target_day,
        slot=SLOT,
        origin=MethodIssueOrigin.LIVE,
        inputs={
            **v3.manifest,
            "target_runs": v3.target_runs[target_day.isoformat()],
        },
        issued_at=SLOT,
    )
    v3_replay = recorded_call(v3_issue).prepare()
    assert recorded_inputs_match(v3_issue, v3_replay) is True
    assert v3_replay.inputs.meter == (MeterHour(PAIR_START, 1.25),)

    # Legacy v2 issue without measurement_selection_policy keeps its v2 empty meter digest.
    legacy_manifest = {
        key: value
        for key, value in prepared.manifest.items()
        if key != "measurement_selection_policy"
    }
    legacy_manifest["meter_sha256"] = meter_digest(())
    legacy_manifest["meter_policy"] = MeterHourPolicy.COMPLETE_PAIRS.value
    legacy_issue = held_issue(
        facts,
        day=target_day,
        slot=SLOT + timedelta(minutes=10),
        reference_at=SLOT,
        origin=MethodIssueOrigin.LIVE,
        inputs={
            **legacy_manifest,
            "target_runs": prepared.target_runs[target_day.isoformat()],
        },
        issued_at=SLOT + timedelta(minutes=10),
    )
    v2_replay = recorded_call(legacy_issue).prepare()
    assert v2_replay.inputs.meter == ()
    assert recorded_inputs_match(legacy_issue, v2_replay) is True

    with pytest.raises(ValueError, match="measurement selection policy"):
        prepare(site, SLOT, {}, meter_known_by=SLOT, measurement_selection_policy="unknown-policy")
    for offset, bad_policy in ((20, "unknown-policy"), (30, 123)):
        bad_slot = SLOT + timedelta(minutes=offset)
        bad_issue = held_issue(
            facts,
            day=target_day,
            slot=bad_slot,
            reference_at=SLOT,
            origin=MethodIssueOrigin.LIVE,
            inputs={
                **prepared.manifest,
                "measurement_selection_policy": bad_policy,
                "target_runs": prepared.target_runs[target_day.isoformat()],
            },
            issued_at=bad_slot,
        )
        with pytest.raises(ValueError, match="measurement selection policy"):
            recorded_call(bad_issue)


@pytest.mark.django_db(transaction=True, reset_sequences=True)
def test_recorded_v2_calibration_run_keeps_v2_reads_and_input_sha256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json

    from pyracast.forecasts.actuals import ACTUAL_COMPOSITION_POLICY, select_archived_actual_source
    from pyracast.forecasts.history import HISTORY_SELECTION_POLICY
    from pyracast.forecasts.intraday import completed_actual_intervals
    from pyracast.plants.forecast_sources import compose_snapshots

    system, plant = make_provider_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    start, end = local_day_bounds(DAY, c1.timezone)
    saved_actuals(system, DAY)
    obs1_id = write(system, plant, [edit(start + 10 * HOUR, 2.0)])["ids"][0]
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            production_start=declared_start(plant) - timedelta(days=1),
            name="Revised",
        ),
    )
    plant.refresh_from_db()
    c2 = plant.current_configuration
    assert c2 is not None
    obs2_id = write(system, plant, [edit(start + 11 * HOUR, 3.0)])["ids"][0]
    # A post-watermark earlier-configuration observation is ignored under v2 and counted under v3.
    late_c1 = ProductionObservation.objects.create(
        plant=plant,
        configuration=c1,
        measurement_basis=c1.measurement_basis,
        code_run=0,
        starts_at=start + 12 * HOUR,
        ends_at=start + 13 * HOUR,
        energy_mwh=4.0,
        source="operator",
        recorded_by=system.member,
    )
    assert late_c1.pk > obs2_id

    # Independently derive the canonical v2 fingerprint payload without selection_fingerprint.
    source = select_archived_actual_source(c2.binding, DAY, NOW)
    assert source is not None
    assert source.snapshot is not None
    composition = source.composition or compose_snapshots([source.snapshot], start, end)
    reference_content = {
        DAY.isoformat(): {
            "intervals": [
                {
                    key: value
                    for key, value in row.items()
                    if key not in {"source_snapshot_id", "source_kind"}
                }
                for row in completed_actual_intervals(composition.intervals, NOW)
            ],
            "endpoint": "estimated_actuals",
            "historical_import": False,
            "selection_policy": ACTUAL_COMPOSITION_POLICY,
        }
    }

    def independent_sha256(policy: str, rows_payload: list[dict[str, Any]]) -> str:
        payload = {
            "policy": policy,
            "reference_selection_policy": HISTORY_SELECTION_POLICY,
            "native_composition_policy": ACTUAL_COMPOSITION_POLICY,
            "configuration": c2.pk,
            "rows": rows_payload,
            "reference": reference_content,
            "excluded_periods": [],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()

    obs1_row = {
        "start": (start + 10 * HOUR).astimezone(UTC).isoformat(),
        "end": (start + 11 * HOUR).astimezone(UTC).isoformat(),
        "energy": 2.0,
        "quality": "valid",
        "source": "meter",
        "manual_id": obs1_id,
        "provider": None,
    }
    obs2_row = {
        "start": (start + 11 * HOUR).astimezone(UTC).isoformat(),
        "end": (start + 12 * HOUR).astimezone(UTC).isoformat(),
        "energy": 3.0,
        "quality": "valid",
        "source": "meter",
        "manual_id": obs2_id,
        "provider": None,
    }
    assert (c2.pk, obs1_id, obs2_id) == (2, 1, 2)
    pinned_v2_sha = "7f8384e066d599dbe761386c8f782b29cd577245dcdd1c07a2aeb8f1470590ba"
    expected_v2_sha = independent_sha256(V2_POLICY, [obs2_row])
    assert expected_v2_sha == pinned_v2_sha
    expected_v3_sha = independent_sha256(V3_POLICY, [obs1_row, obs2_row])
    assert expected_v2_sha != expected_v3_sha

    assert MEASUREMENT_POLICY == V4_POLICY
    v2_run = CalibrationRun.objects.create(
        plant=plant,
        configuration=c2,
        binding=system.binding,
        capacity=capacity_of(plant),
        requested_by=system.member,
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
        code_run=0,
        observation_id_cutoff=obs2_id,
        measurement_selection_policy=V2_POLICY,
        input_sha256=expected_v2_sha,
        reference_snapshot_ids={DAY.isoformat(): source.pin},
    )
    v2_dataset = build_calibration_dataset(v2_run, c2)
    observations = v2_dataset.manifest["observations"]
    assert isinstance(observations, list)
    assert [row["observation_id"] for row in observations] == [obs2_id]
    assert v2_dataset.selection["recorded_after_cutoff"] == 0

    reread_v2_rows, _ = select_measurements(
        c2,
        start,
        end,
        NOW,
        observation_id_cutoff=v2_run.observation_id_cutoff,
        code_run=v2_run.code_run,
        policy=v2_run.measurement_selection_policy,
    )
    assert [row.pk for row in reread_v2_rows] == [obs2_id]
    reread_v2_sha, _ = selection_fingerprint(
        c2, reread_v2_rows, NOW, policy=v2_run.measurement_selection_policy
    )
    assert reread_v2_sha == v2_run.input_sha256 == expected_v2_sha

    v3_rows, _ = select_measurements(
        c2,
        start,
        end,
        NOW,
        observation_id_cutoff=obs2_id,
        code_run=0,
        policy=V3_POLICY,
    )
    assert [row.pk for row in v3_rows] == [obs1_id, obs2_id]
    v3_sha, _ = selection_fingerprint(c2, v3_rows, NOW, policy=V3_POLICY)
    assert v3_sha == expected_v3_sha

    v3_run = CalibrationRun(
        plant=plant,
        configuration=c2,
        binding=system.binding,
        capacity=capacity_of(plant),
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
        code_run=0,
        observation_id_cutoff=obs2_id,
        measurement_selection_policy=V3_POLICY,
        input_sha256=expected_v3_sha,
        reference_snapshot_ids={DAY.isoformat(): source.pin},
    )
    entries = build_calibration_dataset(v3_run, c2).manifest["observations"]
    assert isinstance(entries, list)
    assert [row["observation_id"] for row in entries] == [obs1_id, obs2_id]

    fresh_run = CalibrationRun(
        plant=plant,
        configuration=c2,
        binding=system.binding,
        window_start=DAY,
        window_end=DAY,
        cutoff_at=NOW,
    )
    assert fresh_run.measurement_selection_policy == V3_POLICY


def test_entries_stay_across_a_code_switch_and_return_and_a_stale_run0_id_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plant: Plant
    system, plant = make_plant(monkeypatch)
    c0 = plant.current_configuration
    assert c0 is not None
    zone = ZoneInfo(c0.timezone)
    start, end = local_day_bounds(DAY, zone.key)
    slot08 = start + 8 * HOUR
    slot09 = start + 9 * HOUR
    slot10 = start + 10 * HOUR

    write(system, plant, [edit(slot08, 2.0)])
    obs0_09_id = write(system, plant, [edit(slot09, 3.0)])["ids"][0]

    # Connect code A (code_run: 0 -> 1).
    connect(plant, system.admin, client=_DualCodeClient(), identity=PROVIDER_PLANT)
    plant.refresh_from_db()
    c_run1 = plant.current_configuration
    assert c_run1 is not None
    assert c_run1.code_run == 1

    # Stale run-0 revision id fails with 409 ConflictError (not "earlier technical details").
    with pytest.raises(ConflictError) as conflict:
        write(system, plant, [edit(slot09, 7.0, revision_id=obs0_09_id)])
    assert conflict.value.code == ErrorCode.PRODUCTION_REVISION_CHANGED

    # Boundary overlap: a legacy stored run-1 30-min observation [08:30, 09:00) masks the run-0
    # [08:00, 09:00) observation even when querying only [08:00, 08:30) under v3 and v2 replay.
    ProductionObservation.objects.create(
        plant=plant,
        configuration=c_run1,
        code_run=c_run1.code_run,
        measurement_basis=c_run1.measurement_basis,
        starts_at=slot08 + HALF,
        ends_at=slot08 + HOUR,
        energy_mwh=Decimal("0.800000"),
        quality="valid",
        source="operator",
        recorded_by=system.member,
    )
    assert select_measurements(c_run1, slot08, slot08 + HALF, NOW)[0] == []
    assert select_measurements(c_run1, slot08, slot08 + HALF, NOW, policy=V2_POLICY)[0] == []

    # Same boundary overlap rule holds for other_basis_heads on ac_generation.
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    c_ac_run1 = plant.current_configuration
    assert c_ac_run1 is not None
    assert c_ac_run1.code_run == 1
    selected_boundary = select_production_measurements(plant, c_ac_run1, slot08, slot08 + HALF, NOW)
    assert selected_boundary.other_basis_heads == ()

    # Write a run-1 ac_generation observation on slot10, then switch back to net_export and cycle
    # EPİAŞ codes A -> B -> A (code_run 1 -> 2 -> 3).
    write(system, plant, [edit(slot10, 5.0)])
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
    )
    connect(plant, system.admin, client=_DualCodeClient(), identity=CODE_B)
    connect(plant, system.admin, client=_DualCodeClient(), identity=PROVIDER_PLANT)
    plant.refresh_from_db()
    c_run3 = plant.current_configuration
    assert c_run3 is not None
    assert c_run3.code_run == 3

    kept = [(slot08 + HALF, 0.8), (slot09, 3.0)]
    rows, _ = select_measurements(c_run3, start, end, NOW)
    assert [(row.starts_at, row.energy_mwh) for row in rows] == kept
    meter_rows, dropped = select_plant_meter(plant, start, end, NOW)
    assert dropped == 1
    assert [(row.starts_at, row.energy_mwh) for row in meter_rows] == kept[1:]
    earlier, _ = select_measurements(c_run1, start, end, NOW, policy=V2_POLICY)
    assert [(row.starts_at, row.energy_mwh) for row in earlier] == kept
    history = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    row10 = _interval_by_start(history, slot10)
    assert row10["effective"] is None
    others = row10["other_basis_observations"]
    assert isinstance(others, list)
    assert [row["energy_mwh"] for row in others] == [5.0]


def test_ac_generation_configuration_ignores_epias_snapshot_stored_under_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import (
        EpiasCollectionJob,
        EpiasConnection,
        EpiasJobStatus,
        EpiasSnapshot,
        EpiasSourceKind,
    )
    from pyracast.plants.measurements import select_provider_measurements
    from pyracast.plants.performance import production_comparison
    from pyracast.plants.production import native_production_days
    from tests.support.plant_operations import set_plant_inverter

    plant: Plant
    system, plant = make_plant(monkeypatch)
    set_plant_inverter(plant, 100.0)
    connect(plant, system.admin, client=_DualCodeClient(), identity=PROVIDER_PLANT)
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    c2 = plant.current_configuration
    assert c2 is not None
    assert c2.measurement_basis == MeasurementBasis.AC_GENERATION
    connection = EpiasConnection.objects.get(plant=plant)
    assert connection.enabled

    # Store an EPİAŞ snapshot directly under the new ac_generation configuration.
    zone = ZoneInfo(c2.timezone)
    start, end = local_day_bounds(DAY, zone.key)
    slot08 = start + 8 * HOUR
    job = EpiasCollectionJob.objects.create(
        plant=plant,
        configuration=c2,
        connection=connection,
        connection_revision=connection.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        scheduled_for=NOW - HOUR,
        available_at=NOW - HOUR,
        provider_plant={"id": connection.provider_plant_id, "eic": connection.eic},
        status=EpiasJobStatus.SUCCEEDED,
    )
    snapshot = EpiasSnapshot.objects.create(
        job=job,
        attempt=1,
        configuration=c2,
        connection=connection,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=DAY,
        collected_at=NOW - HOUR,
        available_at=NOW - HOUR,
        provider_plant={"id": connection.provider_plant_id, "eic": connection.eic},
        normalization_policy="hour-start-istanbul-v1",
        content_sha256="a" * 64,
        complete=True,
        readings=[
            {
                "period_start": slot08.isoformat(),
                "period_end": (slot08 + HOUR).isoformat(),
                "total_mwh": 4.2,
                "reported": True,
            }
        ],
        raw_payload={"items": []},
    )

    history = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    row08 = _interval_by_start(history, slot08)
    assert row08["effective"] is None
    assert row08["provider_originals"] == []
    [native_day] = native_production_days(plant, DAY, DAY, NOW).days
    assert native_day.total_mwh is None
    assert all(slot.effective is None for slot in native_day.slots)
    comparison = production_comparison(
        plant,
        start_date=DAY,
        end_date=DAY,
    )
    assert all(h.actual_energy_mwh is None for h in comparison.days[0].hours)
    assert select_provider_measurements(c2, start, end, NOW) == ([], [])
    assert select_provider_measurements(
        c2, start, end, NOW, production_snapshot_ids=[snapshot.pk]
    ) == ([], [])


def test_fully_covered_daylight_dual_basis_day_total_excludes_other_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.solar import daylight_window
    from tests.support.plant_operations import set_plant_inverter

    plant: Plant
    system, plant = make_plant(monkeypatch)
    set_plant_inverter(plant, 100.0)
    c1 = plant.current_configuration
    assert c1 is not None
    zone = ZoneInfo(c1.timezone)
    day_start, day_end = local_day_bounds(DAY, zone.key)
    daylight = daylight_window(DAY, zone.key, c1.latitude, c1.longitude)
    hours = [
        day_start + offset * HOUR
        for offset in range(int((day_end - day_start) / HOUR))
        if any(
            day_start + offset * HOUR < finish and day_start + (offset + 1) * HOUR > begin
            for begin, finish in daylight.windows
        )
    ]
    assert len(hours) >= 3

    # Populate every daylight hour on net_export with 1.1 MWh.
    write(system, plant, [edit(hour_start, 1.1) for hour_start in hours])

    # Switch basis to ac_generation.
    plant = revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        PlantParameters(
            name=plant.name,
            production_start=declared_start(plant),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )

    # Incomplete daylight coverage on ac_generation returns total_mwh=None even though net_export
    # covers every daylight hour.
    write(system, plant, [edit(hour_start, 2.0) for hour_start in hours[:-1]])
    incomplete = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert incomplete["days"][0]["total_mwh"] is None
    missing_row = _interval_by_start(incomplete, hours[-1])
    assert missing_row["effective"] is None
    other_missing = missing_row["other_basis_observations"]
    assert isinstance(other_missing, list)
    assert [row["energy_mwh"] for row in other_missing] == [1.1]

    # Completing daylight on ac_generation produces the current-basis-only total (excluding 1.1).
    write(system, plant, [edit(hours[-1], 2.0)])
    complete = production_history(plant, start_date=DAY, end_date=DAY, native_intervals=True)
    assert complete["days"][0]["total_mwh"] == pytest.approx(2.0 * len(hours))
    for hour_start in hours:
        row = _interval_by_start(complete, hour_start)
        effective = row["effective"]
        assert isinstance(effective, dict)
        assert effective["energy_mwh"] == pytest.approx(2.0)
        other_rows = row["other_basis_observations"]
        assert isinstance(other_rows, list)
        assert [(obs["measurement_basis"], obs["energy_mwh"]) for obs in other_rows] == [
            (MeasurementBasis.NET_EXPORT, 1.1)
        ]


def test_net_export_preview_meter_selection_without_net_export_configurations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    system, plant = make_plant(monkeypatch)
    c1 = plant.current_configuration
    assert c1 is not None
    PlantConfiguration.objects.filter(pk=c1.pk).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    c1.refresh_from_db()
    start, end = local_day_bounds(DAY, c1.timezone)
    write(system, plant, [edit(start + 10 * HOUR, 2.5)])

    # Previewing a net_export switch before any net_export configuration exists skips provider
    # lookups and excludes ac_generation manual rows.
    rows, dropped = select_plant_meter(
        plant,
        start,
        end,
        NOW,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert (rows, dropped) == ([], 0)


_GUARD_REFERENCE = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
_GUARD_START = date(2026, 9, 1)
_GUARD_TODAY = date(2026, 12, 10)
_GUARD_TOMORROW = date(2026, 12, 11)
_GUARD_DAY = timedelta(days=1)
_GUARD_TICK = timedelta(seconds=5)
_GUARD_MODEL_FACTORS = {
    Model.ICON_GLOBAL.value: 1.00,
    Model.ECMWF_IFS025.value: 0.97,
    Model.ECMWF_AIFS025_SINGLE.value: 1.03,
    Model.GFS_GLOBAL.value: 0.95,
}


def _guard_solar_point(timestamp: datetime, model: str) -> tuple[float, float, float, float, float]:
    local_hour = (timestamp.astimezone(UTC).hour + 3) % 24 + 0.5
    if 6.0 < local_hour < 18.0:
        curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
        day_factor = 0.72 + 0.28 * ((timestamp.date().toordinal() % 7) / 6.0)
        factor = _GUARD_MODEL_FACTORS.get(model, 1.0)
        ghi = round(820.0 * curve * day_factor * factor, 2)
        dni = round(650.0 * curve * day_factor * factor, 2)
        dhi = round(170.0 * curve * (1.0 - 0.3 * day_factor), 2)
        temp = round(18.0 + 6.0 * curve, 2)
        return ghi, dni, dhi, temp, 3.0
    return 0.0, 0.0, 0.0, 14.0, 2.5


def _guard_solar_answer(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    model = params["models"]
    if "run" in params:
        first = datetime.fromisoformat(params["run"]).replace(tzinfo=UTC)
        hours = int(params["forecast_hours"])
    else:
        first = datetime.fromisoformat(params["start_hour"]).replace(tzinfo=UTC)
        hours = 24
    names = params["hourly"].split(",")
    times = [first + offset * HOUR for offset in range(hours)]
    samples = [_guard_solar_point(ts, model) for ts in times]
    by_var = {
        "shortwave_radiation": [s[0] for s in samples],
        "direct_normal_irradiance": [s[1] for s in samples],
        "diffuse_radiation": [s[2] for s in samples],
        "temperature_2m": [s[3] for s in samples],
        "wind_speed_10m": [s[4] for s in samples],
    }
    return httpx.Response(
        200,
        json={
            "latitude": float(params["latitude"]),
            "longitude": float(params["longitude"]),
            "elevation": 1000,
            "utc_offset_seconds": 0,
            "hourly_units": {
                "time": "iso8601",
                **{name: variable.unit for name, variable in zip(names, VARIABLES, strict=True)},
            },
            "hourly": {
                "time": [ts.replace(tzinfo=None).isoformat(timespec="minutes") for ts in times],
                **{
                    name: by_var.get(variable.value, [0.0] * hours)
                    for name, variable in zip(names, VARIABLES, strict=True)
                },
            },
        },
    )


def _seed_guard_tracker_with_net_export_history(
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> tuple[User, Tenant, Plant, PlantMethodFacts]:
    approved_at = _GUARD_REFERENCE - 4 * _GUARD_DAY
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    member = User.objects.create(username=f"guard-member-{label}")
    admin = User.objects.create(username=f"guard-admin-{label}", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=f"Guard Tenant {label}")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(member),
        tenant.pk,
        name=f"Guard Site {label}",
        latitude=39.0,
        longitude=35.0,
    )
    plant = create_plant(
        Member(member),
        tenant.pk,
        region.pk,
        PlantParameters(
            production_start=_GUARD_START,
            name=f"Guard Plant {label}",
            measurement_basis=MeasurementBasis.NET_EXPORT,
        ),
        Values(
            80,
            100,
            _GUARD_START,
            mounting_type=MountingType.TRACKING,
            inverter_capacity_mw=80.0,
        ),
    )
    approve_region(admin, region.pk, None, approved_at, verified_market_code=False)
    region.refresh_from_db()
    plant.refresh_from_db()
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=1000.0,
        latitude=region.latitude,
        longitude=region.longitude,
        history_from=_GUARD_START,
        recorded_at=approved_at,
        actor=admin,
        reason="Initial enrollment",
    )

    configuration = plant.current_configuration
    assert configuration is not None
    observations: list[ProductionObservation] = []
    day = _GUARD_START
    while day <= _GUARD_TODAY - _GUARD_DAY:
        day_start, day_end = local_day_bounds(day, configuration.timezone)
        hour = day_start
        while hour < day_end:
            local_hour = (hour.astimezone(UTC).hour + 3) % 24 + 0.5
            if 6.0 < local_hour < 18.0:
                curve = math.sin(math.pi * (local_hour - 6.0) / 12.0)
                day_factor = 0.72 + 0.28 * ((hour.date().toordinal() % 7) / 6.0)
                energy = round(min(80.0, 68.0 * curve * day_factor), 3)
            else:
                energy = 0.0
            observations.append(
                ProductionObservation(
                    plant=plant,
                    configuration=configuration,
                    measurement_basis=configuration.measurement_basis,
                    starts_at=hour,
                    ends_at=hour + HOUR,
                    energy_mwh=energy,
                    quality="valid",
                    source="manual",
                    is_current=True,
                    recorded_by=member,
                )
            )
            hour += HOUR
        day += _GUARD_DAY
    ProductionObservation.objects.bulk_create(observations, batch_size=2000)

    lat = coordinate_decimal(39.0)
    lon = coordinate_decimal(35.0)
    weather_rows: list[HostedRun] = []
    utc_day = _GUARD_START - _GUARD_DAY
    while utc_day <= _GUARD_TODAY - _GUARD_DAY:
        first_hour = datetime.combine(utc_day, time.min, UTC)
        for model in Model:
            samples = [
                _guard_solar_point(first_hour + offset * HOUR, model.value) for offset in range(24)
            ]
            digest = hashlib.sha256(
                f"{lat}:{lon}:{model.value}:fixed_24h:{first_hour.isoformat()}".encode()
            ).hexdigest()
            weather_rows.append(
                HostedRun(
                    model=model,
                    kind="fixed_24h",
                    run_time=None,
                    first_hour=first_hour,
                    hour_count=24,
                    latitude=lat,
                    longitude=lon,
                    mode="paid",
                    cell_latitude=float(lat),
                    cell_longitude=float(lon),
                    elevation_m=1000.0,
                    ghi=[s[0] for s in samples],
                    dni=[s[1] for s in samples],
                    dhi=[s[2] for s in samples],
                    temperature_2m=[s[3] for s in samples],
                    wind_speed_10m=[s[4] for s in samples],
                    request={},
                    fetched_at=_GUARD_REFERENCE - 2 * HOUR,
                    sha256=digest,
                )
            )
        utc_day += _GUARD_DAY
    seed_hosted_runs(weather_rows, ignore_conflicts=True, batch_size=500)
    return member, tenant, plant, facts


def test_earlier_basis_values_leave_the_plant_short_without_extra_point_requests(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    recorded_access(monkeypatch, settings)
    received: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return _guard_solar_answer(request)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        openmeteo_fetch,
        "open_client",
        lambda _=None, **hooks: open_client(transport=transport, **hooks),
    )

    member, tenant, plant, facts = _seed_guard_tracker_with_net_export_history(
        monkeypatch, "switched-basis"
    )
    switched_at = _GUARD_REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: switched_at)
    plant = revise_plant(
        Member(member),
        tenant.pk,
        plant.region_id,
        plant.pk,
        PlantParameters(
            production_start=_GUARD_START,
            name=plant.name,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    current = plant.current_configuration
    assert current is not None
    assert current.measurement_basis == MeasurementBasis.AC_GENERATION
    assert current.created_at <= _GUARD_REFERENCE

    now = _GUARD_REFERENCE + _GUARD_TICK
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    dict(phases(actors, now))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=_GUARD_REFERENCE)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    while job.status == SlotStatus.RETRY:
        now = job.available_at + _GUARD_TICK
        deliver_method_issue(job.pk)
        job.refresh_from_db()

    assert len(received) == 4
    assert job.status == SlotStatus.SUCCEEDED
    rows = list(
        MethodIssue.objects.filter(plant=plant, slot_at=_GUARD_REFERENCE).order_by("target_date")
    )
    assert len(rows) == 3
    assert all(row.status == MethodIssueStatus.SHORT_METER_HISTORY for row in rows)

    capacity = latest_capacity(plant.pk, as_of=_GUARD_REFERENCE)
    assert capacity is not None
    site_ac = WeatherSite(
        undated_plant_facts(plant.region.latitude, plant.region.longitude, current.timezone, facts),
        facts,
        capacity,
        _GUARD_REFERENCE,
        Mode.PAID,
        MeasurementBasis.AC_GENERATION,
    )
    prepared = prepare(site_ac, _GUARD_REFERENCE, {}, target_days=(_GUARD_TOMORROW,))
    assert prepared.inputs.meter == ()


def test_history_refusal_respects_explicit_site_measurement_basis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts import issue as forecast_issue
    from pyracast.method_forecasts.inputs import history_refusal

    _, _, plant, facts = _seed_guard_tracker_with_net_export_history(monkeypatch, "explicit-basis")
    current = plant.current_configuration
    assert current is not None
    assert current.measurement_basis == MeasurementBasis.NET_EXPORT
    capacity = latest_capacity(plant.pk, as_of=_GUARD_REFERENCE)
    assert capacity is not None
    plant_facts = undated_plant_facts(
        plant.region.latitude, plant.region.longitude, current.timezone, facts
    )
    site_net = WeatherSite(
        plant_facts,
        facts,
        capacity,
        _GUARD_REFERENCE,
        Mode.PAID,
        MeasurementBasis.NET_EXPORT,
    )
    site_ac = WeatherSite(
        plant_facts,
        facts,
        capacity,
        _GUARD_REFERENCE,
        Mode.PAID,
        MeasurementBasis.AC_GENERATION,
    )

    assert (
        history_refusal(
            site_net, (_GUARD_TOMORROW,), forecast_issue.HISTORY_THRESHOLDS, as_of=_GUARD_REFERENCE
        )
        is None
    )
    refusals = history_refusal(
        site_ac, (_GUARD_TOMORROW,), forecast_issue.HISTORY_THRESHOLDS, as_of=_GUARD_REFERENCE
    )
    assert refusals is not None
    assert set(refusals) == {_GUARD_TOMORROW}
    assert set(refusals[_GUARD_TOMORROW].member_meter_counts) == {(0, 0)}


def test_basis_switch_does_not_withhold_point_weather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from tests.support.method_issues import weather_transport
    from tests.support.morning import weather

    recorded_access(monkeypatch, settings)
    member, tenant, plant, _ = _seed_guard_tracker_with_net_export_history(
        monkeypatch, "switch-weather"
    )
    now = _GUARD_REFERENCE - HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    revise_plant(
        Member(member),
        tenant.pk,
        plant.region_id,
        plant.pk,
        PlantParameters(
            production_start=_GUARD_START,
            name=plant.name,
            measurement_basis=MeasurementBasis.AC_GENERATION,
        ),
    )
    received = weather_transport(monkeypatch, weather)
    for minutes in (0, 5, 10, 15, 45):
        now = _GUARD_REFERENCE + timedelta(minutes=minutes) + _GUARD_TICK
        actors = register_actors(StubBroker())
        assert not dict(phases(actors, now))["method"]().error
        deliver_method_issue(MethodSlotJob.objects.get(plant=plant, slot_at=_GUARD_REFERENCE).pk)
        assert len(received) == 4
    assert {r.url.params["models"] for r in received} == set(Model)
    assert (
        list(MethodIssue.objects.filter(plant=plant).values_list("status", flat=True))
        == [MethodIssueStatus.SHORT_METER_HISTORY] * 3
    )


@pytest.mark.parametrize("basis", [MeasurementBasis.NET_EXPORT, MeasurementBasis.AC_GENERATION])
def test_renumbering_and_a_code_switch_keep_the_entries_below(
    monkeypatch: pytest.MonkeyPatch, basis: MeasurementBasis
) -> None:
    from pyracast.plants.observations import select_manual_observations
    from pyracast.plants.production_changes import preview_production_changes
    from tests.support.meter_periods import OTHER_CODE, Meter, attach

    system, original = make_plant(monkeypatch)
    plant: Plant = original
    if basis == MeasurementBasis.AC_GENERATION:
        plant = revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                name=plant.name, production_start=declared_start(plant), measurement_basis=basis
            ),
        )
    start = NOW - 3 * HOUR
    floor = NOW
    write(system, plant, [edit(start, 1), edit(start + HOUR, 1)])
    unbound = plant.current_configuration
    assert unbound is not None
    attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    plant.refresh_from_db()
    write(system, plant, [edit(start, 2)])
    for meter in (Meter(12, 21), Meter(12, 22)):
        attach(monkeypatch, plant, system.admin, NOW, meter)
        plant.refresh_from_db()
        cfg = plant.current_configuration
        assert cfg is not None
        assert cfg.code_run == 1
        selected, _ = select_measurements(cfg, start, floor, NOW)
        hours, dropped = select_plant_meter(plant, start, floor, NOW)
        for rows in (selected, hours):
            assert [(row.starts_at, row.energy_mwh) for row in rows] == [
                (start, 2),
                (start + HOUR, 1),
            ]
        assert dropped == 0
        day = start.astimezone(ZoneInfo(cfg.timezone)).date()
        history = production_history(plant, start_date=day, end_date=day, native_intervals=True)
        outcome = _interval_by_start(history, start)["revert_effective"]
        assert isinstance(outcome, dict)
        assert [row["energy_mwh"] for row in outcome["intervals"]] == [1]
    attach(monkeypatch, plant, system.admin, floor, Meter(13, code=OTHER_CODE))
    plant.refresh_from_db()
    current = plant.current_configuration
    assert current is not None
    assert current.code_run == 4
    later = floor + HOUR
    monkeypatch.setattr(timezone, "now", lambda: later)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=unbound,
        code_run=0,
        measurement_basis=basis,
        starts_at=floor - HALF,
        ends_at=floor + HALF,
        energy_mwh=1,
        source="meter",
        recorded_by=system.member,
    )
    kept = [(start, 2), (start + HOUR, 1), (floor - HALF, 1)]
    selected, _ = select_measurements(current, start, later, later)
    assert [(row.starts_at, row.energy_mwh) for row in selected] == kept
    hours, dropped = select_plant_meter(plant, start, later, later)
    assert ([(row.starts_at, row.energy_mwh) for row in hours], dropped) == (kept[:2], 1)
    assert [
        (row.starts_at, float(row.energy_mwh))
        for row in select_manual_observations(plant.pk, basis, later)
    ] == kept
    saved = write(system, plant, [edit(start, 3)])
    preview = preview_production_changes(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        configuration_id=current.pk,
        unit="MWh",
        changes=[edit(start, revision_id=saved["ids"][0], action="revert")],
    )
    below = preview["changes"][0]["revert_effective"]["intervals"]
    assert [(row["energy_mwh"], row["source_kind"]) for row in below] == [(2, "earlier_entered")]
    history = production_history(plant, start_date=day, end_date=day, native_intervals=True)
    assert (
        _interval_by_start(history, start)["revert_effective"]
        == preview["changes"][0]["revert_effective"]
    )


def test_morning_preflight_keeps_yesterdays_complete_meter_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.production_changes import provider

    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    config = plant.current_configuration
    assert config is not None
    pair = (config, provider(system, plant))
    day = SLOT.date() - timedelta(days=1)
    acquisition(pair, day=day, complete=True)
    acquisition(pair, day=day, minute=1, values=["0"])
    site = WeatherSite(
        PlantFacts(Site(39, 35, 1000), config.timezone, (), ()),
        facts,
        capacity_of(plant),
        SLOT,
        Mode.PAID,
        config.measurement_basis,
    )
    assert meter_day_complete(site)
