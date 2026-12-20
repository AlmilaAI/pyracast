import json
from datetime import date, timedelta
from io import StringIO

import pytest
from django.conf import LazySettings
from django.core.management import call_command

from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import ForecastUpdateState, MethodIssueRefusal, MethodIssueVersion
from tests.support.forecast_replay import replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_rehearse_forecast_updates_runs_zero_spend_and_rolls_back_all_writes(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)

    save_at = LIVE_SLOT + timedelta(hours=1)
    today_start, _ = local_day_bounds(LIVE_SLOT.date(), rp.system.region.timezone)
    rp.outage(today_start, None, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)
    rp.at(save_at + timedelta(minutes=1))

    def forbid_weather(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Rehearsal must never call weather providers")

    monkeypatch.setattr("httpx.Client.send", forbid_weather)

    out = StringIO()
    call_command(
        "rehearse_forecast_updates",
        "--plant-id",
        str(rp.plant.pk),
        "--json",
        stdout=out,
    )
    report = json.loads(out.getvalue())
    assert report["plant_id"] == rp.plant.pk
    assert report["rehearsed_action"].startswith("close_open_partial:")
    assert report["rolled_back"] is True
    assert report["sweep_ms"] >= 0
    assert report["queued_calls"] >= 1
    assert report["forward_calls"] + report["background_calls"] == report["queued_calls"]
    assert report["versions_written"] >= 1
    assert report["refusals_written"] == 0
    assert report["failed_calls"] == 0
    assert report["total_replay_ms"] >= 0
    assert report["mean_call_ms"] >= 0

    # Everything committed during rehearsal must have rolled back cleanly.
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 0
    assert MethodIssueRefusal.objects.filter(plant=rp.plant).count() == 0
    assert ForecastUpdateState.objects.filter(plant=rp.plant).count() == 0


def test_rehearse_forecast_updates_synthesises_partial_outage_when_none_open(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    rp.at(LIVE_SLOT + timedelta(hours=1))

    out = StringIO()
    call_command(
        "rehearse_forecast_updates",
        "--plant-id",
        str(rp.plant.pk),
        "--backdate-days",
        "2",
        stdout=out,
    )
    text = out.getvalue()
    assert f"Plant {rp.plant.pk} (synthetic_partial:" in text
    assert "rolled back" in text
    assert MethodIssueVersion.objects.filter(plant=rp.plant).count() == 0
    assert ForecastUpdateState.objects.filter(plant=rp.plant).count() == 0
