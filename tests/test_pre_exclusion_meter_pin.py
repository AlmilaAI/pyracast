import json
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from typing import Any
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.core.management import call_command

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasSnapshot,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
)
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.capacity import Row
from pyracast.plants.measurements import LEGACY_MEASUREMENT_POLICY
from pyracast.plants.models import (
    ForecastUpdateState,
    MeasurementBasis,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
    PlantConfiguration,
    ProductionObservation,
)
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    READ_AT,
    ReplayPlant,
    history_hours,
    replay_plant,
    rewrite,
    without,
    without_reconcile_time_budget,
)
from tests.support.method_issues import HISTORY_FROM, LIVE_SLOT, TRACKING_ARRAYS
from tests.support.provisional_measurements import acquisition

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _run_replay_json(rp: ReplayPlant, day: date, records_known_at: datetime) -> dict[str, Any]:
    out = StringIO()
    call_command(
        "replay_forecast_method",
        *rp.arguments(day, day, "--records-known-at", records_known_at.isoformat(), "--json"),
        stdout=out,
    )
    return dict(json.loads(out.getvalue()))


def _create_published_meter(
    rp: ReplayPlant, day: date, acquired_at: datetime, *, value: str = "20"
) -> EpiasSnapshot:
    day_start, day_end = local_day_bounds(day, ZONE)
    readings = [
        {
            "provider_timestamp": (day_start + idx * HOUR).isoformat(),
            "period_start": (day_start + idx * HOUR).isoformat(),
            "period_end": (day_start + (idx + 1) * HOUR).isoformat(),
            "total_mwh": value,
            "sun_mwh": value,
        }
        for idx in range(24)
    ]
    digest = uuid4().hex + uuid4().hex
    edition = MeterEdition.objects.create(
        provider="epias",
        product="realtime_generation",
        market_zone="TR",
        provider_identifier="2",
        normalization_contract="epias_v1",
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        wire_start_day=day,
        wire_end_day=day,
        edition_key=f"content:{digest}",
        content_sha256=digest,
        readings=readings,
        raw_items=[],
        expected_hours=24,
        reported_hours=24,
        period_complete=True,
        day_completeness={day.isoformat(): {"complete": True, "reported_hours": 24}},
        first_acquired_at=acquired_at,
    )
    req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        provider="epias",
        product="realtime_generation",
        market_zone="TR",
        provider_identifier="2",
        normalization_contract="epias_v1",
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        wire_start_day=day,
        wire_end_day=day,
        endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
        requested_at=acquired_at,
    )
    receipt = MeterReceipt.objects.create(
        request=req,
        outcome=MeterReceiptOutcome.ADMITTED,
        acquired_at=acquired_at,
        recorded_at=acquired_at,
        http_status=200,
        edition=edition,
    )
    pub = MeterPublication.objects.create(
        edition=edition, receipt=receipt, available_at=acquired_at
    )
    return acquisition(
        (rp.configuration, rp.connection),
        "realtime_generation",
        day=day,
        values=[value] * 24,
        collected_at=acquired_at,
        available_at=acquired_at,
        meter_publication=pub,
    )


def test_net_export_issue_without_publications_restores_cancelled_full_stop_hours(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=LIVE_SLOT - timedelta(hours=2)
        )
    stop_day = HISTORY_DAYS[-1]
    start, end = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(start, end, recorded_at=LIVE_SLOT - timedelta(hours=1))
    rp.morning(LIVE_SLOT)
    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )

    # Cancel the 24h full stop afterwards so training hours MUST be restored.
    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)

    calls_before = len(rp.issued_calls)
    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    assert report["replay_check"]["equal"] == 1
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"
    arm_a, arm_b = rp.issued_calls[calls_before], rp.issued_calls[calls_before + 1]
    assert history_hours(arm_a, stop_day) == set()
    assert len(history_hours(arm_b, stop_day)) == 24


def test_net_export_issue_with_publications_restores_cancelled_full_stop_hours(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    acquired_at = LIVE_SLOT - timedelta(hours=2)
    for day in HISTORY_DAYS:
        _create_published_meter(rp, day, acquired_at, value="20")
    stop_day = HISTORY_DAYS[-1]
    start, end = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(start, end, recorded_at=LIVE_SLOT - timedelta(hours=1))
    rp.morning(LIVE_SLOT)
    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )

    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)

    calls_before = len(rp.issued_calls)
    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    assert report["replay_check"]["equal"] == 1
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"
    arm_a, arm_b = rp.issued_calls[calls_before], rp.issued_calls[calls_before + 1]
    assert history_hours(arm_a, stop_day) == set()
    assert len(history_hours(arm_b, stop_day)) == 24


