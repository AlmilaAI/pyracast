from datetime import date, timedelta

import httpx
import pytest
from django.conf import LazySettings
from django.urls import reverse

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import HostedRun, WeatherIncident
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from tests.support.api import verified_admin
from tests.support.method_issues import for_days
from tests.support.morning import (
    CATCH_UP,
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
def test_a_refused_key_forecasts_from_held_weather_and_asks_once_in_two_mornings(
    morning: Morning, status: int
) -> None:
    morning.hold_previous()
    icon = hold_run(ICON, GATE_ICON, REFERENCE - TICK, missing=33)
    gfs = hold_run(GFS, GATE_ICON, REFERENCE - TICK, missing=33)
    morning_version(morning)
    morning.transport(lambda _: httpx.Response(status))
    for at in WINDOW:
        assert not morning.rows().exists()
        morning.cycle(at + TICK)

    job = morning.job()
    assert (job.status, job.attempts, job.available_at) == ("retry", 0, CATCH_UP[0])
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
    for at in WINDOW:
        morning.cycle(at + DAY + TICK)
    assert len(morning.received) == 0
    next_rows = morning.rows().filter(reference_at=new_reference)
    assert next_rows.count() == 3
    assert all(row.inputs["provider_outcomes"]["access"] == code for row in next_rows)


def test_a_development_run_without_a_key_says_once_that_the_free_service_refused(
    morning: Morning, settings: LazySettings
) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    morning_version(morning)
    morning.transport(lambda _: httpx.Response(403))
    for at in WINDOW:
        morning.cycle(at + TICK)

    assert len(morning.received) == 1
    incident = WeatherIncident.objects.get()
    assert (incident.service.mode, incident.kind, incident.status) == (
        "free",
        "unknown_denial",
        "open",
    )
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_settings")).content.decode()
    assert "Resolve the open incident below." in page
    rows = list(morning.rows())
    assert len(rows) == len(DAYS)
    assert {row.inputs["provider_outcomes"]["access"] for row in rows} == {"provider_access_denied"}


def test_redelivery_keeps_a_recorded_key_refusal_across_stages(morning: Morning) -> None:
    from pyracast.forecast_method.contract import MethodOutput
    from pyracast.method_forecasts import issue

    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(403))
    morning_version(morning)
    run = issue.forecast

    def interrupt_today(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        if inputs.target_days == (TODAY,):
            raise SystemExit
        return run(calculation, prepared, asked)

    morning.monkeypatch.setattr(issue, "forecast", interrupt_today)
    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    assert len(morning.received) == 1
    assert morning.checks().count() == 0
    ahead = morning.rows().filter(target_date__gt=TODAY)
    assert ahead.count() == 2
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_access_denied" for row in ahead
    )

    morning.transport()
    morning_version(morning)
    morning.cycle(WINDOW[-1] + TICK + LEASE)
    assert morning.received == []
    today = morning.rows().get(target_date=TODAY)
    assert today.status == "issued"
    assert today.inputs["provider_outcomes"]["access"] == "provider_access_denied"
    assert (morning.job().status, morning.job().attempts) == ("retry", 0)


def test_a_refused_key_with_one_held_member_records_no_figures(morning: Morning) -> None:
    hold_run(ICON, GATE_ICON - DAY, REFERENCE - DAY)
    morning.transport(lambda _: httpx.Response(401))
    morning.cycle(WINDOW[-1] + TICK)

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


def test_a_refusal_during_catch_up_keeps_the_issued_days(morning: Morning) -> None:
    from tests.support.morning import weather

    morning.hold_previous()
    morning_version(morning)
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, ICON) else weather(request)
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    original = list(morning.rows().values_list("pk", flat=True))
    assert len(original) == 3

    morning.transport(lambda _: httpx.Response(403))
    for at in CATCH_UP:
        morning.cycle(at + TICK)
    assert len(morning.received) == 1
    assert morning.job().status == "succeeded"
    assert list(morning.rows().values_list("pk", flat=True)) == original
