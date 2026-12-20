from datetime import date, timedelta

import pytest
from django.apps import apps
from django.conf import LazySettings
from django.test import Client
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.hosted_weather.models import HostedRun, HostedRunWithdrawal
from pyracast.irradiance import local_day_bounds
from pyracast.orchestration.dispatcher import dispatch_cycle
from pyracast.orchestration.kinds import register_actors
from tests.support.forecast_replay import FIRST, replay_plant
from tests.support.method_issues import LIVE_SLOT

HISTORY_DAYS = (date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27))

pytestmark = pytest.mark.django_db(transaction=True)


def test_weather_withdrawal_records_refusal_keeps_previous_figure_and_shows_failed_on_ahead_only(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
) -> None:
    try:
        refusal_model = apps.get_model("plants", "MethodIssueRefusal")
        state_model = apps.get_model("plants", "ForecastUpdateState")
    except LookupError as error:
        raise AssertionError("Refusal/state models do not exist yet") from error

    rp = replay_plant(monkeypatch, settings)
    rp.register()
    for day in HISTORY_DAYS:
        rp.meters(day, kind="realtime_generation", value="20")
    rp.morning(LIVE_SLOT)
    issue = rp.issue_on(FIRST)
    orig_energy = issue.payloads["60"]["energy_mwh"]

    # Withdraw one of the issue's recorded weather runs.
    withdraw_at = LIVE_SLOT + timedelta(minutes=30)
    run = HostedRun.objects.get(pk=issue.inputs["weather_ids"][0])
    HostedRunWithdrawal.objects.create(
        run=run,
        withdrawn_at=withdraw_at,
        reason="Corrupted run",
    )

    # Trigger an outage edit on FIRST so the call is swept and attempted.
    save_at = LIVE_SLOT + timedelta(hours=1)
    start, end = local_day_bounds(FIRST, rp.system.region.timezone)
    rp.outage(start, end, recorded_at=save_at, effect="reduced_capacity", panels_mw=60.0)

    run_at = save_at + timedelta(minutes=1)
    rp.at(run_at)
    broker = StubBroker()
    actors = register_actors(broker)
    for _ in range(5):
        dispatch_cycle(actors, run_at)
        for queue in broker.queues.values():
            while True:
                try:
                    raw = queue.get_nowait()
                except Exception:
                    break
                msg = Message.decode(raw)
                actors[msg.actor_name].fn(*msg.args, **msg.kwargs)

    refusal = refusal_model.objects.get(issue=issue)
    assert refusal.reason == "weather_withdrawn"
    state = state_model.objects.get(
        plant=rp.plant, reference_at=issue.reference_at, slot_at=issue.slot_at
    )
    assert state.status == "refused"
    assert state.last_error == "weather_withdrawn"

    # On ahead horizon (FIRST >= today), Forecast reports failed and keeps previous figure.
    client = Client()
    client.force_login(rp.system.member)
    url = (
        f"/api/tenants/{rp.system.tenant.pk}/regions/{rp.system.region.pk}"
        f"/plants/{rp.plant.pk}/forecast/"
    )
    ahead = client.get(url, {"date": FIRST.isoformat()}).json()
    assert ahead["forecast_update"]["state"] == "failed"
    assert ahead["result"]["energy_mwh"] == pytest.approx(orig_energy)

    # On past horizon (two days later), failure is silent (state == "none").
    rp.at(save_at + timedelta(days=2))
    past = client.get(url, {"date": FIRST.isoformat()}).json()
    assert past["forecast_update"]["state"] == "none"