def test_ac_generation_issue_restores_cancelled_full_stop_hours_under_cutoff(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    PlantConfiguration.objects.filter(pk=rp.configuration.pk).update(
        measurement_basis=MeasurementBasis.AC_GENERATION
    )
    rp.configuration.refresh_from_db()
    rp.capacity(
        (
            Row(1, HISTORY_FROM, None, 92, inverter_capacity_mw=75, arrays=TRACKING_ARRAYS),
            Row(2, date(2026, 11, 30), None, 100, inverter_capacity_mw=80, arrays=TRACKING_ARRAYS),
        ),
        LIVE_SLOT - timedelta(days=5),
    )
    for day in HISTORY_DAYS:
        day_start, _ = local_day_bounds(day, rp.system.region.timezone)
        for hour in range(24):
            ProductionObservation.objects.create(
                plant=rp.plant,
                configuration=rp.configuration,
                measurement_basis=MeasurementBasis.AC_GENERATION,
                starts_at=day_start + timedelta(hours=hour),
                ends_at=day_start + timedelta(hours=hour + 1),
                energy_mwh=20,
                quality="valid",
                source="manual",
                recorded_by=rp.system.member,
            )
    stop_day = HISTORY_DAYS[-1]
    start, end = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(start, end, recorded_at=LIVE_SLOT - timedelta(hours=1))
    rp.morning(LIVE_SLOT)
    rp.at(READ_AT)
    day_start, _ = local_day_bounds(FIRST, rp.system.region.timezone)
    for hour in range(24):
        ProductionObservation.objects.create(
            plant=rp.plant,
            configuration=rp.configuration,
            measurement_basis=MeasurementBasis.AC_GENERATION,
            starts_at=day_start + timedelta(hours=hour),
            ends_at=day_start + timedelta(hours=hour + 1),
            energy_mwh=20,
            quality="valid",
            source="manual",
            recorded_by=rp.system.member,
        )

    cancel_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, cancel_at)
    rp.at(READ_AT)

    calls_before = len(rp.issued_calls)
    report = _run_replay_json(rp, FIRST, cancel_at + timedelta(minutes=1))
    assert report["replay_check"]["equal"] == 1
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"
    arm_a, arm_b = rp.issued_calls[calls_before], rp.issued_calls[calls_before + 1]
    assert history_hours(arm_a, stop_day) == set()
    assert len(history_hours(arm_b, stop_day)) == 24


