from datetime import timedelta

import httpx
import pytest

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import HostedRun
from pyracast.method_forecasts.models import SlotPhase
from tests.support.morning import (
    DAY,
    DAYS,
    GATE_ICON,
    GFS,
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
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import verified_absence

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


@pytest.mark.parametrize("status", [401, 403])
def test_a_refused_key_finishes_from_held_weather_and_blocks_the_next_morning(
    morning: Morning, status: int
) -> None:
    morning.hold_previous()
    icon = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=33)
    gfs = hold_run(GFS, GATE_ICON, REFERENCE - TICK, missing=33)
    morning_version(morning)
    morning.transport(lambda _: httpx.Response(status))
    morning.cycle(REFERENCE + TICK)

    job = morning.job()
    assert (job.status, job.attempts, job.phase, job.key_refused) == (
        "succeeded",
        0,
        SlotPhase.WINDOW,
        True,
    )
    (request,) = morning.received
    assert is_gate(request, ICON)
    assert set(
        HostedRun.objects.filter(model__in=(ICON, GFS), run_time=GATE_ICON).values_list(
            "pk", "version"
        )
    ) == {(icon, 1), (gfs, 1)}
    assert {
        (run["member"], run["outcome"], run["requested"])
        for run in morning.checks().get(check_at=REFERENCE).runs
        if run["day"] == TOMORROW.isoformat() and run["member"] in (ICON, GFS)
    } == {(ICON, "key_refused", True), (GFS, "key_refused", False)}
    rows = list(morning.rows())
    assert [row.target_date for row in rows] == list(DAYS)
    code = "provider_authentication_failed" if status == 401 else "provider_access_denied"
    assert all(row.inputs["provider_outcomes"]["access"] == code for row in rows)
    for member in (ICON, GFS):
        assert (
            rows[1].inputs["target_runs"][member]["initialised_at"] == (GATE_ICON - DAY).isoformat()
        )

    morning.transport()
    new_reference = REFERENCE + DAY
    morning.cycle(new_reference + TICK)
    next_job = type(job).objects.get(plant=morning.plant, slot_at=new_reference)
    assert (next_job.status, next_job.key_refused) == ("succeeded", True)
    assert len(morning.received) == 0
    next_rows = morning.rows().filter(reference_at=new_reference)
    assert next_rows.count() == 3
    assert all(row.inputs["provider_outcomes"]["access"] == code for row in next_rows)


def test_redelivery_keeps_a_recorded_key_refusal_across_stages(morning: Morning) -> None:
    from pyracast.forecast_method.contract import MethodInput, MethodOutput
    from pyracast.method_forecasts import issue

    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(403))
    morning_version(morning)
    run = issue.forecast

    def interrupt_today(version: str, inputs: MethodInput) -> MethodOutput:
        if inputs.target_days == (TODAY,):
            raise SystemExit
        return run(version, inputs)

    morning.monkeypatch.setattr(issue, "forecast", interrupt_today)
    with pytest.raises(SystemExit):
        morning.cycle(REFERENCE + TICK)
    assert len(morning.received) == 1
    assert morning.job().key_refused
    assert morning.checks().count() == 0
    ahead = morning.rows().filter(target_date__gt=TODAY)
    assert ahead.count() == 2
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_access_denied" for row in ahead
    )

    morning.transport()
    morning_version(morning)
    morning.cycle(REFERENCE + TICK + LEASE)
    assert morning.received == []
    today = morning.rows().get(target_date=TODAY)
    assert today.status == "issued"
    assert today.inputs["provider_outcomes"]["access"] == "provider_access_denied"
    assert (morning.job().status, morning.job().attempts) == ("succeeded", 1)


def test_a_refused_key_with_one_held_member_records_no_figures(morning: Morning) -> None:
    hold_run(ICON, GATE_ICON - DAY, REFERENCE - DAY)
    morning.transport(lambda _: httpx.Response(401))
    morning.cycle(REFERENCE + TICK)

    job = morning.job()
    assert (job.status, job.attempts, job.key_refused) == ("succeeded", 0, True)
    assert len(morning.received) == 1
    rows = list(morning.rows())
    assert len(rows) == 3
    assert all(row.status == "too_few_members" for row in rows)
    assert all(
        (row.steps, row.payloads, row.outage_scenarios) == (None, None, None) for row in rows
    )


@pytest.mark.parametrize("status", [429, 503])
def test_a_temporary_failure_sets_the_cooldown_without_spending_an_attempt(
    morning: Morning, status: int
) -> None:
    morning.transport(lambda _: httpx.Response(status, headers={"Retry-After": "600"}))
    morning.cycle(REFERENCE + TICK)

    job = morning.job()
    assert (job.status, job.attempts, job.last_error) == ("retry", 0, "")
    assert job.available_at == WINDOW[1]
    assert job.requests_blocked_until == REFERENCE + TICK + timedelta(seconds=600)
    assert len(morning.received) == 1
    assert not morning.rows().exists()
    morning.cycle(WINDOW[1] + TICK)
    assert len(morning.received) == 1
    assert {row["outcome"] for row in morning.checks().get(check_at=WINDOW[1]).runs} == {
        "skipped_retry_after"
    }


def test_a_refusal_during_catch_up_alerts_without_replacing_issued_days(morning: Morning) -> None:
    from pyracast.method_forecasts.status import regions_with_weather_key_refusal
    from tests.support.morning import CATCH_UP, weather

    morning.hold_previous()
    morning_version(morning)
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, ICON) else weather(request)
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    original = list(morning.rows().values_list("pk", flat=True))
    assert len(original) == 3
    assert not regions_with_weather_key_refusal(REFERENCE).exists()

    morning.transport(lambda _: httpx.Response(403))
    morning.cycle(CATCH_UP[0] + TICK)
    assert len(morning.received) == 1
    job = morning.job()
    assert (job.status, job.key_refused) == ("succeeded", True)
    assert list(morning.rows().values_list("pk", flat=True)) == original
    assert list(regions_with_weather_key_refusal(REFERENCE)) == [morning.system.region.pk]
