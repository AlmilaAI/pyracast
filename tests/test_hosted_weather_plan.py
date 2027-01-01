import hashlib
import json
import socket
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pyracast.hosted_weather.plan import (
    feed_entry_plan,
    interval_plan,
    only_in_our_copy,
    ordinary_start,
)
from pyracast.openmeteo.series import Model
from tests.support.hosted_weather import FIXTURES, refuse_socket

ISTANBUL = ZoneInfo("Europe/Istanbul")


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


def test_entry_coordinates_and_publications_are_fixed_at_opening() -> None:
    from pyracast.hosted_weather.plan import DAY, feed_entry_plan, forward_published_items

    zone = ZoneInfo("Europe/Istanbul")
    opened = datetime(2026, 12, 14, 12, tzinfo=UTC)
    today = opened.astimezone(zone).date()
    with pytest.raises(ValueError, match="nonempty interval"):
        feed_entry_plan(today, today, zone, opened)
    items = feed_entry_plan(today - 365 * DAY, today, zone, opened)
    assert len(set(items)) == len(items) == 1992
    fixed = [item for item in items if item.kind == "fixed_24h"]
    assert len(fixed) == 113 * 4
    assert {item.window.start for item in fixed} == {
        datetime(2025, 12, 13, tzinfo=UTC) + offset * DAY for offset in range(113)
    }
    assert all(item.window.end == item.window.start + DAY for item in fixed)
    named = [item for item in items if item.kind == "single_run"]
    assert min(i.window.start for i in named) == datetime(2026, 4, 2, tzinfo=UTC)
    assert all(item.window.end == item.window.start + 3 * DAY for item in named)
    assert {i.model for i in named if i.window.start == opened - timedelta(hours=12)} == set(Model)
    assert not set(items).intersection(i for _, i in forward_published_items(opened, opened + DAY))
    after = opened + timedelta(hours=12)
    publications = forward_published_items(after, after + DAY)
    assert [at - after for at, _ in publications] == [
        timedelta(minutes=minute) for minute in (30, 120, 300, 330, 390, 480)
    ]
    for at, item in publications:
        assert forward_published_items(at - datetime.resolution, at) == ((at, item),)
        assert forward_published_items(at, at) == ()


def test_every_run_that_a_past_day_may_read_serves_a_day_before_today() -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.hosted_weather.plan import (
        DAY,
        EVENING_MODELS,
        history_plan,
        serves_a_day_before,
    )
    from pyracast.method_forecasts.gate import history_candidates, target_candidates
    from pyracast.method_forecasts.retrospective import day_ahead_slot

    zone = ZoneInfo("Europe/Istanbul")
    today = date(2026, 12, 31)
    bought = {
        (item.model.value, item.window.start): serves_a_day_before(today, item, zone)
        for item in history_plan(today - 30 * DAY, zone, datetime(2026, 12, 31, 20, tzinfo=UTC))
    }
    read = {
        (member.value, run)
        for back in range(1, 20)
        for slot in (day_ahead_slot(today - back * DAY),)
        for member in Member
        for run in (
            *target_candidates(member, slot.slot_at, slot.target_date).ordered,
            *(
                run
                for earlier in range(5)
                for run in history_candidates(
                    member, slot.slot_at, slot.target_date - earlier * DAY, slot.target_date
                )
            ),
        )
    }
    assert read & bought.keys()
    assert all(bought[key] for key in read & bought.keys())
    assert {run for run, needed in bought.items() if not needed} == {
        *((model.value, datetime(2026, 12, 30, tzinfo=UTC)) for model in EVENING_MODELS),
        *((model.value, datetime(2026, 12, 30, 18, tzinfo=UTC)) for model in EVENING_MODELS),
        *((model.value, datetime(2026, 12, 31, tzinfo=UTC)) for model in Model),
        *((model.value, datetime(2026, 12, 31, 18, tzinfo=UTC)) for model in EVENING_MODELS),
    }


@pytest.mark.parametrize(("local", "hours"), [(date(2026, 3, 29), 23), (date(2025, 10, 26), 25)])
def test_entry_covers_exact_utc_dates_over_clock_changes(local: date, hours: int) -> None:
    from pyracast.hosted_weather.plan import DAY, feed_entry_plan

    zone = ZoneInfo("Europe/Berlin")
    first = datetime.combine(local, datetime.min.time(), zone).astimezone(UTC)
    end = datetime.combine(local + DAY, datetime.min.time(), zone).astimezone(UTC)
    assert end - first == timedelta(hours=hours)
    items = feed_entry_plan(local, local + DAY, zone, end)
    assert {item.window.start.date() for item in items} == {local - DAY, local}
    assert len(items) == 8
    assert all(item.window.start < end and item.window.end > first for item in items)


def test_january_entry_excludes_the_new_local_day() -> None:
    from pyracast.hosted_weather.plan import DAY, feed_entry_plan

    end = date(2026, 1, 15)
    items = feed_entry_plan(
        end - 365 * DAY, end, ZoneInfo("Europe/Istanbul"), datetime(2026, 1, 15, 18, tzinfo=UTC)
    )
    assert len(items) == 366 * 4
    assert min(i.window.start for i in items) == datetime(2025, 1, 14, tzinfo=UTC)
    assert max(i.window.start for i in items) == datetime(2026, 1, 14, tzinfo=UTC)


def test_earlier_weather_has_two_days_lead_and_our_copy_until_named_runs_begin() -> None:
    first, april = date(2025, 11, 1), date(2026, 4, 4)
    items = interval_plan(first, april, ISTANBUL, datetime(2027, 1, 1, tzinfo=UTC))

    lead = [item for item in items if item.kind == "fixed_48h"]
    assert {item.model for item in lead} == {Model.ICON_GLOBAL, Model.GFS_GLOBAL}
    assert len(lead) == 2 * 92
    assert min(item.window.start for item in lead) == datetime(2026, 1, 1, tzinfo=UTC)
    assert max(item.window.start for item in lead) == datetime(2026, 4, 2, tzinfo=UTC)
    copied = [item for item in items if only_in_our_copy(item)]
    assert {item.model for item in copied} == {Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE}
    assert len(copied) == 372
    assert min(item.window.start for item in copied) == datetime(2025, 12, 30, tzinfo=UTC)
    assert max(item.window.start for item in copied) == datetime(2026, 4, 1, 18, tzinfo=UTC)
    # Whatever day a point began with, its entry neither holds them nor waits for them.
    assert all(item.window.start < ordinary_start(first, ISTANBUL, item.kind) for item in lead)
    assert all(item.window.start < ordinary_start(first, ISTANBUL, item.kind) for item in copied)
    entry = feed_entry_plan(first, april, ISTANBUL, datetime(2027, 1, 1, tzinfo=UTC))
    assert not {*lead, *copied} & {*entry}


def test_no_day_of_2025_asks_for_two_days_lead() -> None:
    items = interval_plan(
        date(2025, 11, 1), date(2025, 12, 30), ISTANBUL, datetime(2027, 1, 1, tzinfo=UTC)
    )
    assert {item.kind for item in items} == {"fixed_24h"}
