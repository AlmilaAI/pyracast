from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings

from pyracast.forecast_method.contract import Member
from pyracast.plants.issued_forecasts import issue_options
from pyracast.plants.models import MethodIssue
from tests.support.forecast_replay import FIRST, ReplayPlant, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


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
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today)[target]
    assert len(opts) == 2
    by_id = {opt.forecast_id: opt for opt in opts}
    assert by_id[issue_b.pk].energy_mwh == pytest.approx(orig_b_total)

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
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today)[target]
    assert len(opts) == 2
    by_id = {opt.forecast_id: opt for opt in opts}
    assert by_id[issue_b.pk].energy_mwh == pytest.approx(orig_b_total * 0.5)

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
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today)[target]
    by_id = {opt.forecast_id: opt for opt in opts}
    assert by_id[issue_b.pk].energy_mwh == pytest.approx(orig_b_total * 0.5)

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
    opts = issue_options(rp.plant.pk, [target], known_by=read_at, today=today)[target]
    assert [opt.forecast_id for opt in opts] == [issue_b.pk]
    assert opts[0].energy_mwh == pytest.approx(orig_b_total * 0.25)
