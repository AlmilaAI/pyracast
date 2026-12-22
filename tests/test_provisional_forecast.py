from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.forecast_method.contract import DayForecast, MethodInput, MethodOutput
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts import forecast_update_runtime
from pyracast.method_forecasts import issue as issue_module
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import (
    Prepared,
    RecordedCall,
    prepare_counterfactual_call,
)
from pyracast.method_forecasts.models import SlotStatus
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.capacity import Row
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssue,
    MethodIssueRefusal,
    MethodIssueVersion,
)
from pyracast.shared_correction.base_record import InverterAcInService
from pyracast.shared_correction.version import NewBaseDiagnostics
from tests.support.forecast_replay import (
    FIRST,
    SECOND,
    ReplayPlant,
    hourly_method,
    replay_plant,
    rewrite,
    without_reconcile_time_budget,
)
from tests.support.invariants import stored_again
from tests.support.method_issues import (
    HISTORY_FROM,
    LIVE_SLOT,
    TRACKING_ARRAYS,
    VERSION,
    pending_slot,
)
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

SHORT_RECORD_VERSION = "open-blend-v5"
HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))


def _on_short_record(row: MethodIssue, record_days: object) -> MethodIssue:
    return stored_again(
        row, version=SHORT_RECORD_VERSION, diagnostics={"method": {"record_days": record_days}}
    )


def _mark(answer: dict[str, Any]) -> int | None:
    record_days: int | None = answer["provisional_record_days"]
    return record_days


def test_only_a_day_on_fewer_than_14_record_days_reads_as_provisional(
    series_reads: SeriesReads,
) -> None:
    _on_short_record(series_reads.issue(0), 14)
    _on_short_record(series_reads.issue(1), 13)
    stored_again(series_reads.issue(2), diagnostics={"method": {"record_days": 9}})

    expected = {0: None, 1: 13, 2: None}
    saved = days_by_date(series_reads)
    for offset, mark in expected.items():
        assert _mark(series_reads.forecast(offset)) == mark
        assert _mark(saved[local_day(offset).isoformat()]) == mark


@pytest.mark.parametrize(
    "diagnostics",
    [
        [],
        {},
        {"method": None},
        {"method": {}},
        {"method": {"record_days": "9"}},
        {"method": {"record_days": True}},
        {"method": {"record_days": -1}},
    ],
)
def test_damaged_diagnostics_drop_the_mark_and_keep_the_forecast(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture, diagnostics: object
) -> None:
    row = stored_again(series_reads.issue(1), version=SHORT_RECORD_VERSION, diagnostics=diagnostics)

    answer = series_reads.forecast(1)

    assert answer["result"]["energy_mwh"] > 0
    assert _mark(answer) is None
    assert f"step=record_days record=method_issue:{row.pk} " in caplog.text


def test_a_fault_in_the_plant_details_keeps_the_mark(series_reads: SeriesReads) -> None:
    row = series_reads.issue(1)
    assert row.payloads
    row.payloads["60"]["configuration"]["dc_capacity_mw"] = 0
    _on_short_record(row, 9)

    for answer in (
        series_reads.forecast(1),
        days_by_date(series_reads)[local_day(1).isoformat()],
    ):
        assert answer["forecast_basis"] is None
        assert _mark(answer) == 9


