import threading
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, timedelta
from itertools import chain, repeat
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from pyracast.forecast_method.contract import (
    DayDiagnostics,
    DayForecast,
    HourForecast,
    Member,
    MethodInput,
    MethodOutput,
)
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import forecast_update_reconcile as reconcile_mod
from pyracast.method_forecasts import forecast_update_runtime as runtime_mod
from pyracast.method_forecasts import issue as issue_mod
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.forecast_update_reconcile import (
    overdue_forecast_update_region_ids,
    reconcile_forecast_updates,
)
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import (
    CallKey,
    PlantAssessment,
    assess_plant_calls,
)
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.models import (
    ForecastUpdateState,
    IssueVersionReason,
    MethodIssue,
    MethodIssueVersion,
    Plant,
)
from tests.support.forecast_replay import (
    FIRST,
    HOUR,
    ReplayPlant,
    replay_plant,
    rewrite,
    without_reconcile_time_budget,
)
from tests.support.method_issues import (
    LIVE_SLOT,
    VERSION,
    count_stations,
    pending_slot,
    sample_stages,
)

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))
ZONE = "Europe/Istanbul"

pytestmark = pytest.mark.django_db(transaction=True)


def _dc_scaled_method(inputs: MethodInput) -> MethodOutput:
    days: list[DayForecast] = []
    for day in inputs.target_days:
        start, end = local_day_bounds(day, inputs.plant.timezone)
        fact = next(f for f in reversed(inputs.plant.facts_by_date) if f.first_day <= day)
        power = min(fact.dc_mw * 0.5, fact.export_limit_mw)
        count = (end - start) // HOUR
        used = (Member.ICON_GLOBAL, Member.GFS)
        hours = tuple(
            HourForecast(start + idx * HOUR, power if 9 <= idx < 15 else 0.0, "blend")
            for idx in range(count)
        )
        diagnostics = DayDiagnostics(dict.fromkeys(used, 1.0), dict.fromkeys(used), 420, 400, 30)
        days.append(
            DayForecast(day, "issued", used, hours, diagnostics, stages=sample_stages(len(hours)))
        )
    return MethodOutput(VERSION, tuple(days))


def _seed_plant(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    label: str = "",
    seed_weather: bool = True,
) -> ReplayPlant:
    rp = replay_plant(monkeypatch, settings, label=label)
    rp.issue_with(_dc_scaled_method)
    count_stations(rp.plant, rp.system.admin, LIVE_SLOT - timedelta(days=5), count=10)
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    if seed_weather:
        rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - timedelta(hours=1))
        rp.named_runs(
            FIRST + timedelta(days=1),
            (Member.ICON_GLOBAL, Member.GFS),
            LIVE_SLOT - timedelta(hours=1),
        )
    return rp


def _populate_history(rp: ReplayPlant, *, extra_days: int, versions_per_issue: int) -> None:
    template = rp.issue_on(FIRST)
    extra_issues: list[MethodIssue] = []
    for offset in range(1, extra_days + 1):
        day = LIVE_SLOT.date() - timedelta(days=offset)
        slot = LIVE_SLOT - timedelta(days=offset + 1)
        extra_issues.append(
            MethodIssue(
                plant=rp.plant,
                configuration=template.configuration,
                capacity=template.capacity,
                facts=template.facts,
                version=template.version,
                slot_at=slot,
                reference_at=slot,
                target_date=day,
                cutoff_at=slot + timedelta(hours=6),
                issued_at=slot,
                mode="paid",
                origin=template.origin,
                status=template.status,
                inputs={**template.inputs, "target_days": [day.isoformat()]},
                diagnostics=template.diagnostics,
                payloads=template.payloads,
                outage_scenarios=template.outage_scenarios,
                steps=template.steps,
                stages=template.stages,
            )
        )
    created = MethodIssue.objects.bulk_create(extra_issues)
    extra_versions: list[MethodIssueVersion] = []
    for row in created:
        for v_num in range(1, versions_per_issue + 1):
            extra_versions.append(
                MethodIssueVersion(
                    issue=row,
                    plant=rp.plant,
                    capacity=row.capacity,
                    version_number=v_num,
                    call_fingerprint=f"{row.pk:032x}{v_num:032x}",
                    day_fingerprint=f"{v_num:032x}{row.pk:032x}",
                    incident_revision_ids=[],
                    reason=IssueVersionReason.OUTAGE_RECORD,
                    calculated_at=row.issued_at + timedelta(minutes=v_num),
                    committed_at=row.issued_at + timedelta(minutes=v_num),
                    inputs=row.inputs,
                    diagnostics=row.diagnostics,
                    payloads=row.payloads,
                    steps=row.steps,
                    stages=row.stages,
                )
            )
    if extra_versions:
        MethodIssueVersion.objects.bulk_create(extra_versions)


