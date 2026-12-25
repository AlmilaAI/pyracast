from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings

from pyracast.forecast_method.contract import Member
from pyracast.plants.issued_forecasts import issue_options
from pyracast.plants.models import MethodIssue
from tests.support.forecast_replay import (
    FIRST,
    ReplayPlant,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _make_two_candidates(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> tuple[ReplayPlant, date, MethodIssue, MethodIssue]:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    target = FIRST + timedelta(days=1)  # 2026-11-30
    slot_a = LIVE_SLOT  # 2026-11-28 05:40 UTC -> D+2 = target
    slot_b = LIVE_SLOT + timedelta(days=1)  # 2026-11-29 05:40 UTC -> D+1 = target
    for day in (*HISTORY_DAYS, date(2026, 11, 28)):
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=slot_a - timedelta(hours=1)
        )
    rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(target, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(
        target + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), slot_b - timedelta(hours=1)
    )
    rp.morning(slot_a)
    rp.morning(slot_b)
    issue_a = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_a)
    issue_b = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_b)
    return rp, target, issue_a, issue_b


def _version_payload(issue: MethodIssue, scale: float) -> dict[str, Any]:
    assert issue.payloads is not None
    payloads: dict[str, Any] = {}
    for key, body in issue.payloads.items():
        copied = dict(body)
        copied["energy_mwh"] = round(float(body["energy_mwh"]) * scale, 6)
        daylight = dict(body["daylight"])
        daylight["energy_mwh"] = round(float(daylight["energy_mwh"]) * scale, 6)
        copied["daylight"] = daylight
        copied["intervals"] = [
            {
                **row,
                "energy_mwh": round(float(row["energy_mwh"]) * scale, 6)
                if row.get("energy_mwh") is not None
                else None,
                "mean_power_mw": round(float(row["mean_power_mw"]) * scale, 6)
                if row.get("mean_power_mw") is not None
                else None,
            }
            for row in body["intervals"]
        ]
        payloads[key] = copied
    return payloads


def test_past_day_coherence_across_candidates_refusal_eviction_and_f1_to_f2_stability(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        version_model = apps.get_model("plants", "MethodIssueVersion")
        refusal_model = apps.get_model("plants", "MethodIssueRefusal")
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("Forecast update models do not exist yet") from error

    rp, target, issue_a, issue_b = _make_two_candidates(monkeypatch, settings)
    read_at = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
    today = date(2026, 12, 2)
    f1 = "1" * 64
    f2 = "2" * 64
    assert issue_b.payloads is not None
    orig_b_total = issue_b.payloads["60"]["daylight"]["energy_mwh"]

    # 1. Only B commits F1 while A is pending -> Automatic stays at as-issued for both.
    state_model.objects.create(
        plant=rp.plant,
        reference_at=issue_a.reference_at,
        slot_at=issue_a.slot_at,
        call_scope="ahead",
        lane="background",
        priority_band=2,
        focus_date=target,
        automatic_candidate=True,
        target_call_fingerprint=f1,
        due_since=read_at - timedelta(minutes=10),
        status="pending",
        available_at=read_at - timedelta(minutes=10),
    )
    version_model.objects.create(
        issue=issue_b,
        plant=rp.plant,
        capacity=issue_b.capacity,
        version_number=1,
        call_fingerprint=f1,
        day_fingerprint=f1,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=read_at - timedelta(minutes=5),
        committed_at=read_at - timedelta(minutes=4),
        inputs=issue_b.inputs,
        diagnostics=issue_b.diagnostics,
        payloads=_version_payload(issue_b, 0.5),
        steps=issue_b.steps,
        stages=issue_b.stages,
    )
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today).by_day[target]
    assert len(opts) == 2
    by_id = {opt.forecast_id: opt for opt in opts}
    b_intervals = by_id[issue_b.pk].intervals
    assert b_intervals is not None
    assert float(sum(b_intervals.values())) == pytest.approx(orig_b_total)

    # 2. A commits F1 -> Automatic compares A@F1 and B@F1 with no duplicate option.
    state_model.objects.all().delete()
    version_model.objects.create(
        issue=issue_a,
        plant=rp.plant,
        capacity=issue_a.capacity,
        version_number=1,
        call_fingerprint=f1,
        day_fingerprint=f1,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=read_at - timedelta(minutes=3),
        committed_at=read_at - timedelta(minutes=2),
        inputs=issue_a.inputs,
        diagnostics=issue_a.diagnostics,
        payloads=_version_payload(issue_a, 0.5),
        steps=issue_a.steps,
        stages=issue_a.stages,
    )
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today).by_day[target]
    assert len(opts) == 2
    by_id = {opt.forecast_id: opt for opt in opts}
    b_intervals = by_id[issue_b.pk].intervals
    assert b_intervals is not None
    assert float(sum(b_intervals.values())) == pytest.approx(orig_b_total * 0.5)

    # 3. F2 arrives and B commits F2 while A is pending -> stays at F1 (never flickers).
    state_model.objects.create(
        plant=rp.plant,
        reference_at=issue_a.reference_at,
        slot_at=issue_a.slot_at,
        call_scope="ahead",
        lane="background",
        priority_band=2,
        focus_date=target,
        automatic_candidate=True,
        target_call_fingerprint=f2,
        due_since=read_at - timedelta(minutes=2),
        status="pending",
        available_at=read_at - timedelta(minutes=2),
    )
    version_model.objects.create(
        issue=issue_b,
        plant=rp.plant,
        capacity=issue_b.capacity,
        version_number=2,
        call_fingerprint=f2,
        day_fingerprint=f2,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=read_at - timedelta(minutes=1),
        committed_at=read_at - timedelta(seconds=30),
        inputs=issue_b.inputs,
        diagnostics=issue_b.diagnostics,
        payloads=_version_payload(issue_b, 0.25),
        steps=issue_b.steps,
        stages=issue_b.stages,
    )
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today).by_day[target]
    by_id = {opt.forecast_id: opt for opt in opts}
    b_intervals = by_id[issue_b.pk].intervals
    assert b_intervals is not None
    assert float(sum(b_intervals.values())) == pytest.approx(orig_b_total * 0.5)

    # 4. A refuses at F2 -> A leaves day's set and B@F2 wins.
    state_model.objects.all().delete()
    refusal_model.objects.create(
        issue=issue_a,
        plant=rp.plant,
        call_fingerprint=f2,
        day_fingerprint=f2,
        reason="weather_withdrawn",
        recorded_at=read_at - timedelta(seconds=10),
    )
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today).by_day[target]
    assert [opt.forecast_id for opt in opts] == [issue_b.pk]
    assert opts[0].intervals is not None
    assert float(sum(opts[0].intervals.values())) == pytest.approx(orig_b_total * 0.25)


