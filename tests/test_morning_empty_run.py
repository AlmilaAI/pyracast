import httpx
import pytest

from pyracast.background.deadlines import LEASE
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.hosted_weather import recorded_history
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    DAYS,
    GATE_ICON,
    ICON,
    REFERENCE,
    TICK,
    WINDOW,
    Morning,
    is_gate,
    is_previous,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import empty_run

IRRADIANCE = "direct_normal_irradiance"


def icon_answer(request: httpx.Request, shape: str) -> httpx.Response:
    data = empty_run(
        recorded_history(request).json(), columns="absent" if shape == "absent" else "null"
    )
    if shape == "has-value":
        data["hourly"][IRRADIANCE][0] = 0
    elif shape == "non-list":
        data["hourly"][IRRADIANCE] = None
    elif shape == "short":
        data["hourly"][IRRADIANCE].pop()
    elif shape == "mixed":
        data["hourly_units"][IRRADIANCE] = "W/m²"
    elif shape == "mixed-missing":
        data["hourly"].pop(IRRADIANCE)
    elif shape == "missing-unit":
        data["hourly_units"].pop(IRRADIANCE)
    elif shape == "time-axis":
        data["hourly"]["time"].pop()
    return httpx.Response(200, json=data)


@pytest.mark.parametrize(
    ("shape", "code"),
    [
        ("absent", "provider_run_empty"),
        ("null", "provider_run_empty"),
        ("mixed-missing", "provider_run_empty"),
        ("has-value", "invalid_provider_schema"),
        ("non-list", "invalid_provider_schema"),
        ("short", "invalid_provider_schema"),
        ("mixed", "invalid_provider_schema"),
        ("missing-unit", "invalid_provider_schema"),
        ("time-axis", "invalid_provider_schema"),
    ],
)
def test_announced_run_requires_exact_missing_shape(shape: str, code: str) -> None:
    with pytest.raises(OpenMeteoError, match=code) as failure:
        fetch_run(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            Point(39, 35),
            GATE_ICON,
            HourWindow(GATE_ICON, GATE_ICON + 3 * DAY),
            now=lambda: REFERENCE,
            transport=httpx.MockTransport(lambda request: icon_answer(request, shape)),
        )
    assert failure.value.code == code
    assert not failure.value.retryable
    assert failure.value.status_code is None
    assert failure.value.retry_after_seconds is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(
    ("shape", "outcome", "late"), [("null", "empty", True), ("has-value", "invalid", False)]
)
def test_morning_distinguishes_an_empty_run_and_can_recover_it(
    morning: Morning, shape: str, outcome: str, late: bool
) -> None:
    morning.hold_previous()
    morning_version(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON) and morning.now < CATCH_UP[0]:
            return icon_answer(request, shape)
        return weather(request)

    morning.transport(answer)
    for check in WINDOW:
        morning.cycle(check + TICK)

    final_check = morning.checks().get(check_at=WINDOW[-1])
    assert len(morning.received) == 8
    assert is_previous(morning.received[-1])
    assert final_check.late_days == ([day.isoformat() for day in DAYS] if late else [])
    assert final_check.issued[-1]["fallbacks"] == {ICON.value: outcome}
    assert {
        (run["outcome"], run["requested"])
        for run in final_check.runs
        if run["member"] == ICON and run["run"] == GATE_ICON.isoformat()
    } == {(outcome, True)}
    assert (
        morning.rows().get(target_date=AFTER).inputs["target_runs"][ICON]["initialised_at"]
        == "2026-12-02T18:00:00+00:00"
    )

    morning.cycle(CATCH_UP[0] + TICK)
    assert len(morning.received) == 9
    assert is_gate(morning.received[-1], ICON)
    recovered = morning.rows().get(target_date=AFTER, slot_at=CATCH_UP[0])
    assert recovered.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize(("shape", "outcome"), [("null", "empty"), ("has-value", "invalid")])
def test_reclaimed_final_check_preserves_the_last_response(
    morning: Morning, shape: str, outcome: str
) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(
        lambda request: icon_answer(request, shape) if is_gate(request, ICON) else weather(request)
    )
    for check in WINDOW[:-1]:
        morning.cycle(check + TICK)

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    started = WINDOW[-1] + TICK
    with pytest.raises(SystemExit):
        morning.cycle(started)
    assert not morning.checks().filter(check_at=WINDOW[-1]).exists()

    morning.transport()
    morning.cycle(started + LEASE)
    assert not morning.received
    final_check = morning.checks().get(check_at=WINDOW[-1])
    expected_late = [day.isoformat() for day in DAYS] if outcome == "empty" else []
    assert final_check.late_days == expected_late
    assert {
        (run["outcome"], run["requested"])
        for run in final_check.runs
        if run["member"] == ICON and run["run"] == GATE_ICON.isoformat()
    } == {(outcome, False)}