@pytest.mark.parametrize("legacy_mode", ["missing_stopped_snapshot", "legacy_policy"])
def test_incomplete_pin_uses_union_fallback_and_keeps_current_capacity_in_replay_and_worker(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    legacy_mode: str,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    snaps: dict[date, EpiasSnapshot] = {}
    for day in HISTORY_DAYS:
        snaps[day] = rp.meters(
            day, kind="realtime_generation", value="20", collected_at=LIVE_SLOT - timedelta(hours=2)
        )
    stop_day = HISTORY_DAYS[-1]
    start, end = local_day_bounds(stop_day, rp.system.region.timezone)
    stop = rp.outage(start, end, recorded_at=LIVE_SLOT - timedelta(hours=1))
    rp.morning(LIVE_SLOT)

    # Emulate an incomplete legacy pin: either missing stopped-day snapshot or old policy.
    stopped_snap_id = snaps[stop_day].pk
    for row in list(MethodIssue.objects.filter(plant=rp.plant)):
        updated = dict(row.inputs)
        if legacy_mode == "missing_stopped_snapshot":
            updated.pop("pre_exclusion_snapshot_ids", None)
            updated["meter_snapshot_ids"] = [
                sid for sid in updated["meter_snapshot_ids"] if sid != stopped_snap_id
            ]
        else:
            updated["measurement_selection_policy"] = LEGACY_MEASUREMENT_POLICY
        rewrite(row, inputs=updated)

    rp.meters(
        FIRST, kind="settlement_injection", value="20", collected_at=READ_AT - timedelta(hours=2)
    )

    # Cancel the original stop AND record a simultaneous valid partial-capacity loss covering FIRST.
    edit_at = LIVE_SLOT + timedelta(hours=3)
    rp.cancel(stop, edit_at)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(
        today_start,
        None,
        recorded_at=edit_at + timedelta(minutes=1),
        effect="reduced_capacity",
        panels_mw=60.0,
    )
    records_at = edit_at + timedelta(minutes=2)

    # 1. Laboratory replay_forecast_method: original arm reproduces (equal == 1), counterfactual
    # succeeds via union fallback (original stopped day stays excluded, current 60 MW applies).
    rp.at(READ_AT)
    calls_before = len(rp.issued_calls)
    report = _run_replay_json(rp, FIRST, records_at)
    assert report["replay_check"]["equal"] == 1
    [day_report] = report["days"]
    assert day_report["b"]["status"] == "issued"
    arm_a, arm_b = rp.issued_calls[calls_before], rp.issued_calls[calls_before + 1]
    assert history_hours(arm_a, stop_day) == set()
    assert history_hours(arm_b, stop_day) == set()
    target_b_fact = next(f for f in reversed(arm_b.plant.facts_by_date) if f.first_day <= FIRST)
    assert target_b_fact.dc_mw == pytest.approx(60.0)

    # 2. Forecast-update worker applies the SAME union fallback rule: commits a version (never
    # REFUSED), keeps the original stopped day excluded, and applies the 60 MW partial loss.
    sweep_at = records_at + timedelta(minutes=1)
    rp.at(sweep_at)
    reconcile_forecast_updates(sweep_at)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    worker_calls_before = len(rp.issued_calls)
    deliver_forecast_update(state.pk, bypass_admission=True)

    assert not ForecastUpdateState.objects.filter(pk=state.pk).exists()
    assert not MethodIssueRefusal.objects.filter(plant=rp.plant).exists()
    issue = rp.issue_on(FIRST)
    assert MethodIssueVersion.objects.filter(issue=issue).count() == 1
    worker_call = rp.issued_calls[worker_calls_before]
    assert history_hours(worker_call, stop_day) == set()
    worker_fact = next(f for f in reversed(worker_call.plant.facts_by_date) if f.first_day <= FIRST)
    assert worker_fact.dc_mw == pytest.approx(60.0)
    assert len(history_hours(worker_call, HISTORY_DAYS[0])) == 24
    assert len(history_hours(worker_call, HISTORY_DAYS[1])) == 24


@pytest.mark.parametrize(
    ("withdrawals", "with_snapshot"),
    [("missing", True), ("empty", True), ("pinned", True), ("missing", False), ("empty", False)],
)
def test_replay_keeps_recorded_withdrawal_presence(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, withdrawals: str, with_snapshot: bool
) -> None:
    from pyracast.metering.periods import withdraw_meter_edition
    from pyracast.method_forecasts.inputs import recorded_inputs_match
    from tests.support.forecast_replay import prepare_recorded_issue

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    pins: list[int] = []
    if with_snapshot:
        snap = _create_published_meter(rp, HISTORY_DAYS[0], LIVE_SLOT - 2 * HOUR)
        if withdrawals == "pinned":
            edition = MeterEdition.objects.get()
            notice = withdraw_meter_edition(
                rp.system.admin.pk,
                edition_id=edition.pk,
                expected_content_sha256=edition.content_sha256,
                starts_at=edition.period_start,
                ends_at=edition.period_start + HOUR,
                notice_reference="confirmed",
                notice_sha256="1" * 64,
                reason="Cancelled",
                now=LIVE_SLOT - HOUR,
            )
            pins.append(notice.pk)
    rp.morning()
    row = rp.issue_on(FIRST)
    assert row.inputs["meter_snapshot_ids"] == ([snap.pk] if with_snapshot else [])
    if withdrawals == "missing":
        row.inputs.pop("meter_withdrawal_ids", None)
    else:
        row.inputs["meter_withdrawal_ids"] = pins
    replay = prepare_recorded_issue(row)
    assert ("meter_withdrawal_ids" in replay.manifest) == (withdrawals != "missing")
    assert replay.manifest.get("meter_withdrawal_ids") == row.inputs.get("meter_withdrawal_ids")
    assert recorded_inputs_match(row, replay)


@pytest.mark.parametrize("change", ["cancel", "shorten", "reclassify", "empty"])
def test_worker_restores_only_original_unpublished_hours(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, change: str
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.incidents.operations import save_incident
    from tests.support.forecast_replay import prepare_recorded_issue

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    day = HISTORY_DAYS[-1]
    start, end = local_day_bounds(day, ZONE)
    if change != "empty":
        snapshot = rp.meters(day, kind="realtime_generation", collected_at=LIVE_SLOT - 2 * HOUR)
    stop = rp.outage(start, end, recorded_at=LIVE_SLOT - HOUR)
    rp.morning()
    row = rp.issue_on(FIRST)
    assert row.inputs["meter_snapshot_ids"] == []
    assert "meter_withdrawal_ids" not in row.inputs
    if change == "empty":
        assert "pre_exclusion_snapshot_ids" not in row.inputs
        rp.meters(day, kind="realtime_generation", collected_at=LIVE_SLOT + HOUR)
    else:
        assert row.inputs["pre_exclusion_snapshot_ids"] == [snapshot.pk]
    # Exercise the worker with an issue from before refresh data was recorded.
    row = rewrite(row, inputs=without(row.inputs, "meter_state", "weather_arrived_at", "daylight"))
    replay = prepare_recorded_issue(row)
    assert replay.recorded is not None
    assert replay.recorded.version == row.version
    assert {
        **replay.manifest,
        "target_runs": replay.target_runs[FIRST.isoformat()],
        "calculation": replay.recorded.record(FIRST),
    } == row.inputs
    assert not history_hours(replay.inputs, day)
    now = LIVE_SLOT + 2 * HOUR
    rp.at(now)
    if change in {"empty", "cancel"}:
        rp.cancel(stop, now)
    else:
        save_incident(
            Member(rp.system.member),
            rp.system.tenant.pk,
            rp.system.region.pk,
            rp.plant.pk,
            incident_id=stop.pk,
            expected_revision=stop.revision,
            kind=stop.kind,
            title=stop.title,
            notes="",
            starts_at=start,
            ends_at=start + 12 * HOUR if change == "shorten" else end,
            effect="plant_stopped" if change == "shorten" else "unknown",
            stations_out=[],
            available_dc_mw=None,
        )
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=row).count() == 1
    first = {"shorten": 12, "empty": 24}.get(change, 0)
    assert history_hours(rp.issued_calls[-1], day) == {start + h * HOUR for h in range(first, 24)}
