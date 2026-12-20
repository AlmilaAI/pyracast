import threading
from collections.abc import Iterable
from datetime import date, datetime, timedelta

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
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import forecast_update_reconcile as reconcile_mod
from pyracast.method_forecasts import issue as issue_mod
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import PlantAssessment, assess_plant_calls
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.models import (
    ForecastUpdateState,
    IssueVersionReason,
    MethodIssue,
    MethodIssueVersion,
    Plant,
)
from tests.support.forecast_replay import FIRST, HOUR, ReplayPlant, replay_plant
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
    reconcile_forecast_updates(sweep_at)
    st_short = ForecastUpdateState.objects.get(plant=rp_short.plant, call_scope="ahead")

    rp_long = _seed_plant(monkeypatch, settings, label="long_hist", seed_weather=False)
    rp_long.morning(LIVE_SLOT)
    _populate_history(rp_long, extra_days=60, versions_per_issue=2)
    rp_long.outage(day0_start, None, recorded_at=t1, effect="reduced_capacity", panels_mw=60.0)
    rp_long.at(sweep_at)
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
    assert MethodIssueVersion.objects.filter(issue=rp_long.issue_on(FIRST)).count() == 1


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

    def paused_assess(
        plant: Plant,
        now: datetime,
        *,
        today_date: date | None = None,
        target_dates: Iterable[date] | None = None,
    ) -> PlantAssessment:
        result = assess_plant_calls(
            plant,
            now,
            today_date=today_date,
            target_dates=target_dates,
        )
        assess_entered.set()
        assert release_assess.wait(timeout=10), "Timed out waiting to release sweep assessment"
        return result

    sweep_errors: list[BaseException] = []

    def run_sweep() -> None:
        try:
            reconcile_forecast_updates(sweep_at)
        except BaseException as exc:  # pragma: no cover - surfaced on main thread
            sweep_errors.append(exc)
        finally:
            connections.close_all()

    with monkeypatch.context() as mp:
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
    reconcile_forecast_updates(resweep_at)

    state = ForecastUpdateState.objects.get(plant=rp.plant, slot_at=slot_prev, call_scope="ahead")
    fit_entered = threading.Event()
    release_fit = threading.Event()
    real_forecast = issue_mod.forecast
    update_thread: threading.Thread

    def paused_forecast(version: str, inputs: MethodInput) -> MethodOutput:
        result = real_forecast(version, inputs)
        if threading.current_thread() is update_thread:
            fit_entered.set()
            assert release_fit.wait(timeout=10), "Timed out waiting to release update fit"
        return result

    update_errors: list[BaseException] = []

    def run_update() -> None:
        try:
            deliver_forecast_update(state.pk, bypass_admission=True)
        except BaseException as exc:  # pragma: no cover - surfaced on main thread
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
    assert not update_errors
    prev_day0 = MethodIssue.objects.get(
        plant=rp.plant, slot_at=slot_prev, target_date=LIVE_SLOT.date()
    )
    assert MethodIssueVersion.objects.filter(issue=prev_day0).count() == 1