def test_a_damaged_revision_is_named_in_the_log(
    mixed_call: tuple[ReplayPlant, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    plant, state = mixed_call
    monkeypatch.setattr(issue_module, "open_blend_v5", _short_record_method([], 8))
    deliver_forecast_update(state, bypass_admission=True)
    revision = MethodIssueVersion.objects.get(issue=plant.issue_on(FIRST))
    stored_again(revision, diagnostics={})

    assert _mark(_forecast(plant, FIRST)) is None

    assert f"step=record_days record=method_issue_version:{revision.pk} " in caplog.text


@pytest.mark.parametrize("outage", [False, True])
def test_comparison_marks_each_past_day_by_its_own_record(
    series_reads: SeriesReads, outage: bool
) -> None:
    rows = {offset: series_reads.issue(offset) for offset in (-5, -4, -3)}
    if outage:
        series_reads.outage()
    for offset in rows:
        series_reads.meter(offset)

    series_reads.compare(-5, -3)
    with CaptureQueriesContext(connection) as before:
        unmarked = series_reads.compare(-5, -3)
    _on_short_record(rows[-5], 13)
    _on_short_record(rows[-4], 14)
    with CaptureQueriesContext(connection) as after:
        marked = series_reads.compare(-5, -3)

    assert [day["provisional_record_days"] for day in unmarked] == [None, None, None]
    assert [day["provisional_record_days"] for day in marked] == [13, None, None]
    assert len(after) == len(before)


def test_the_mark_follows_workspace_access(series_reads: SeriesReads) -> None:
    _on_short_record(series_reads.issue(1), 9)
    viewer = User.objects.create_user(username="provisional-viewer")
    Membership.objects.create(
        user=viewer, tenant=series_reads.system.tenant, role=WorkspaceRole.VIEWER
    )
    outsider = User.objects.create_user(username="provisional-outsider")
    Membership.objects.create(
        user=outsider,
        tenant=Tenant.objects.create(name="Other workspace"),
        role=WorkspaceRole.ADMIN,
    )
    series_reads.client.force_login(viewer)
    assert _mark(series_reads.forecast(1)) == 9

    series_reads.client.force_login(outsider)
    for endpoint in ("forecast", "days", "performance"):
        response = series_reads.client.get(
            series_reads.path(endpoint), {"date": local_day(1).isoformat()}
        )
        assert response.status_code == 403
        assert "record_days" not in response.content.decode()


type NewBase = Callable[[MethodInput, Sequence[InverterAcInService]], MethodOutput]


def _short_record_method(calls: list[MethodInput], record_days: int, **options: Any) -> NewBase:
    def counted(days: tuple[DayForecast, ...]) -> tuple[DayForecast, ...]:
        return tuple(
            replace(
                day,
                diagnostics=NewBaseDiagnostics(**vars(day.diagnostics), record_days=record_days),
            )
            for day in days
        )

    method = hourly_method(SHORT_RECORD_VERSION, calls, share=0.25, reshape=counted, **options)
    return lambda inputs, _inverter_ac: method(inputs)


@contextmanager
def _call_reopened_by(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    capacity: tuple[Row, ...] = (),
    **outage: Any,
) -> Iterator[tuple[ReplayPlant, int]]:
    """Tomorrow issued from 9 record days and the day after by today's method, in one call that a
    late outage record then reopens."""
    with without_reconcile_time_budget():
        plant = replay_plant(monkeypatch, settings)
        plant.register()
        if capacity:
            plant.capacity(capacity, LIVE_SLOT - timedelta(days=3))
        for day in HISTORY_DAYS:
            plant.meters(day, kind="realtime_generation", value="20")
        plant.morning(LIVE_SLOT)
        rewrite(
            plant.issue_on(FIRST),
            version=SHORT_RECORD_VERSION,
            diagnostics={"method": {"record_days": 9}},
        )
        saved_at = LIVE_SLOT + timedelta(hours=1)
        today, _ = local_day_bounds(LIVE_SLOT.date(), plant.system.region.timezone)
        plant.outage(today, None, recorded_at=saved_at, **outage)
        plant.at(saved_at + timedelta(minutes=1))
        reconcile_forecast_updates(saved_at + timedelta(minutes=1))
        plant.issued_calls.clear()
        state = ForecastUpdateState.objects.get(plant=plant.plant, call_scope="ahead")
        yield plant, state.pk


@pytest.fixture
def mixed_call(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> Iterator[tuple[ReplayPlant, int]]:
    with _call_reopened_by(
        monkeypatch, settings, effect="reduced_capacity", panels_mw=60.0
    ) as reopened:
        yield reopened


def _forecast(plant: ReplayPlant, day: date, **query: str) -> dict[str, Any]:
    client = Client()
    client.force_login(plant.system.member)
    response = client.get(
        f"/api/tenants/{plant.system.tenant.pk}/regions/{plant.system.region.pk}"
        f"/plants/{plant.plant.pk}/forecast/",
        {"date": day.isoformat(), **query},
    )
    assert response.status_code == 200
    answer: dict[str, Any] = response.json()
    return answer


def test_a_late_outage_recomputes_each_day_by_its_own_version(
    mixed_call: tuple[ReplayPlant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, state = mixed_call
    calls: list[MethodInput] = []
    monkeypatch.setattr(issue_module, "open_blend_v5", _short_record_method(calls, 8))

    deliver_forecast_update(state, bypass_admission=True)

    assert (len(calls), len(plant.issued_calls)) == (1, 1)
    first, second = (
        MethodIssueVersion.objects.get(issue=plant.issue_on(day)) for day in (FIRST, SECOND)
    )
    assert first.committed_at == second.committed_at
    for revision, version in ((first, SHORT_RECORD_VERSION), (second, VERSION)):
        assert {name: item["model_version"] for name, item in revision.payloads.items()} == {
            "60": version,
            "15": version,
        }
    issued = plant.issue_on(FIRST).payloads
    assert issued is not None
    assert first.payloads["60"]["energy_mwh"] == pytest.approx(issued["60"]["energy_mwh"] / 4)
    assert _mark(_forecast(plant, FIRST, resolution_minutes="15")) == 8
    assert _mark(_forecast(plant, SECOND)) is None


def test_a_revision_on_a_longer_record_loses_the_mark_its_first_issue_keeps(
    mixed_call: tuple[ReplayPlant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, state = mixed_call
    monkeypatch.setattr(issue_module, "open_blend_v5", _short_record_method([], 14))

    deliver_forecast_update(state, bypass_admission=True)

    assert _mark(_forecast(plant, FIRST)) is None
    assert _mark(_forecast(plant, FIRST, as_issued="true")) == 9


def _refused_with_the_stored_figures(plant: ReplayPlant, state: int) -> tuple[str, str]:
    before = _forecast(plant, FIRST)

    deliver_forecast_update(state, bypass_admission=True)

    refusal = MethodIssueRefusal.objects.get(issue=plant.issue_on(FIRST))
    assert not MethodIssueVersion.objects.filter(plant=plant.plant).exists()
    after = _forecast(plant, FIRST)
    assert after["result"] == before["result"]
    assert _mark(after) == 9
    return refusal.reason, refusal.detail


def test_an_outage_that_leaves_too_few_record_days_keeps_the_stored_figures(
    mixed_call: tuple[ReplayPlant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, state = mixed_call
    method = _short_record_method([], 6, status_on={FIRST: "short_meter_history"})
    monkeypatch.setattr(issue_module, "open_blend_v5", method)

    assert _refused_with_the_stored_figures(plant, state) == (
        "insufficient_history",
        "short_meter_history",
    )


def test_a_late_outage_tells_the_new_base_the_inverter_ac_in_service(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    told: list[Sequence[InverterAcInService]] = []
    method = _short_record_method([], 8)

    def new_base(inputs: MethodInput, inverter_ac: Sequence[InverterAcInService]) -> MethodOutput:
        told.append(inverter_ac)
        return method(inputs, inverter_ac)

    monkeypatch.setattr(issue_module, "open_blend_v5", new_base)
    row = Row(1, HISTORY_FROM, 70, 92, 4, 80, arrays=TRACKING_ARRAYS)
    with _call_reopened_by(
        monkeypatch, settings, capacity=(row,), effect="stations_out", stations_out=[1, 2]
    ) as (plant, state):
        deliver_forecast_update(state, bypass_admission=True)

    zone = plant.system.region.timezone
    assert [list(entries) for entries in told] == [
        [
            InverterAcInService(local_day_bounds(HISTORY_FROM, zone)[0], None),
            InverterAcInService(local_day_bounds(LIVE_SLOT.date(), zone)[0], 40),
        ]
    ]
    assert MethodIssueVersion.objects.filter(issue=plant.issue_on(FIRST)).exists()


def test_a_day_outside_the_recorded_call_keeps_the_stored_figures(
    mixed_call: tuple[ReplayPlant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, state = mixed_call

    def only_the_first_day(row: MethodIssue, **options: Any) -> tuple[RecordedCall, Prepared]:
        call, prepared = prepare_counterfactual_call(row, **options)
        return call, replace(prepared, inputs=replace(prepared.inputs, target_days=(FIRST,)))

    monkeypatch.setattr(forecast_update_runtime, "prepare_counterfactual_call", only_the_first_day)
    monkeypatch.setattr(issue_module, "open_blend_v5", _short_record_method([], 9))

    assert _refused_with_the_stored_figures(plant, state) == ("method_error", "missing_day")


def test_a_passing_fault_of_the_calculation_is_tried_again(
    mixed_call: tuple[ReplayPlant, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, state = mixed_call

    def timed_out(_inputs: MethodInput, _inverter_ac: object) -> MethodOutput:
        raise TimeoutError

    monkeypatch.setattr(issue_module, "open_blend_v5", timed_out)

    deliver_forecast_update(state, bypass_admission=True)

    assert ForecastUpdateState.objects.get(pk=state).status == ForecastUpdateStatus.RETRY
    assert not MethodIssueRefusal.objects.filter(plant=plant.plant).exists()


def test_the_morning_issues_no_forecast_from_a_short_record(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS

    calls: list[MethodInput] = []
    monkeypatch.setattr(issue_module, "open_blend_v5", _short_record_method(calls, 9))
    monkeypatch.setattr(issue_module, "HISTORY_THRESHOLDS", ZERO_HISTORY_THRESHOLDS)
    plant = replay_plant(monkeypatch, settings)
    for day in HISTORY_DAYS:
        plant.meters(day, kind="realtime_generation", value="20")

    job = pending_slot(plant.plant, LIVE_SLOT)
    plant.at(LIVE_SLOT)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    while job.status == SlotStatus.RETRY and job.slot_at == LIVE_SLOT:
        plant.at(job.available_at + timedelta(seconds=5))
        deliver_method_issue(job.pk)
        job.refresh_from_db()

    rows = MethodIssue.objects.filter(plant=plant.plant)
    assert {row.version for row in rows} == {VERSION}
    assert {row.status for row in rows} == {"short_meter_history"}
    assert calls == []