def _selects_blob_columns(sql_text: str) -> bool:
    if not sql_text.lstrip().upper().startswith("SELECT "):
        return False
    select_part = sql_text.split(" FROM ", 1)[0]
    return any(
        col in select_part
        for col in (
            '"payloads"',
            '"outage_scenarios"',
            '"steps"',
            '"stages"',
            '"diagnostics"',
        )
    )


def test_worker_delivery_verifies_only_claimed_call_and_skips_blobs_on_long_history(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    t1 = LIVE_SLOT + timedelta(hours=1)
    sweep_at = t1 + timedelta(minutes=1)

    rp_short = _seed_plant(monkeypatch, settings, label="short_hist", seed_weather=True)
    rp_short.morning(LIVE_SLOT)
    rp_short.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp_short.at(sweep_at)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(sweep_at)
    st_short = ForecastUpdateState.objects.get(plant=rp_short.plant, call_scope="ahead")

    rp_long = _seed_plant(monkeypatch, settings, label="long_hist", seed_weather=False)
    rp_long.morning(LIVE_SLOT)
    _populate_history(rp_long, extra_days=60, versions_per_issue=2)
    rp_long.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp_long.at(sweep_at)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(sweep_at)
    st_long = ForecastUpdateState.objects.get(plant=rp_long.plant, call_scope="ahead")

    with CaptureQueriesContext(connection) as short_queries:
        deliver_forecast_update(st_short.pk, bypass_admission=True)

    with CaptureQueriesContext(connection) as long_queries:
        deliver_forecast_update(st_long.pk, bypass_admission=True)

    # Worker queries must not scale with historical issue count or load JSON forecast blobs.
    assert len(long_queries) == len(short_queries)
    for query in long_queries:
        sql_text = query["sql"]
        assert not _selects_blob_columns(sql_text), f"Blob column loaded: {sql_text}"
        if 'FROM "plants_methodissue"' in sql_text and sql_text.lstrip().upper().startswith(
            "SELECT "
        ):
            assert '"reference_at"' in sql_text, f"Unscoped MethodIssue scan: {sql_text}"
            assert '"slot_at"' in sql_text, f"Unscoped MethodIssue scan: {sql_text}"

    # Queries executed while holding the plant lock during conditional publish stay O(1).
    lock_indices = [
        idx
        for idx, query in enumerate(long_queries)
        if 'FROM "plants_plant"' in query["sql"] and "FOR UPDATE" in query["sql"]
    ]
    assert len(lock_indices) == 1
    queries_after_lock = [q["sql"] for q in long_queries.captured_queries[lock_indices[0] :]]
    assert len(queries_after_lock) <= 20
    assert not any(
        'FROM "plants_methodissue"' in s and '"reference_at"' not in s for s in queries_after_lock
    )
    issued = rp_long.issue_on(FIRST)
    updated = MethodIssueVersion.objects.get(issue=issued)
    assert updated.diagnostics["correction_withheld"] == issued.diagnostics["correction_withheld"]


@pytest.mark.parametrize("original_dual", [False, True])
def test_changed_layout_updates_the_permanent_withholding_reason(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, *, original_dual: bool
) -> None:
    from dataclasses import replace

    from pyracast.plants.capacity import assumed_array_for_mounting
    from tests.support.method_issues import FACTS

    rp = _seed_plant(monkeypatch, settings)
    dual = (assumed_array_for_mounting("dual_axis"),)
    mixed = (replace(FACTS[0], arrays=dual), FACTS[1])
    if original_dual:
        rp.capacity(mixed, LIVE_SLOT - HOUR)
    rp.morning(LIVE_SLOT)
    change = LIVE_SLOT + HOUR
    rp.at(change)
    rp.capacity(FACTS if original_dual else mixed, change)
    start, _ = local_day_bounds(FIRST, ZONE)
    rp.outage(
        start,
        start + timedelta(days=2),
        recorded_at=change,
        effect="reduced_capacity",
        panels_mw=60,
    )
    now = change + timedelta(minutes=1)
    rp.at(now)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    deliver_forecast_update(state.pk, bypass_admission=True)

    first = MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST))
    second = MethodIssueVersion.objects.get(issue=rp.issue_on(FIRST + timedelta(days=1)))
    assert first.diagnostics["correction_withheld"] == (
        "no_correction_served" if original_dual else "dual_axis"
    )
    assert first.inputs["calculation"] == {"corrected": False}
    assert "centre_runs" not in first.inputs
    assert second.diagnostics["correction_withheld"] == "no_correction_served"
    assert set(first.payloads) == set(second.payloads) == {"15", "60"}


