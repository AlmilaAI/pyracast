import httpx
import pytest

from tests.support.morning import (
    AFTER,
    GATE_ICON,
    ICON,
    TICK,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("unit_kept", [True, False], ids=["nulls", "undefined"])
@pytest.mark.parametrize("column", ["cloud_cover_high", "direct_radiation", "wind_speed_10m"])
def test_a_run_without_an_unused_column_serves_the_morning(
    morning: Morning, column: str, unit_kept: bool
) -> None:
    morning.hold_previous()
    morning_version(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        response = weather(request)
        if not is_gate(request, ICON):
            return response
        data = response.json()
        data["hourly"][column] = [None] * len(data["hourly"]["time"])
        if not unit_kept:
            data["hourly_units"][column] = "undefined"
        return httpx.Response(200, json=data)

    morning.transport(answer)
    for check in WINDOW:
        morning.cycle(check + TICK)
    used = morning.rows().filter(target_date=AFTER).last()
    assert used
    assert used.inputs["target_runs"][ICON]["initialised_at"] == GATE_ICON.isoformat()
    assert sum(is_gate(request, ICON) for request in morning.received) == 1


@pytest.mark.parametrize(
    ("column", "values"),
    [
        ("shortwave_radiation", None),
        ("direct_normal_irradiance", None),
        ("diffuse_radiation", None),
        ("wind_speed_10m", [None]),
    ],
    ids=["global", "direct", "diffuse", "unused-but-cut-short"],
)
def test_a_run_without_a_used_column_or_cut_short_is_refused(
    morning: Morning, column: str, values: list[None] | None
) -> None:
    morning.hold_previous()
    morning_version(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        response = weather(request)
        if not is_gate(request, ICON):
            return response
        data = response.json()
        del data["hourly"][column]
        del data["hourly_units"][column]
        if values:
            data["hourly"][column] = values
        return httpx.Response(200, json=data)

    morning.transport(answer)
    for check in WINDOW:
        morning.cycle(check + TICK)
    used = morning.rows().filter(target_date=AFTER).last()
    assert used
    assert used.inputs["target_runs"][ICON]["initialised_at"] != GATE_ICON.isoformat()
