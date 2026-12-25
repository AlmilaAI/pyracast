import json
from collections import Counter
from datetime import datetime
from io import StringIO

import httpx
import pytest

from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRun, MorningOpportunity, WeatherPurchaseAttempt
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.runtime import deliver_method_issue
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    GATE_ICON,
    ICON,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


def test_recovered_run_serves_today_and_preserves_the_original_forecast_inputs(
    morning: Morning,
) -> None:
    from django.core.management import call_command

    morning_version(morning)
    morning.transport(
        lambda request: (
            weather(request, missing=9)
            if is_gate(request, ICON) and morning.now < WINDOW[1]
            else weather(request)
        )
    )
    morning.cycle(REFERENCE + TICK)
    first = HostedRun.objects.get(model=ICON, run_time=GATE_ICON, version=1)
    ahead = list(morning.rows().values("pk", "target_date", "inputs", "payloads"))
    assert [row["target_date"] for row in ahead] == [TOMORROW, AFTER]
    assert all(
        (entry["id"], entry["sha256"]) == (first.pk, first.sha256)
        for row in ahead
        for entry in (row["inputs"]["target_runs"][ICON],)
    )
    assert len([r for r in morning.received if is_gate(r, ICON)]) == 1

    morning.cycle(WINDOW[1] + TICK)
    today = morning.rows().get(target_date=TODAY)
    version = HostedRun.objects.get(model=ICON.value, run_time=GATE_ICON, version=2)
    chosen = today.inputs["target_runs"][ICON]
    assert (chosen["id"], chosen["sha256"]) == (version.pk, version.sha256)
    initial = HostedRun.objects.get(pk=first.pk)
    assert (initial.version, initial.sha256) == (1, first.sha256)
    assert (
        list(
            morning.rows()
            .exclude(target_date=TODAY)
            .values("pk", "target_date", "inputs", "payloads")
        )
        == ahead
    )
    assert len([r for r in morning.received if is_gate(r, ICON)]) == 2
    out = StringIO()
    call_command(
        "forecast_method_status",
        username=morning.system.admin.username,
        plant_id=morning.plant.pk,
        export_inputs=REFERENCE,
        stdout=out,
    )
    assert json.loads(out.getvalue())["digests_equal"] is True


@pytest.mark.parametrize("status", [200, 400, 503])
def test_a_partial_run_gets_at_most_one_request_per_road_and_check(
    morning: Morning, status: int
) -> None:
    morning_version(morning)
    first = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=33)

    def answer(request: httpx.Request) -> httpx.Response:
        if not is_gate(request, ICON):
            return weather(request)
        return weather(request, missing=33) if status == 200 else httpx.Response(status)

    morning.transport(answer)
    roads = 2 if status == 503 else 1
    for index, check in enumerate((*WINDOW, CATCH_UP[0]), 1):
        morning.cycle(check + TICK)
        asked = Counter(r.url.host for r in morning.received if is_gate(r, ICON))
        assert list(asked.values()) == [index] * roads
    versions = list(
        HostedRun.objects.filter(model=ICON.value, run_time=GATE_ICON)
        .order_by("version")
        .values_list("pk", "version")
    )
    assert versions[0] == (first, 1)
    assert versions == [(first, 1)]
    if status == 200:
        receipts = WeatherPurchaseAttempt.objects.filter(stored_run_id=first).order_by("generation")
        assert list(receipts.values_list("outcome", "armed_at")) == [
            ("reused_equal", at + TICK) for at in (*WINDOW, CATCH_UP[0])
        ]
        assert receipts.latest("generation").item.last_confirmed_fetched_at == CATCH_UP[0] + TICK
    else:
        record = morning.checks().get(check_at=WINDOW[1])
        expected = "refused_400" if status == 400 else "transient"
        assert {row["outcome"] for row in record.runs if row["requested"]} == {expected}


def test_a_recovery_outside_the_request_budget_leaves_the_held_run_intact(
    morning: Morning,
) -> None:
    first = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=33)
    morning.transport()
    morning_version(morning)
    queue = morning.cycle(REFERENCE + TICK, deliver=False)
    assert queue["method"] == [MorningOpportunity.objects.get().pk, morning.job().pk]
    elapsed = iter((0.0,))
    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity

    deliver_morning_opportunity(queue["method"][0], monotonic=lambda: next(elapsed, 40.0))
    deliver_method_issue(morning.job().pk)
    assert not morning.received
    assert list(
        HostedRun.objects.filter(model=ICON.value, run_time=GATE_ICON).values_list("pk", "version")
    ) == [(first, 1)]
    job = morning.job()
    assert (job.status, job.attempts, job.available_at) == ("retry", 0, WINDOW[1])
    record = morning.checks().get(check_at=REFERENCE)
    assert {(run["outcome"], run["requested"]) for run in record.runs} == {
        ("held", False),
        ("transient", False),
    }


def test_a_gap_outside_a_runs_coverage_is_settled_without_a_refetch(morning: Morning) -> None:
    from pyracast.forecast_method.contract import Site
    from pyracast.method_forecasts import assemble, fetching

    member = Member.IFS025
    run = gate_run(member, REFERENCE)
    hold_run(member, run, REFERENCE - TICK)
    edge = run + 3 * DAY
    daylight = assemble.daylight_starts

    def daylight_with_gap(site: Site, starts: tuple[datetime, ...]) -> frozenset[datetime]:
        return daylight(site, starts) | ({edge} & set(starts))

    morning.monkeypatch.setattr(assemble, "daylight_starts", daylight_with_gap)
    morning.monkeypatch.setattr(fetching, "daylight_starts", daylight_with_gap)
    morning_version(morning)
    morning.transport()
    morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 3
    assert not any(is_gate(request, member) for request in morning.received)
    assert any(
        record["member"] == member and record["outcome"] == "permanent_gap"
        for record in morning.checks().get(check_at=REFERENCE).runs
    )
    assert morning.rows().filter(target_date=AFTER, slot_at=REFERENCE, status="issued").exists()
    assert morning.job().status == "succeeded"
    assert HostedRun.objects.filter(model=member.value, run_time=run).count() == 1
# Run once beside this change.