@pytest.mark.parametrize("both", [False, True])
def test_exhausted_target_leaves_the_settled_day_after_five_attempts(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, both: bool
) -> None:
    from io import BytesIO
    from unittest.mock import patch

    from django.test import Client
    from openpyxl import load_workbook

    from pyracast.local_time import local_day_bounds
    from pyracast.method_forecasts.forecast_update_reconcile import (
        forecast_update_summary,
        reconcile_forecast_updates,
    )
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.compared_hours import rounded_mwh
    from pyracast.plants.models import ForecastUpdateState, MethodIssueRefusal, MethodIssueVersion
    from tests.support.forecast_replay import hourly_method
    from tests.support.method_issues import VERSION

    rp, target, x, y = _make_two_candidates(monkeypatch, settings)
    rp.meters(target, kind="realtime_generation", value="25")
    now = LIVE_SLOT + timedelta(days=5)
    start, _ = local_day_bounds(FIRST, rp.system.region.timezone)
    rows = ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead")
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    assert rows.count() == 2
    for row in rows:
        deliver_forecast_update(row.pk, bypass_admission=True)
    assert MethodIssueVersion.objects.filter(issue__in=[x, y]).count() == 2
    now += timedelta(minutes=1)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=45)
    reconcile_forecast_updates(now)
    if both:
        rp.issue_with(hourly_method(VERSION, None, status_on={target: "short_meter_history"}))
    else:
        rp.issue_with(hourly_method(VERSION, None, share=0.25))
    deliver_forecast_update(rows.get(slot_at=y.slot_at).pk, bypass_admission=True)
    second = rows.get(slot_at=x.slot_at)
    if both:
        deliver_forecast_update(second.pk, bypass_admission=True)
        assert MethodIssueRefusal.objects.filter(issue__in=[x, y]).count() == 2
    else:
        with patch("pyracast.method_forecasts.issue.forecast", side_effect=TimeoutError):
            for attempt in range(1, 6):
                rp.at(now)
                deliver_forecast_update(second.pk, bypass_admission=True)
                second.refresh_from_db()
                assert second.attempts == attempt
                if attempt < 5:
                    assert second.status == "retry"
                    prior = issue_options(
                        rp.plant.pk, [target], known_by=now, today=now.date()
                    ).by_day[target]
                    assert {opt.version_id for opt in prior} == set(
                        MethodIssueVersion.objects.filter(
                            issue__in=[x, y], version_number=1
                        ).values_list("pk", flat=True)
                    )
                    now = second.available_at
        assert second.status == "failed"
        assert second.last_error == "TimeoutError"
        assert forecast_update_summary(now)["failed_count"] == 1
        assert not MethodIssueRefusal.objects.exists()
    options = issue_options(rp.plant.pk, [target], known_by=now, today=now.date()).by_day[target]
    if both:
        assert {opt.forecast_id for opt in options} == {x.pk, y.pk}
        assert all(opt.version_id is None for opt in options)
    else:
        assert [opt.forecast_id for opt in options] == [y.pk]
        assert options[0].version_id == MethodIssueVersion.objects.get(issue=y, version_number=2).pk
        previous = MethodIssueVersion.objects.get(issue=y, version_number=1)
        selected_intervals = options[0].intervals
        assert selected_intervals is not None
        expected = float(sum(selected_intervals.values()))
        assert expected != pytest.approx(previous.payloads["60"]["energy_mwh"])
        client = Client()
        client.force_login(rp.system.member)
        base = (
            f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}/plants/{rp.plant.pk}"
        )
        forecast = client.get(f"{base}/forecast/", {"date": target.isoformat()}).json()
        assert forecast["result"]["energy_mwh"] == pytest.approx(expected)
        query = {"start_date": target.isoformat(), "end_date": target.isoformat()}
        comparison = client.get(f"{base}/performance/", query).json()
        decimals = comparison["display_units"]["hourly_decimals"]
        unit_scale = Decimal(1000) if comparison["display_units"]["energy"] == "kWh" else Decimal(1)
        hourly_quantum = (Decimal(10) ** -decimals) / unit_scale
        daylight_keys: list[tuple[datetime, datetime]] = []
        for hour in comparison["days"][0]["hours"]:
            key = (
                datetime.fromisoformat(hour["start"]).astimezone(UTC),
                datetime.fromisoformat(hour["end"]).astimezone(UTC),
            )
            daylight_keys.append(key)
            assert hour["forecast_energy_mwh"] == rounded_mwh(
                selected_intervals[key], quantum=hourly_quantum
            )
        expected_daylight = sum((selected_intervals[key] for key in daylight_keys), Decimal(0))
        assert float(expected_daylight) == pytest.approx(expected)
        rp.outage(start, start + timedelta(hours=1), recorded_at=now, effect="unknown")
        dirty = client.get(f"{base}/forecast/", {"date": target.isoformat()}).json()
        assert dirty["result"]["energy_mwh"] == pytest.approx(expected)
        export = client.get(f"{base}/performance/export/", query)
        assert export.status_code == 200
        workbook = load_workbook(BytesIO(export.content))
        try:
            hours_sheet = workbook["Hours"]
            workbook_values = [
                Decimal(str(val)) / unit_scale
                for row in hours_sheet.iter_rows(min_row=2, values_only=True)
                if isinstance(val := row[3], int | float | Decimal)
            ]
        finally:
            workbook.close()
        assert len(workbook_values) == len(daylight_keys)
        for cell_val, key in zip(workbook_values, daylight_keys, strict=True):
            assert float(cell_val) == pytest.approx(float(selected_intervals[key]))
        assert float(sum(workbook_values, Decimal(0))) == pytest.approx(float(expected_daylight))


