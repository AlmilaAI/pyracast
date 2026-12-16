from datetime import timedelta
from decimal import Decimal

import pytest
from django.conf import LazySettings

from pyracast.hosted_weather.contracts import evidence_values
from pyracast.hosted_weather.models import HostedRun, HostedRunAvailability, HostedRunEvidence
from pyracast.method_forecasts.inputs import prepare_recorded_issue, recorded_inputs_match
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.method_forecasts.retrospective_runtime import compute_retrospective
from tests.support.forecast_replay import READ_AT, replay_plant
from tests.support.invariants import stored_again
from tests.support.method_issues import LIVE_SLOT, capacity_of

pytestmark = pytest.mark.django_db(transaction=True)


def test_replay_never_widens_a_forged_weather_pin(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    replay.register()
    replay.morning()
    replay.at(READ_AT)
    result = compute_retrospective(
        replay.plant,
        replay.facts,
        capacity_of(replay.plant),
        LIVE_SLOT + timedelta(minutes=1),
        READ_AT,
        lambda: 0,
    )
    (issue,) = result.rows
    issue.save()
    assert recorded_inputs_match(issue, prepare_recorded_issue(issue))
    assert issue.pk in verified_plan_replays(issue.plant_id, {issue.pk})
    pins = issue.inputs["weather_ids"]
    target = next(iter(issue.inputs["target_runs"].values()))
    original = target["id"]
    for version, damage in enumerate(
        ("contract", "point", "mode", "evidence", "availability", "late", "altitude", "gap"), 2
    ):
        row = HostedRun.objects.get(pk=original)
        row.pk = None
        row.version = version
        if damage == "point":
            row.latitude += Decimal("0.01")
        if damage == "mode":
            row.mode = "free"
        if damage == "altitude":
            row.elevation_m = 50000
        if damage == "gap":
            row.ghi = [None] * row.hour_count
        row.save(force_insert=True)
        if damage != "evidence":
            values = evidence_values(row, received_at=row.fetched_at)
            if damage == "contract":
                values["contract_sha256"] = "f" * 64
            HostedRunEvidence.objects.create(run=row, **values)
        if damage != "availability":
            HostedRunAvailability.objects.create(
                run=row, available_at=READ_AT + timedelta(seconds=int(damage == "late"))
            )
        target["id"] = row.pk
        issue.inputs["weather_ids"] = sorted(row.pk if pk == original else pk for pk in pins)
        stored_again(issue)
        prepared = prepare_recorded_issue(issue)
        replay_pins = prepared.manifest["weather_ids"]
        assert isinstance(replay_pins, list)
        assert original not in replay_pins
        assert not recorded_inputs_match(issue, prepared), damage
        assert not verified_plan_replays(issue.plant_id, {issue.pk}), damage


def test_mixed_cutoff_batch_replay_respects_withdrawal_knowledge_time(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from pyracast.orchestration.weather_withdrawal import (
        preview_run_withdrawal,
        withdraw_hosted_run,
    )

    from pyracast.accounts.authorization import Platform

    replay = replay_plant(monkeypatch, settings)
    replay.register()
    replay.morning()
    ids = set()
    for offset in (1, 2):
        moment = READ_AT + timedelta(minutes=offset)
        replay.at(moment)
        result = compute_retrospective(
            replay.plant,
            replay.facts,
            capacity_of(replay.plant),
            LIVE_SLOT + timedelta(minutes=offset),
            moment,
            lambda: 0,
        )
        (issue,) = result.rows
        issue.save()
        ids.add(issue.pk)
        assert recorded_inputs_match(issue, prepare_recorded_issue(issue))
        if offset == 1:
            run_id = next(iter(issue.inputs["target_runs"].values()))["id"]
            access = Platform(replay.system.admin)
            now = moment + timedelta(seconds=1)
            preview = preview_run_withdrawal(access, run_id, now=now)
            withdraw_hosted_run(
                access, run_id, reason="Unreliable sensor", preview_token=preview.token, now=now
            )
        else:
            assert run_id not in issue.inputs["weather_ids"]
    assert set(verified_plan_replays(replay.plant.pk, ids)) == ids
