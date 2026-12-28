from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.test import Client

from pyracast.local_time import local_day_bounds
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


def _client_get(rp: ReplayPlant, path: str, query: dict[str, str] | None = None) -> dict[str, Any]:
    client = Client()
    client.force_login(rp.system.member)
    base = f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}/plants/{rp.plant.pk}"
    resp = client.get(f"{base}/{path}", query or {})
    assert resp.status_code == 200, resp.content
    return dict(resp.json())


def test_forecast_api_as_issued_toggle_qp_interval_display_changed_and_saved_days(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)  # 2026-11-29

    # On today/tomorrow, right after saving a partial outage, forecast_update.state == "updating".
    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.at(save_at + timedelta(seconds=5))
    ahead_updating = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert "forecast_update" in ahead_updating, "forecast_update missing from PlantForecastOutput"
    assert ahead_updating["forecast_update"]["state"] == "updating"
    assert ahead_updating["forecast_update"]["late"] is False

    # Past 60 seconds without finishing, the server marks the update as late.
    rp.at(save_at + timedelta(seconds=65))
    ahead_late = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert ahead_late["forecast_update"]["state"] == "updating"
    assert ahead_late["forecast_update"]["late"] is True

    # While an earlier call is still running, a newer change resets the 60s wait from dirty_since.
    from uuid import uuid4

    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.plants.models import ForecastUpdateState, Plant

    reconcile_forecast_updates(save_at)
    ForecastUpdateState.objects.filter(plant=rp.plant).update(
        status="running",
        lease_token=uuid4(),
        lease_expires_at=save_at + timedelta(minutes=5),
        due_since=save_at,
    )
    second_change_at = save_at + timedelta(seconds=55)
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=second_change_at)
    rp.at(save_at + timedelta(seconds=65))
    after_second = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert after_second["forecast_update"]["state"] == "updating"
    assert after_second["forecast_update"]["late"] is False
    rp.at(second_change_at + timedelta(seconds=65))
    after_second_late = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert after_second_late["forecast_update"]["late"] is True
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=save_at)
    rp.at(save_at + timedelta(seconds=5))

    # Saved offline pages (GET .../days/) must NEVER expose "updating", only committed updated_at.
    saved = _client_get(rp, "days/")
    matching_day = next(d for d in saved["forecast"] if d["date"] == FIRST.isoformat())
    assert "updated_at" in matching_day
    assert matching_day["updated_at"] is None

    # Now commit a version whose figures differ from as-issued and verify past vs today+ behavior.
    version_model = apps.get_model("plants", "MethodIssueVersion")
    assert issue.payloads is not None
    modified = {
        k: {
            **v,
            "energy_mwh": float(v["energy_mwh"]) * 0.5,
            "daylight": {**v["daylight"], "energy_mwh": float(v["daylight"]["energy_mwh"]) * 0.5},
            "intervals": [
                {
                    **row,
                    "energy_mwh": float(row["energy_mwh"]) * 0.5
                    if row.get("energy_mwh") is not None
                    else None,
                    "mean_power_mw": float(row["mean_power_mw"]) * 0.5
                    if row.get("mean_power_mw") is not None
                    else None,
                }
                for row in v["intervals"]
            ],
        }
        for k, v in issue.payloads.items()
    }
    committed = save_at + timedelta(minutes=2)
    version_model.objects.create(
        issue=issue,
        plant=rp.plant,
        capacity=issue.capacity,
        version_number=1,
        call_fingerprint="a" * 64,
        day_fingerprint="b" * 64,
        incident_revision_ids=[],
        reason="outage_record",
        calculated_at=save_at + timedelta(minutes=1),
        committed_at=committed,
        inputs=issue.inputs,
        diagnostics=issue.diagnostics,
        payloads=modified,
        steps=issue.steps,
        stages=issue.stages,
    )
    from pyracast.plants.models import Plant

    Plant.objects.filter(pk=rp.plant.pk).update(forecast_updates_dirty_since=None)

    # Read on past day (FIRST is now past when now = FIRST + 2 days).
    past_read_at = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    rp.at(past_read_at)
    past_current = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert past_current["forecast_update"]["state"] == "updated"
    assert past_current["forecast_update"]["as_issued_available"] is True
    assert past_current["forecast_update"]["showing_as_issued"] is False
    assert past_current["result"]["energy_mwh"] == pytest.approx(modified["60"]["energy_mwh"])

    past_as_issued = _client_get(rp, "forecast/", {"date": FIRST.isoformat(), "as_issued": "true"})
    assert past_as_issued["forecast_update"]["showing_as_issued"] is True
    assert past_as_issued["result"]["energy_mwh"] == pytest.approx(
        issue.payloads["60"]["energy_mwh"]
    )


def test_empty_capacity_revision_preserves_dirty_debt_until_a_valid_revision(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    from dataclasses import replace

    from pyracast.method_forecasts.forecast_update_impact import incident_forecast_impact
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.plants.capacity import capacity_rows
    from pyracast.plants.models import ForecastUpdateState, PlantCapacity

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    rp.morning()
    start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    now = LIVE_SLOT + timedelta(hours=1)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    cap = rp.issue_on(FIRST).capacity
    PlantCapacity.objects.create(
        plant=rp.plant,
        revision=cap.revision + 1,
        origin=cap.origin,
        actor=rp.system.admin,
        recorded_at=now,
    )
    ForecastUpdateState.objects.filter(plant=rp.plant).delete()
    impact = incident_forecast_impact(rp.plant, (), (), now)
    assert impact.updating_days == 0
    query = {"date": FIRST.isoformat()}
    result = _client_get(rp, "forecast/", query)
    assert result["forecast_update"]["state"] == "failed"
    reconcile_forecast_updates(now)
    reconcile_forecast_updates(now)
    rp.plant.refresh_from_db()
    assert rp.plant.forecast_updates_dirty_since == now
    assert not ForecastUpdateState.objects.filter(plant=rp.plant).exists()
    assert caplog.text.count("forecast_update_unassessable") == 1
    later = now + timedelta(minutes=1)
    rp.at(later)
    first, *rest = capacity_rows(cap)
    assert first.export_limit_mw is not None
    rp.capacity((replace(first, export_limit_mw=first.export_limit_mw - 1), *rest), later)
    assert _client_get(rp, "forecast/", query)["forecast_update"]["state"] == "updating"
    reconcile_forecast_updates(later)
    rp.plant.refresh_from_db()
    assert type(rp.plant).objects.get(pk=rp.plant.pk).forecast_updates_dirty_since is None
    assert ForecastUpdateState.objects.filter(plant=rp.plant, call_scope="ahead").exists()


def test_out_of_range_horizon_refuses_only_its_own_call(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
    from pyracast.plants.models import ForecastUpdateState, MethodIssueRefusal
    from tests.support.forecast_replay import rewrite

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    rp.morning()
    row = rp.issue_on(FIRST)
    rewrite(row, inputs={**row.inputs, "target_days": [*row.inputs["target_days"], "9999-12-31"]})
    start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    now = LIVE_SLOT + timedelta(hours=1)
    rp.outage(start, None, recorded_at=now, effect="reduced_capacity", panels_mw=60)
    result = _client_get(rp, "forecast/", {"date": FIRST.isoformat()})
    assert result["forecast_update"]["state"] == "failed"
    reconcile_forecast_updates(now)
    assert MethodIssueRefusal.objects.get(issue=row).reason == "inputs_mismatched"
    assert ForecastUpdateState.objects.get(plant=rp.plant, call_scope="today").status == "pending"