def test_missing_reason_retries_without_fetching_the_whole_diagnostics(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning(LIVE_SLOT)
    row = rp.issue_on(FIRST)
    diagnostics = dict(row.diagnostics)
    del diagnostics["correction_withheld"]
    rewrite(row, diagnostics=diagnostics)
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp.outage(start, None, recorded_at=LIVE_SLOT + HOUR, effect="reduced_capacity", panels_mw=60)
    now = LIVE_SLOT + HOUR + timedelta(minutes=1)
    rp.at(now)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    with CaptureQueriesContext(connection) as queries:
        deliver_forecast_update(state.pk, bypass_admission=True)
    state.refresh_from_db()
    assert (state.status, state.last_error) == ("retry", "KeyError")
    assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    assert not any(_selects_blob_columns(query["sql"]) for query in queries)


def test_incident_impact_projects_only_required_columns_without_loading_blobs(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = _seed_plant(monkeypatch, settings, label="impact_proj", seed_weather=True)
    rp.morning(LIVE_SLOT)
    _populate_history(rp, extra_days=40, versions_per_issue=1)

    loss_start, loss_end = local_day_bounds(FIRST, ZONE)
    read_at = LIVE_SLOT + timedelta(hours=2)
    rp.at(read_at)
    proposed = PlantIncident(
        plant=rp.plant,
        declared_configuration_id=rp.configuration.pk,
        kind="other",
        title="Projected impact test",
        notes="",
        starts_at=loss_start,
        ends_at=loss_end,
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=60.0,
    )
    with CaptureQueriesContext(connection) as queries:
        impact = incident_impact_for_write(rp.plant, proposed, read_at)

    assert impact.changed_days == 1
    issue_selects = [
        q["sql"]
        for q in queries
        if 'FROM "plants_methodissue"' in q["sql"]
        and q["sql"].lstrip().upper().startswith("SELECT ")
    ]
    assert len(issue_selects) == 1
    select_part = issue_selects[0].split(" FROM ", 1)[0]
    assert not _selects_blob_columns(issue_selects[0])
    assert '"plants_methodissue"."inputs",' not in select_part
    assert not select_part.rstrip().endswith('"plants_methodissue"."inputs"')


def test_morning_publication_runs_concurrently_during_update_fit_and_sweep_assessment(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    day0_start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    rp = _seed_plant(monkeypatch, settings, label="concurrent_morning", seed_weather=True)
    slot_prev = LIVE_SLOT - timedelta(days=1)
    rp.named_runs(
        LIVE_SLOT.date(),
        (Member.ICON_GLOBAL, Member.GFS),
        slot_prev - timedelta(hours=1),
    )
    rp.morning(slot_prev)
    rp.morning(LIVE_SLOT)
    _populate_history(rp, extra_days=20, versions_per_issue=1)

    t1 = LIVE_SLOT + timedelta(hours=1)
    rp.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    sweep_at = t1 + timedelta(minutes=1)
    rp.at(sweep_at)

    # Part A: morning slot 1 publication does NOT wait while sweep assessment runs.
    next_slot = LIVE_SLOT + timedelta(days=1)
    rp.named_runs(
        FIRST + timedelta(days=2),
        (Member.ICON_GLOBAL, Member.GFS),
        next_slot - timedelta(hours=1),
    )
    slot1_job = pending_slot(rp.plant, next_slot)

    assess_entered = threading.Event()
    release_assess = threading.Event()

    assess_released: list[bool] = []

    def paused_assess(
        plant: Plant,
        now: datetime,
        *,
        today_date: date | None = None,
        target_dates: Iterable[date] | None = None,
        call_keys: Sequence[CallKey] | None = None,
        checkpoint: Callable[[], object] | None = None,
    ) -> PlantAssessment:
        result = assess_plant_calls(
            plant,
            now,
            today_date=today_date,
            target_dates=target_dates,
            call_keys=call_keys,
            checkpoint=checkpoint,
        )
        assess_entered.set()
        assess_released.append(release_assess.wait(timeout=10))
        return result

    sweep_errors: list[Exception] = []

    def run_sweep() -> None:
        try:
            reconcile_forecast_updates(sweep_at)
        except Exception as exc:
            sweep_errors.append(exc)
        finally:
            connections.close_all()

    with without_reconcile_time_budget(), monkeypatch.context() as mp:
        mp.setattr(reconcile_mod, "assess_plant_calls", paused_assess)
        sweep_thread = threading.Thread(target=run_sweep)
        sweep_thread.start()
        try:
            assert assess_entered.wait(timeout=10), "Timed out waiting for sweep assessment entry"

            # Morning publication runs to completion on another connection while assessment pauses.
            rp.at(next_slot)
            deliver_method_issue(slot1_job.pk)
            assert MethodIssue.objects.filter(plant=rp.plant, slot_at=next_slot).count() == 3
        finally:
            release_assess.set()
            sweep_thread.join(timeout=15)
        assert not sweep_thread.is_alive()
    assert assess_released == [True], "Timed out waiting to release sweep assessment"
    assert not sweep_errors

    # Part B: morning slot 2 publication does NOT wait while update fit runs.
    slot2 = LIVE_SLOT + timedelta(days=2)
    rp.named_runs(
        FIRST + timedelta(days=3),
        (Member.ICON_GLOBAL, Member.GFS),
        slot2 - timedelta(hours=1),
    )
    slot2_job = pending_slot(rp.plant, slot2)

    # Settle dirty mark 30 seconds before slot 2 so the update lease stays live during slot 2.
    resweep_at = slot2 - timedelta(seconds=30)
    rp.at(resweep_at)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(resweep_at)

    state = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=slot_prev, call_scope="ahead")
    fit_entered = threading.Event()
    release_fit = threading.Event()
    real_forecast = issue_mod.forecast
    update_thread: threading.Thread

    fit_released: list[bool] = []

    def paused_forecast(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        result = real_forecast(calculation, prepared, asked)
        if threading.current_thread() is update_thread:
            fit_entered.set()
            fit_released.append(release_fit.wait(timeout=10))
        return result

    update_errors: list[Exception] = []

    def run_update() -> None:
        try:
            deliver_forecast_update(state.pk, bypass_admission=True)
        except Exception as exc:
            update_errors.append(exc)
        finally:
            connections.close_all()

    with monkeypatch.context() as mp:
        mp.setattr(issue_mod, "forecast", paused_forecast)
        update_thread = threading.Thread(target=run_update)
        update_thread.start()
        try:
            assert fit_entered.wait(timeout=10), "Timed out waiting for update fit entry"

            # Morning publication runs to completion on another connection while update fit pauses.
            rp.at(slot2)
            deliver_method_issue(slot2_job.pk)
            assert MethodIssue.objects.filter(plant=rp.plant, slot_at=slot2).count() == 3
        finally:
            release_fit.set()
            update_thread.join(timeout=15)
        assert not update_thread.is_alive()
    assert fit_released == [True], "Timed out waiting to release update fit"
    assert not update_errors
    prev_day0 = MethodIssue.objects.get(
        plant=rp.plant, slot_at=slot_prev, target_date=LIVE_SLOT.date()
    )
    assert MethodIssueVersion.objects.filter(issue=prev_day0).count() == 1


def test_discovery_resumes_across_a_year_without_crossing_the_page_limit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    _populate_history(rp, extra_days=365, versions_per_issue=0)
    now = LIVE_SLOT + HOUR
    start, _ = local_day_bounds(LIVE_SLOT.date() - timedelta(days=365), ZONE)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    rows = ForecastUpdateState.objects.filter(plant=rp.plant)
    with without_reconcile_time_budget():
        for visit in range(1, 7):
            reconcile_forecast_updates(now)
            rp.plant.refresh_from_db()
            assert rp.plant.forecast_updates_dirty_since == now
            assert rows.count() == 32 * visit
            assert rows.filter(call_scope="ahead", slot_at=LIVE_SLOT).exists()
        connection.close()
        reconcile_forecast_updates(now)
        assert rows.count() == 32 * 7

        # A second edit invalidates the checkpoint. Unvisited work must survive the restart.
        prior = rows.get(call_scope="ahead", slot_at=LIVE_SLOT).target_call_fingerprint
        later = now + HOUR
        rp.outage(start, None, recorded_at=later, effect="reduced_capacity", panels_mw=50)
        reconcile_forecast_updates(later)
        assert rows.get(call_scope="ahead", slot_at=LIVE_SLOT).target_call_fingerprint != prior
        assert rows.count() == 32 * 7
        for _ in range(11):
            reconcile_forecast_updates(later)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
    assert rp.plant.forecast_update_progress is None
    assert rows.count() == 367
    assert rows.filter(call_scope="ahead", slot_at=LIVE_SLOT).count() == 1
    assert not rows.exclude(due_since=later).exists()


def test_a_long_correction_is_discovered_while_its_first_updates_are_published(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    _populate_history(rp, extra_days=100, versions_per_issue=0)
    saved_at = LIVE_SLOT + 4 * HOUR
    start, _ = local_day_bounds(LIVE_SLOT.date() - timedelta(days=100), ZONE)
    rp.outage(start, None, recorded_at=saved_at, effect="reduced_capacity", panels_mw=60)
    # The copied history shares one recorded call's weather.
    monkeypatch.setattr(runtime_mod, "recorded_weather_inputs_match", lambda *_: True)
    versions = MethodIssueVersion.objects.filter(plant=rp.plant)

    with without_reconcile_time_budget():
        for visit in range(1, 6):
            now = saved_at + visit * timedelta(minutes=1)
            rp.at(now)
            reconcile_forecast_updates(now)
            update = ForecastUpdateState.objects.filter(plant=rp.plant).latest("focus_date")
            deliver_forecast_update(update.pk, bypass_admission=True)
            assert versions.filter(committed_at=now).exists()

    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
    assert overdue_forecast_update_region_ids(saved_at + timedelta(minutes=32)) == []


def test_a_year_of_forecasts_resumes_after_an_interruption_and_settles(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    changed = replay_plant(monkeypatch, settings, label="returned")
    unchanged = replay_plant(monkeypatch, settings, label="unchanged")
    changed.register()
    start, _ = local_day_bounds(LIVE_SLOT.date(), changed.system.region.timezone)
    loss = changed.outage(
        start, None, recorded_at=LIVE_SLOT - HOUR, effect="reduced_capacity", panels_mw=60
    )
    changed.morning()
    unchanged.morning()
    template = changed.issue_on(FIRST)
    MethodIssue.objects.bulk_create(
        [
            MethodIssue(
                plant=changed.plant,
                configuration=template.configuration,
                capacity=template.capacity,
                facts=template.facts,
                version=template.version,
                slot_at=LIVE_SLOT - timedelta(days=offset + 1),
                reference_at=LIVE_SLOT - timedelta(days=offset + 1),
                target_date=LIVE_SLOT.date() - timedelta(days=offset),
                cutoff_at=LIVE_SLOT - timedelta(days=offset + 1) + timedelta(hours=6),
                issued_at=LIVE_SLOT - timedelta(days=offset + 1),
                mode="paid",
                origin=template.origin,
                status=template.status,
                inputs={
                    **template.inputs,
                    "target_days": [(LIVE_SLOT.date() - timedelta(days=offset)).isoformat()],
                    "incident_revision_ids": [],
                },
                diagnostics=template.diagnostics,
                payloads=template.payloads,
                outage_scenarios=template.outage_scenarios,
                steps=template.steps,
                stages=template.stages,
            )
            for offset in range(1, 366)
        ]
    )
    now = LIVE_SLOT + 2 * HOUR
    changed.cancel(loss, now)
    Plant.objects.update(forecast_updates_dirty_since=now, forecast_update_progress=None)
    ForecastUpdateState.objects.all().delete()
    assert not ForecastUpdateState.objects.exists()

    with without_reconcile_time_budget():
        for _ in range(6):
            assert reconcile_forecast_updates(now)
    unchanged.plant.refresh_from_db()
    changed.plant.refresh_from_db()
    assert unchanged.plant.forecast_updates_dirty_since is None
    assert not ForecastUpdateState.objects.filter(plant=unchanged.plant).exists()
    assert changed.plant.forecast_updates_dirty_since == now
    assert changed.plant.forecast_update_progress is not None
    mid_progress = dict(changed.plant.forecast_update_progress)

    # Interruption half-way through the year: dropped connection and spent budget keep progress.
    connection.close()
    clock = iter((0.0, reconcile_mod.RECONCILE_SECONDS))
    with patch.object(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        assert not reconcile_forecast_updates(now)
    changed.plant.refresh_from_db()
    assert changed.plant.forecast_updates_dirty_since == now
    assert changed.plant.forecast_update_progress == mid_progress

    with without_reconcile_time_budget():
        for _ in range(10):
            if not reconcile_forecast_updates(now):
                break
    assert not Plant.objects.filter(forecast_updates_dirty_since__isnull=False).exists()
    changed.plant.refresh_from_db()
    assert changed.plant.forecast_update_progress is None
    assert not ForecastUpdateState.objects.filter(plant=unchanged.plant).exists()
    states = list(ForecastUpdateState.objects.order_by("priority_band", "-focus_date"))
    assert states
    assert states[0].priority_band == 0
    for state in states:
        deliver_forecast_update(state.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue=changed.issue_on(FIRST)).count() == 1
    assert not MethodIssueVersion.objects.filter(plant=unchanged.plant).exists()
    assert not ForecastUpdateState.objects.exists()


@pytest.mark.parametrize("same_plant", [False, True])
@pytest.mark.parametrize("refuse", [False, True])
def test_final_assessment_allows_morning_publication_before_settlement(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, refuse: bool, same_plant: bool
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import transaction

    from pyracast.accounts.models import Tenant
    from pyracast.method_forecasts import forecast_update_runtime as runtime
    from pyracast.method_forecasts.forecast_update_scope import DueCall
    from tests.support.forecast_replay import hourly_method

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    slot = LIVE_SLOT + timedelta(days=1 if same_plant else 4)
    now = slot - timedelta(seconds=10)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    morning_plant = rp.plant
    if same_plant:
        rp.named_runs(FIRST + timedelta(days=2), (Member.ICON_GLOBAL, Member.GFS), now - HOUR)
    else:
        from pyracast.hosted_weather.points import rounded_point
        from tests.support import morning
        from tests.support.method_issues import enroll
        from tests.support.trash_operations import sibling_plant

        morning_plant = sibling_plant(rp.system)
        region = morning_plant.region
        assert region.tenant_id == rp.system.tenant.pk
        enroll(rp.system, morning_plant, monkeypatch)
        with monkeypatch.context() as mp:
            mp.setattr(morning, "POINT", rounded_point(region.latitude, region.longitude))
            for offset in (0, 1, 2):
                rp.named_runs(
                    slot.date() + timedelta(days=offset),
                    (Member.ICON_GLOBAL, Member.GFS),
                    now - HOUR,
                )
    job = pending_slot(morning_plant, slot)
    if refuse:
        rp.issue_with(hourly_method(VERSION, None, status_on={FIRST: "short_meter_history"}))
    entered = threading.Event()
    resume = threading.Event()
    calls = 0
    from pyracast.method_forecasts.forecast_update_scope import assess_single_call

    real = assess_single_call

    def pause(plant: Plant, key: CallKey, at: datetime) -> DueCall | None:
        nonlocal calls
        calls += 1
        result = real(plant, key, at)
        if calls == 2:
            entered.set()
            if not resume.wait(timeout=10):
                raise TimeoutError
        return result

    def run() -> None:
        try:
            deliver_forecast_update(state.pk, bypass_admission=True)
        finally:
            connections.close_all()

    monkeypatch.setattr(runtime, "assess_single_call", pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            assert entered.wait(timeout=10)
            with transaction.atomic():
                Tenant.objects.select_for_update(nowait=True).get(pk=rp.system.tenant.pk)
            rp.issue_with(_dc_scaled_method)
            rp.at(slot)
            deliver_method_issue(job.pk)
            assert (
                MethodIssue.objects.filter(
                    plant=morning_plant, slot_at=slot, status="issued"
                ).count()
                == 3
            )
        finally:
            resume.set()
        future.result()
    if same_plant:
        state.refresh_from_db()
        assert state.attempts == 0
        assert state.lease_token is None
        assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    elif refuse:
        state.refresh_from_db()
        assert state.status == "refused"
        assert not MethodIssueVersion.objects.filter(plant=rp.plant).exists()
    else:
        assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 2


def test_stalled_assessment_yields_to_later_phases_and_next_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from dramatiq.brokers.stub import StubBroker

    from pyracast.orchestration.dispatcher import dispatch_cycle
    from pyracast.orchestration.kinds import METHOD_ISSUE, register_actors
    from pyracast.orchestration.models import DispatcherStatus

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    _populate_history(rp, extra_days=40, versions_per_issue=0)
    tomorrow = LIVE_SLOT + timedelta(days=1)
    now = tomorrow - timedelta(minutes=2)
    start, _ = local_day_bounds(FIRST, ZONE)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    actors = register_actors(StubBroker())
    elapsed = 0.0

    from pyracast.method_forecasts import forecast_update_scope as scope

    original = scope._evaluate_call

    with (
        patch.object(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: elapsed)),
        patch.object(scope, "_evaluate_call", wraps=original) as evaluate,
    ):

        def delayed(*args: Any, **kwargs: Any) -> Any:
            nonlocal elapsed
            elapsed += reconcile_mod.RECONCILE_SECONDS
            return original(*args, **kwargs)

        evaluate.side_effect = delayed
        assert dispatch_cycle(actors, now) == []
        assert evaluate.call_count == 1
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert rp.plant.forecast_update_progress is None
    assert DispatcherStatus.objects.filter(phase="outage_detection", succeeded_at=now).exists()
    job = pending_slot(rp.plant, tomorrow)
    rp.at(tomorrow)
    actor = actors[METHOD_ISSUE.actor]
    with patch.object(actor, "send", wraps=actor.send) as sent:
        assert dispatch_cycle(actors, tomorrow) == []
        sent.assert_any_call(job.pk)


def test_contended_tenant_yields_its_turn_and_resumes_after_restart(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from django.db import transaction

    from pyracast.accounts.models import ServiceCursor, Tenant

    first = _seed_plant(monkeypatch, settings, label="locked")
    second = _seed_plant(monkeypatch, settings, label="free", seed_weather=False)
    first.morning()
    second.morning()
    now = LIVE_SLOT + HOUR
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    for rp in (first, second):
        rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    monkeypatch.setattr(reconcile_mod, "PLANTS_PER_CYCLE", 1)

    def visit() -> bool:
        try:
            return reconcile_forecast_updates(now)
        finally:
            connections.close_all()

    with without_reconcile_time_budget():
        with ThreadPoolExecutor(1) as pool, transaction.atomic():
            Tenant.objects.select_for_update().get(pk=first.system.tenant.pk)
            assert not pool.submit(visit).result(timeout=5)
            root = ServiceCursor.objects.get(scope=reconcile_mod.RECONCILE_SCOPE, workspace_id=0)
            assert root.last_workspace_id == first.system.tenant.pk
            assert pool.submit(visit).result(timeout=5)
            assert not pool.submit(visit).result(timeout=5)
        first.plant.refresh_from_db()
        second.plant.refresh_from_db()
        assert first.plant.forecast_updates_dirty_since == now
        assert second.plant.forecast_updates_dirty_since is None
        assert reconcile_forecast_updates(now)
    assert ForecastUpdateState.objects.filter(call_scope="ahead").count() == 2


def test_selection_spends_the_same_budget_as_the_locked_page(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.accounts.models import ServiceCursor

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    clock = iter((0.0, reconcile_mod.RECONCILE_SECONDS))
    with patch.object(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        assert not reconcile_forecast_updates(now)
    assert not ServiceCursor.objects.filter(scope=reconcile_mod.RECONCILE_SCOPE).exists()
    assert not ForecastUpdateState.objects.exists()
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    with without_reconcile_time_budget():
        assert reconcile_forecast_updates(now)


def test_a_search_that_takes_three_seconds_on_a_busy_server_finds_the_outage(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    clock = chain((0.0,), repeat(3.0))

    with patch.object(reconcile_mod, "time", SimpleNamespace(monotonic=lambda: next(clock))):
        assert reconcile_forecast_updates(now)

    assert ForecastUpdateState.objects.filter(plant=rp.plant).exists()


def test_suspension_after_selection_does_not_clear_or_dispatch_work(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.plants.approval import ReviewSnapshot, mark_location_error

    rp = _seed_plant(monkeypatch, settings)
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), ZONE)
    now = LIVE_SLOT + HOUR
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    region = rp.system.region
    region.refresh_from_db()
    mark_location_error(
        rp.system.admin,
        region.pk,
        reason="Verify point",
        seen=ReviewSnapshot(region.status, region.revision),
    )
    with (
        without_reconcile_time_budget(),
        patch.object(reconcile_mod, "_visits", return_value=[rp.plant.pk]),
    ):
        assert not reconcile_forecast_updates(now)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert not ForecastUpdateState.objects.exists()


def test_expired_budget_rolls_back_the_page_and_releases_its_statement_limits(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from django.db import transaction

    rp = _seed_plant(monkeypatch, settings)
    clock = SimpleNamespace(monotonic=lambda: 0.0)

    def write_page() -> None:
        with reconcile_mod._bounded(0.5), transaction.atomic(), connection.cursor() as cursor:
            Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=LIVE_SLOT)
            cursor.execute("SHOW statement_timeout")
            assert cursor.fetchone() == ("500ms",)
            clock.monotonic = lambda: 0.5

    with connection.cursor() as cursor:
        cursor.execute("SHOW statement_timeout")
        original = cursor.fetchone()
        with (
            patch.object(reconcile_mod, "time", clock),
            pytest.raises(reconcile_mod._BudgetSpentError),
        ):
            write_page()
        cursor.execute("SHOW statement_timeout")
        assert cursor.fetchone() == original
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since is None