def test_exhausted_tail_sibling_leaves_the_unaffected_original_as_the_only_candidate(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from unittest.mock import patch

    from pyracast.local_time import local_day_bounds
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    rp, target, x, y = _make_two_candidates(monkeypatch, settings)
    now = LIVE_SLOT + timedelta(days=5)
    start, end = local_day_bounds(FIRST - timedelta(days=31), rp.system.region.timezone)
    rp.outage(start, end, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(now)
    state = ForecastUpdateState.objects.get(plant=rp.plant, call_scope="ahead")
    assert state.slot_at == x.slot_at
    with patch("pyracast.method_forecasts.issue.forecast", side_effect=TimeoutError):
        for _ in range(5):
            rp.at(now)
            deliver_forecast_update(state.pk, bypass_admission=True)
            state.refresh_from_db()
            now = state.available_at
    assert state.status == "failed"
    assert not MethodIssueVersion.objects.exists()
    options = issue_options(rp.plant.pk, [target], known_by=now, today=now.date()).by_day[target]
    assert [option.forecast_id for option in options] == [y.pk]


def test_past_day_keeps_as_issued_until_refusal_settles_then_excludes_refused_candidate(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_scope import due_call_keys
    from pyracast.plants.capacity import Row
    from pyracast.plants.models import MethodIssueVersion, Plant
    from tests.support.method_issues import TRACKING_ARRAYS

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    target = FIRST + timedelta(days=1)
    slot_a = LIVE_SLOT
    slot_b = LIVE_SLOT + timedelta(days=1)
    for day in (*HISTORY_DAYS, date(2026, 11, 28)):
        rp.meters(
            day, kind="realtime_generation", value="20", collected_at=slot_a - timedelta(hours=1)
        )
    rp.named_runs(FIRST, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(target, (Member.ICON_GLOBAL, Member.GFS), slot_a - timedelta(hours=1))
    rp.named_runs(
        target + timedelta(days=1), (Member.ICON_GLOBAL, Member.GFS), slot_b - timedelta(hours=1)
    )
    rp.morning(slot_a)
    rp.capacity(
        (
            Row(1, date(2026, 11, 26), 70, 92, arrays=TRACKING_ARRAYS),
            Row(2, date(2026, 11, 30), 76, 100, arrays=TRACKING_ARRAYS),
        ),
        slot_b - timedelta(minutes=30),
    )
    rp.morning(slot_b)
    x = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_a)
    y = MethodIssue.objects.get(plant=rp.plant, target_date=target, slot_at=slot_b)

    now = LIVE_SLOT + timedelta(days=5)
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=now)
    rp.plant.refresh_from_db()
    assert not MethodIssueVersion.objects.exists()

    before_sweep = issue_options(
        rp.plant.pk,
        [target],
        known_by=now,
        today=now.date(),
        extra_pending_calls=lambda: due_call_keys(rp.plant, now, target_dates=(target,)),
    ).by_day[target]
    assert {option.forecast_id for option in before_sweep} == {x.pk, y.pk}

    reconcile_forecast_updates(now)
    after_sweep = issue_options(rp.plant.pk, [target], known_by=now, today=now.date()).by_day[
        target
    ]
    assert [option.forecast_id for option in after_sweep] == [y.pk]

    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=now)
    rp.plant.refresh_from_db()
    dirty_after_settle = issue_options(
        rp.plant.pk,
        [target],
        known_by=now,
        today=now.date(),
        extra_pending_calls=lambda: due_call_keys(rp.plant, now, target_dates=(target,)),
    ).by_day[target]
    assert [option.forecast_id for option in dirty_after_settle] == [y.pk]


def test_dirty_past_day_with_prior_versions_keeps_coherent_versions_while_new_update_is_pending(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.local_time import local_day_bounds
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
    from pyracast.method_forecasts.forecast_update_scope import due_call_keys
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    rp, target, x, y = _make_two_candidates(monkeypatch, settings)
    start, end = local_day_bounds(target, rp.system.region.timezone)
    t1 = LIVE_SLOT + timedelta(days=5)
    rp.outage(start, end, recorded_at=t1, effect="reduced_capacity", panels_mw=60)
    reconcile_forecast_updates(t1)
    rp.at(t1)
    for state in ForecastUpdateState.objects.filter(plant=rp.plant).order_by("pk"):
        deliver_forecast_update(state.pk, bypass_admission=True)
    v1_by_issue = {
        v.issue_id: v.pk for v in MethodIssueVersion.objects.filter(issue_id__in=(x.pk, y.pk))
    }
    assert set(v1_by_issue) == {x.pk, y.pk}

    t2 = t1 + timedelta(hours=1)
    rp.outage(start, end, recorded_at=t2, effect="reduced_capacity", panels_mw=40)
    rp.plant.refresh_from_db()
    pending = due_call_keys(rp.plant, t2, target_dates=(target,))
    assert isinstance(pending, dict)
    assert pending
    assert all(value == "pending" for value in pending.values())
    options = issue_options(
        rp.plant.pk,
        [target],
        known_by=t2,
        today=t2.date(),
        extra_pending_calls=lambda: pending,
    ).by_day[target]
    assert {option.forecast_id: option.version_id for option in options} == v1_by_issue
# Run once beside this change.
