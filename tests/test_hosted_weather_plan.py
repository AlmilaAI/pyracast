import hashlib
import json
import socket
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pyracast.openmeteo.series import Model
from tests.support.hosted_weather import FIXTURES, refuse_socket


@pytest.fixture(autouse=True)
def no_provider_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected"),
    [(39.004, 34.999, (39, 35)), (39.005, -35.005, (39.01, -35.01))],
)
def test_plant_point_rounds_to_a_hundredth_away_from_zero_at_midpoints(
    latitude: float, longitude: float, expected: tuple[float, float]
) -> None:
    from pyracast.hosted_weather.points import rounded_point

    point = rounded_point(latitude, longitude)
    assert (point.latitude, point.longitude) == expected


def test_full_history_covers_whole_utc_days_and_only_the_needed_run_cycles() -> None:
    from pyracast.hosted_weather.plan import SINGLE_RUNS_FROM, history_plan

    until = datetime(2026, 12, 1, 18, tzinfo=UTC)
    items = history_plan(date(2025, 11, 1), ZoneInfo("Europe/Istanbul"), until)
    runs = [item for item in items if item.kind == "single_run"]
    fixed = [item for item in items if item.kind == "fixed_24h"]

    assert len(items) == 2088
    assert len(runs) == 1464
    assert len(fixed) == 624
    assert len(set(items)) == len(items)
    assert (
        min(item.window.start for item in runs)
        == SINGLE_RUNS_FROM
        == datetime(2026, 4, 2, tzinfo=UTC)
    )
    assert max(item.window.start for item in runs) == until
    assert {item.window.start.hour for item in runs} == {0, 18}
    assert {item.model for item in runs if item.window.start.hour == 0} == set(Model)
    assert {item.model for item in runs if item.window.start.hour == 18} == {
        Model.ECMWF_IFS025,
        Model.ECMWF_AIFS025_SINGLE,
    }
    assert all(
        item.window.start == item.run_time
        and item.window.end - item.window.start == timedelta(hours=72)
        for item in runs
    )
    assert min(item.window.start for item in fixed) == datetime(2025, 10, 31, tzinfo=UTC)
    assert max(item.window.start for item in fixed) == datetime(2026, 4, 4, tzinfo=UTC)
    assert all(
        item.run_time is None
        and item.window.start.hour == 0
        and item.window.end - item.window.start == timedelta(days=1)
        for item in fixed
    )


def test_history_does_not_plan_initializations_after_the_cutoff() -> None:
    from pyracast.hosted_weather.plan import history_plan

    items = history_plan(date(2026, 4, 7), ZoneInfo("UTC"), datetime(2026, 4, 5, 17, tzinfo=UTC))
    assert [(item.window.start.hour, item.kind) for item in items] == [(0, "single_run")] * 4


def test_annual_history_buys_one_fixed_lead_for_each_model_and_day() -> None:
    from collections import Counter

    from pyracast.hosted_weather.plan import history_plan

    items = history_plan(
        date(2025, 12, 10), ZoneInfo("Europe/Istanbul"), datetime(2026, 12, 10, 8, tzinfo=UTC)
    )

    assert Counter(item.kind for item in items) == {"fixed_24h": 468, "single_run": 1516}


@pytest.mark.parametrize(
    "until",
    [
        pytest.param(datetime(2026, 4, 2, 2, tzinfo=ZoneInfo("Europe/Istanbul")), id="istanbul"),
        pytest.param(datetime(2026, 4, 2), id="naive"),
        pytest.param(datetime(2026, 4, 2, 0, 30, tzinfo=UTC), id="partial-hour"),
    ],
)
def test_history_requires_a_whole_utc_hour_for_the_cutoff(until: datetime) -> None:
    from pyracast.hosted_weather.plan import history_plan

    with pytest.raises(ValueError, match="whole UTC hour"):
        history_plan(date(2026, 4, 2), ZoneInfo("UTC"), until)


def test_the_recorded_public_answers_have_no_credential_and_fit_the_fixture_budget() -> None:
    recorded: dict[str, Any] = json.loads((FIXTURES / "manifest.json").read_bytes())
    files = {file.name: file.read_bytes() for file in FIXTURES.glob("*.json")}
    assert sum(map(len, files.values())) < 400_000
    assert set(recorded) == files.keys() - {"manifest.json"}
    for name, detail in recorded.items():
        assert b"apikey" not in files[name].lower()
        assert detail["params"]["latitude"] == "39.0"
        assert detail["params"]["longitude"] == "35.0"
        assert detail["sha256"] == hashlib.sha256(files[name]).hexdigest()
    assert b"apikey" not in files["manifest.json"].lower()
