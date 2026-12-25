import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.local_time import local_day_bounds
from pyracast.plants import performance
from pyracast.plants.issued_forecasts import recalculated_issues
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueStatus,
    ProductionObservation,
)
from pyracast.plants.performance import ComparisonResult, production_comparison
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.solar import daylight_window
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.meter_periods import second_plant
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ZONE = ZoneInfo("Europe/Istanbul")


def _slot(offset: int, hour: int, minute: int = 50) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ZONE)


def _issue(
    read: SeriesReads, offset: int, slot: datetime, total: float, *, delay: int = 0
) -> MethodIssue:
    region = read.system.region
    start, end = local_day_bounds(local_day(offset), region.timezone)
    daylight = daylight_window(
        local_day(offset), region.timezone, region.latitude, region.longitude
    )
    hour = timedelta(hours=1)
    hours = sum(
        any(
            begin < start + (index + 1) * hour and start + index * hour < finish
            for begin, finish in daylight.windows
        )
        for index in range((end - start) // hour)
    )
    return read.issue(
        offset,
        slot_at=slot,
        issued_at=slot + timedelta(minutes=delay),
        power_mw=total / hours,
    )


def _meter_day(read: SeriesReads, offset: int, total: float) -> None:
    read.meter(offset, total / 24)


def _meter_daylight(read: SeriesReads, offset: int, total: float) -> None:
    region = read.system.region
    start, end = local_day_bounds(local_day(offset), region.timezone)
    daylight = daylight_window(
        local_day(offset), region.timezone, region.latitude, region.longitude
    )
    hour = timedelta(hours=1)
    daylight_hours = [
        index
        for index in range((end - start) // hour)
        if any(
            begin < start + (index + 1) * hour and start + index * hour < finish
            for begin, finish in daylight.windows
        )
    ]
    per_hour = total / len(daylight_hours)
    read.meter(offset, 0.0, by_hour=dict.fromkeys(daylight_hours, per_hour))


@pytest.fixture
def offered_issues(series_reads: SeriesReads) -> tuple[MethodIssue, MethodIssue, MethodIssue]:
    read = series_reads
    _meter_daylight(read, -2, 20)
    _meter_daylight(read, -1, 30)
    earlier = _issue(read, -2, _slot(-3, 8), 26, delay=7)
    latest = _issue(read, -2, _slot(-3, 9).astimezone(UTC), 22)
    _issue(read, -2, _slot(-4, 9), 20.5)
    tomorrow = _issue(read, -1, _slot(-2, 9), 33)
    return earlier, latest, tomorrow


def test_comparison_uses_current_series_for_each_past_day(series_reads: SeriesReads) -> None:
    for offset in range(-5, 0):
        series_reads.meter(offset)
    series_reads.issue(-4)
    series_reads.issue(-2, damage=True)
    series_reads.issue(-1, partial=True)

    legacy_only, issued, missing, damaged, partial = series_reads.compare(-5, -1)
    assert legacy_only["reason"] == "forecast_not_available"
    assert legacy_only["forecast_slot_at"] is None
    assert legacy_only["compared_intervals"] == 0
    automatic = series_reads.forecast(-4)
    assert datetime.fromisoformat(issued["forecast_slot_at"]) == datetime.fromisoformat(
        automatic["issue"]["slot_at"]
    )
    assert issued["reason"] is None
    assert (
        sum(hour["forecast_energy_mwh"] for hour in issued["hours"])
        == automatic["result"]["daylight"]["energy_mwh"]
        == 836
    )
    assert missing["reason"] == "forecast_not_available"
    assert damaged["reason"] == partial["reason"] == "invalid_forecast_data"
    assert all(day["forecast_slot_at"] is None for day in (missing, damaged, partial))
    assert all(
        all(hour["forecast_energy_mwh"] is None for hour in day["hours"])
        for day in (missing, damaged, partial)
    )


def test_comparison_scores_historical_estimates_and_live_issues_in_one_range(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in range(-4, 0):
        _meter_day(read, offset, 24)
    present = read.retrospective(-4, time(8, 40), power_mw=3)
    read.retrospective(-4, time(9, 40), power_mw=1)
    read.retrospective(-4, time(10, 40), calculated_at=NOW + timedelta(minutes=1))
    read.retrospective(-3, time(9, 40), damage=True)
    read.retrospective(-2, time(8, 40))
    published = _issue(read, -2, _slot(-3, 9), 30)
    read.retrospective(-1, time(8, 40), power_mw=3)

    automatic = _comparison(read, first=-4)
    estimated, damaged, live, after_live = automatic["days"]
    assert automatic["forecast_times"] == ["09:50", "09:40", "08:40"]
    assert automatic["compared_days"] == 3
    assert automatic["compared_intervals"] == sum(
        len(day["hours"]) for day in (estimated, live, after_live)
    )
    assert estimated["reason"] is None
    assert after_live["reason"] is None
    assert live["reason"] is None
    assert datetime.fromisoformat(estimated["forecast_slot_at"]) == present.slot_at
    assert datetime.fromisoformat(live["forecast_slot_at"]) == published.slot_at
    assert [day["forecast_calculated_afterwards"] for day in automatic["days"]] == [
        True,
        False,
        False,
        True,
    ]
    assert sum(hour["forecast_energy_mwh"] for hour in live["hours"]) == pytest.approx(30, abs=0.05)
    assert [hour["forecast_energy_mwh"] for hour in estimated["hours"]] == pytest.approx(
        [3] * len(estimated["hours"])
    )
    assert estimated["forecast_error_total_mwh"] == pytest.approx(len(estimated["hours"]) * 2)
    assert estimated["forecast_error_average_mwh"] == pytest.approx(2)
    assert damaged["reason"] == "invalid_forecast_data"
    assert estimated.keys() == live.keys()
    assert all("rule" not in day and "issue" not in day for day in automatic["days"])

    by_time = _comparison(read, first=-4, forecast_time="08:40")
    assert by_time["forecast_time"] == "08:40"
    assert by_time["compared_days"] == 2
    assert by_time["days"][0] == estimated
    assert by_time["days"][3] == after_live
    assert by_time["days"][2]["reason"] == "no_forecast_at_time"

    other_time = _comparison(read, first=-4, forecast_time="09:40")
    assert other_time["compared_days"] == 0
    assert other_time["days"][0]["reason"] == "no_forecast_at_time"


def _first_forecast_date(read: SeriesReads) -> str | None:
    latest = read.read("performance")
    week = _comparison(read, first=-7)
    assert latest["first_forecast_date"] == week["first_forecast_date"]
    first: str | None = latest["first_forecast_date"]
    return first


def test_the_record_begins_on_the_first_estimated_day(series_reads: SeriesReads) -> None:
    read = series_reads
    read.retrospective(-220, time(8, 40))
    read.retrospective(-219, time(8, 40))
    read.issue(-3)
    assert _first_forecast_date(read) == local_day(-220).isoformat()


def test_the_days_with_a_daily_forecast_can_be_judged_without_later_estimates(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in range(-6, 0):
        _meter_day(read, offset, 24)
        read.retrospective(offset, time(8, 40), power_mw=3)
    assert read.read("performance")["first_daily_forecast_date"] is None
    after_first_light = _slot(-4, 12)
    read.issue(-4, slot_at=after_first_light, issued_at=after_first_light)
    for offset in (-3, -2, -1):
        _issue(read, offset, _slot(offset - 1, 9), 30)

    whole = _comparison(read, first=-6)
    assert whole["first_forecast_date"] == local_day(-6).isoformat()
    assert whole["first_daily_forecast_date"] == local_day(-3).isoformat()
    assert [day["forecast_calculated_afterwards"] for day in whole["days"]] == [True] * 3 + [
        False
    ] * 3
    daily = read.read(
        "performance",
        start_date=whole["first_daily_forecast_date"],
        end_date=local_day(-1).isoformat(),
    )
    assert daily["days"] == whole["days"][3:]
    assert daily["compared_days"] == 3


def test_the_record_of_live_forecasts_begins_on_the_first_usable_day(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    after_first_light = _slot(-6, 12)
    read.issue(-6, slot_at=after_first_light, issued_at=after_first_light)
    read.issue(-5, status=MethodIssueStatus.MISSING_HOURS)
    read.issue(-4)
    read.issue(-2)
    read.retrospective(-1, time(8, 40))
    assert _first_forecast_date(read) == local_day(-4).isoformat()


def test_a_plant_without_past_forecasts_has_no_record(series_reads: SeriesReads) -> None:
    read = series_reads
    _meter_day(read, -1, 24)
    read.issue(0)
    read.issue(1)
    assert _first_forecast_date(read) is None


def test_the_record_of_another_plant_never_counts(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = series_reads
    read.retrospective(-30, time(8, 40))
    read.issue(-20)
    other = second_plant(read.system, monkeypatch)
    assert production_comparison(other).first_forecast_date is None


@pytest.mark.parametrize(
    ("today", "first"),
    [
        (date(2026, 11, 12), date(2025, 11, 12)),
        (date(2028, 2, 29), date(2027, 3, 1)),
        (date(2028, 11, 12), date(2027, 11, 12)),
    ],
)
def test_the_year_the_page_asks_for_is_accepted(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch, today: date, first: date
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime.combine(today, time(12), UTC))
    yesterday = today - timedelta(days=1)
    result = production_comparison(series_reads.plant, start_date=first, end_date=yesterday)
    assert (result.start_date, result.end_date) == (first, yesterday)


def test_comparison_keeps_an_estimate_for_an_unmeasured_day(series_reads: SeriesReads) -> None:
    series_reads.retrospective(-1, time(8, 40), power_mw=1)

    answer = series_reads.read("performance")
    [day] = answer["days"]
    assert day["reason"] == "production_not_in_yet"
    assert day["forecast_slot_at"] is not None
    assert day["hours"]
    assert all(
        hour["forecast_energy_mwh"] == pytest.approx(1)
        and hour["actual_energy_mwh"] is None
        and hour["forecast_error_mwh"] is None
        and hour["scored"] is False
        for hour in day["hours"]
    )
    assert answer["compared_days"] == answer["compared_intervals"] == 0
    assert answer["forecast_error_total_mwh"] is None
    assert answer["forecast_error_average_mwh"] is None


@pytest.mark.parametrize("historical", [False, True], ids=["live", "past-estimate"])
def test_comparison_scores_hours_even_when_a_day_has_a_meter_gap(
    series_reads: SeriesReads, historical: bool
) -> None:
    read = series_reads
    if historical:
        read.retrospective(-1, time(8, 40), power_mw=3)
    else:
        read.issue(-1, power_mw=3)
    read.meter(-1, energy_mwh=2)
    gap_start = _slot(-1, 12, 0)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=gap_start).delete()

    result = read.read("performance")
    [day] = result["days"]
    assert day["reason"] is None
    [gap] = [hour for hour in day["hours"] if datetime.fromisoformat(hour["start"]) == gap_start]
    assert gap["forecast_energy_mwh"] == pytest.approx(3)
    assert gap["actual_energy_mwh"] is gap["forecast_error_mwh"] is None
    assert gap["scored"] is False
    expected_count = len(day["hours"]) - 1
    assert result["compared_days"] == 1
    assert result["compared_intervals"] == expected_count > 0
    assert day["forecast_error_total_mwh"] == pytest.approx(expected_count)
    assert result["forecast_error_total_mwh"] == pytest.approx(expected_count)
    assert result["forecast_error_average_mwh"] == pytest.approx(1)


def test_comparison_excludes_an_incomplete_forecast_missing_a_scored_hour(
    series_reads: SeriesReads,
) -> None:
    read = series_reads

    def incomplete_day(result: dict[str, Any]) -> None:
        result["daylight"]["complete"] = False
        result["intervals"][12]["energy_mwh"] = None

    read.retrospective(-1, time(8, 40), power_mw=3, edit_hourly_result=incomplete_day)
    read.meter(-1, energy_mwh=2)

    answer = read.read("performance")
    [day] = answer["days"]
    assert day["reason"] == "invalid_forecast_data"
    assert day["forecast_slot_at"] is None
    assert day["compared_intervals"] == 0
    assert day["forecast_error_total_mwh"] is None
    assert answer["compared_days"] == 0
    assert answer["compared_intervals"] == 0
    assert answer["forecast_error_average_mwh"] is None


@pytest.mark.parametrize("period", [10, 365])
@pytest.mark.parametrize("chosen", [None, "09:50"], ids=["automatic", "update-time"])
def test_comparison_fetches_issued_options_and_picks_once_per_range(
    series_reads: SeriesReads, period: int, chosen: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for offset in range(-4, 0):
        _meter_day(series_reads, offset, 20)
        for clock in (time(8, 50), time(9, 50), time(9, 50, 30)):
            slot = datetime.combine(local_day(offset - 1), clock, ZONE)
            _issue(series_reads, offset, slot, 22, delay=7)
    comparison_queries = CaptureQueriesContext(connection)

    def measure(*args: Any, **kwargs: Any) -> ComparisonResult:
        with comparison_queries:
            return production_comparison(*args, **kwargs)

    if chosen is None:
        with comparison_queries:
            result = production_comparison(
                series_reads.plant,
                start_date=local_day(-period),
                end_date=local_day(-1),
            )
        queries = comparison_queries
        compared_intervals = result.compared_intervals
    else:
        monkeypatch.setattr(performance, "production_comparison", measure)
        with CaptureQueriesContext(connection) as queries:
            api_result = _comparison(series_reads, first=-period, forecast_time=chosen)
        compared_intervals = api_result["compared_intervals"]
    assert (
        sum(
            'FROM "plants_methodissue"' in query["sql"]
            and 'FROM "plants_plantproductionplan"' not in query["sql"]
            for query in queries
        )
        == 3
    )
    assert len(comparison_queries) <= 8
    assert compared_intervals > 0


def _daylight_intervals(
    read: SeriesReads, offset: int, intervals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    region = read.system.region
    windows = daylight_window(
        local_day(offset), region.timezone, region.latitude, region.longitude
    ).windows
    return [
        row
        for row in intervals
        if any(
            begin < datetime.fromisoformat(row["end"])
            and finish > datetime.fromisoformat(row["start"])
            for begin, finish in windows
        )
    ]


@pytest.mark.parametrize("outage", [False, True], ids=["unadjusted", "with-outage"])
def test_comparison_returns_daylight_errors_for_the_scored_forecast(
    series_reads: SeriesReads, outage: bool
) -> None:
    read = series_reads
    power_mw = 40 if outage else 5
    if outage:
        read.outage()
    read.issue(-1, power_mw=power_mw, frozen=outage)
    read.meter(-1, 4, by_hour={12: 0.0})
    forecast = read.forecast(-1)
    intervals = _daylight_intervals(read, -1, forecast["result"]["intervals"])
    if outage:
        # Read-time full-stop overlay applies on past days; as_issued=true keeps frozen scenario.
        scenario = _daylight_intervals(read, -1, forecast["outage_scenario"]["result"]["intervals"])
        assert [row["energy_mwh"] for row in scenario] == [0.0] * len(intervals)
        as_issued = read.forecast(-1, as_issued="true")
        frozen = _daylight_intervals(read, -1, as_issued["outage_scenario"]["result"]["intervals"])
        assert [row["energy_mwh"] for row in frozen] == [35] * len(intervals)
    answer = _comparison(read, first=-1)
    [day] = answer["days"]
    rows = day["hours"]
    assert len(rows) == len(intervals)
    if outage:
        assert day["reason"] == "full_outage"
        assert day["compared_intervals"] == 0
        assert day["forecast_error_total_mwh"] is None
        assert answer["compared_days"] == 0
        assert answer["compared_intervals"] == 0
    else:
        assert day["reason"] is None
    for row, interval in zip(rows, intervals, strict=True):
        start = datetime.fromisoformat(row["start"])
        assert start == datetime.fromisoformat(interval["start"])
        assert datetime.fromisoformat(row["end"]) == datetime.fromisoformat(interval["end"])
        actual = 0 if start.astimezone(ZONE).hour == 12 else 4
        assert row["actual_energy_mwh"] == actual
        assert interval["energy_mwh"] == pytest.approx(power_mw)
        if outage:
            assert row["outage"] is True
            assert row["scored"] is False
            assert row["forecast_energy_mwh"] == 0.0
            assert row["forecast_error_mwh"] is None
        else:
            assert row["outage"] is False
            assert row["scored"] is True
            assert row["forecast_energy_mwh"] == interval["energy_mwh"] == pytest.approx(power_mw)
            assert row["forecast_error_mwh"] == pytest.approx(power_mw - actual)
    if not outage:
        assert answer["compared_intervals"] == len(intervals)
        assert answer["forecast_error_average_mwh"] == round(power_mw - 4 + 4 / len(intervals), 2)


def test_comparison_omits_forecast_for_a_stored_forecast_without_an_interval_start(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-2, power_mw=5, missing_interval_start=True)
    read.issue(-1, power_mw=6)
    for offset in (-2, -1):
        read.meter(offset, 4)
    affected, intact = read.compare(-2, -1)
    assert affected["reason"] == "invalid_forecast_data"
    assert affected["compared_intervals"] == 0
    assert all(row["forecast_energy_mwh"] is None for row in affected["hours"])
    assert intact["reason"] is None
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]


def test_comparison_excludes_day_when_issued_hours_overlap(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    read.issue(-2, power_mw=5, repeated_hour=12)
    read.issue(-1, power_mw=6)
    read.meter(-2, 4)
    read.meter(-1, 4)

    logger = "pyracast.stored_data"
    with caplog.at_level(logging.WARNING, logger=logger):
        answer = _comparison(read)
    assert any(
        name == logger and level == logging.WARNING and f"day={local_day(-2)}" in message
        for name, level, message in caplog.record_tuples
    )
    affected, intact = answer["days"]
    assert answer["compared_days"] == 1
    assert affected["reason"] == "invalid_forecast_data"
    assert affected["compared_intervals"] == 0
    assert all(row["forecast_energy_mwh"] is None for row in affected["hours"])
    assert intact["reason"] is None
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]
    assert answer["compared_intervals"] == len(expected) > 0
    assert answer["forecast_error_average_mwh"] == pytest.approx(2)


def test_comparison_weights_each_compared_hour_equally(series_reads: SeriesReads) -> None:
    read = series_reads
    read.issue(-2, power_mw=5)
    read.issue(-1, power_mw=8)
    read.meter(-2, 4)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=_slot(-2, 12, 0)).delete()
    read.meter(-1, 4, by_hour={12: 0})
    first_count = len(_daylight_intervals(read, -2, read.forecast(-2)["result"]["intervals"])) - 1
    last_count = len(_daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"]))

    answer = _comparison(read)
    assert answer["compared_days"] == 2
    assert first_count != last_count
    assert [
        sum(hour["forecast_error_mwh"] is not None for hour in day["hours"])
        for day in answer["days"]
    ] == [first_count, last_count]
    last_error = 4 * (last_count - 1) + 8
    assert answer["compared_intervals"] == first_count + last_count
    assert answer["forecast_error_average_mwh"] == round(
        (first_count + last_error) / (first_count + last_count), 2
    )
    assert answer["forecast_error_average_mwh"] != pytest.approx((1 + last_error / last_count) / 2)


def test_comparison_uses_the_hours_of_each_selected_update(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    earlier, latest, tomorrow = offered_issues
    # 26, 22 and 33 MWh over the 11 daylight hours, shown at the plant's hourly decimals.
    hourly = {earlier: 2.364, latest: 2.0, tomorrow: 3.0}
    for clock, issues in ((None, (latest, tomorrow)), ("08:50", (earlier, None))):
        answer = (
            _comparison(series_reads)
            if clock is None
            else _comparison(series_reads, forecast_time=clock)
        )
        for day, issue in zip(answer["days"], issues, strict=True):
            if issue is None:
                assert day["reason"] == "no_forecast_at_time"
                assert all(row["forecast_energy_mwh"] is None for row in day["hours"])
                continue
            assert datetime.fromisoformat(day["forecast_slot_at"]) == issue.slot_at
            assert issue.payloads is not None
            offset = (issue.target_date - local_day(0)).days
            expected = _daylight_intervals(series_reads, offset, issue.payloads["60"]["intervals"])
            assert [
                (datetime.fromisoformat(row["start"]), row["forecast_energy_mwh"])
                for row in day["hours"]
            ] == [(datetime.fromisoformat(row["start"]), hourly[issue]) for row in expected]


def test_comparison_omits_forecast_for_a_damaged_forecast(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-2)
    read.issue(-2, damage=True)
    read.issue(-1)
    damaged, missing = read.compare(-2, -1)
    assert damaged["reason"] == "invalid_forecast_data"
    assert missing["reason"] == "production_not_in_yet"
    assert all(row["forecast_energy_mwh"] is None for row in damaged["hours"])
    assert missing["hours"]
    assert all(hour["actual_energy_mwh"] is None for hour in missing["hours"])


def test_automatic_comparison_scores_the_closest_day_ahead_forecast(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    _, latest, tomorrow = offered_issues
    for compared, issue, total, error in zip(
        series_reads.compare(-2, -1), (latest, tomorrow), (22, 33), (2, 3), strict=True
    ):
        assert datetime.fromisoformat(compared["forecast_slot_at"]) == issue.slot_at
        assert sum(hour["forecast_energy_mwh"] for hour in compared["hours"]) == pytest.approx(
            total
        )
        assert compared["forecast_error_total_mwh"] == pytest.approx(error)
        assert "rule" not in compared


@pytest.mark.parametrize(
    ("measured", "older", "newer", "expected"),
    [
        (20, 20, 22, 0),
        (None, 21, 40, 1),
        (20, 20, 20.000000001, 1),
        (0, 1, 40, 0),
        (20, None, None, None),
        (20, None, 55, 1),
    ],
    ids=["older-closer", "no-meter", "watt-hour-tie", "zero-meter", "older-only", "one-day-ahead"],
)
def test_automatic_comparison_scores_the_forecast_shown_for_the_day(
    series_reads: SeriesReads,
    measured: float | None,
    older: float | None,
    newer: float | None,
    expected: int | None,
) -> None:
    read = series_reads
    if measured is not None:
        _meter_daylight(read, -1, measured)
    totals = (older, newer, 22 if expected is None else 0)
    slots = (_slot(-2, 8), _slot(-2, 9), _slot(-3, 9))
    for slot, total, delay in zip(slots, totals, (67, 0, 0), strict=True):
        if total is not None:
            _issue(read, -1, slot, total, delay=delay)

    [compared] = read.compare(-1, -1)
    forecast = read.forecast(-1)["issue"]
    saved_day = days_by_date(read)[local_day(-1).isoformat()]
    if expected is None:
        assert forecast is None
        assert saved_day["issue"] is None
        assert compared["forecast_slot_at"] is None
        assert compared["reason"] == "forecast_not_available"
        assert compared["compared_intervals"] == 0
        assert compared["forecast_error_total_mwh"] is None
        return
    total = totals[expected]
    assert total is not None
    assert datetime.fromisoformat(forecast["slot_at"]) == slots[expected]
    assert forecast == saved_day["issue"]
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == slots[expected]
    assert sum(hour["forecast_energy_mwh"] for hour in compared["hours"]) == pytest.approx(
        total, abs=0.02
    )
    if measured is None:
        assert compared["forecast_error_total_mwh"] is None
    else:
        assert compared["forecast_error_total_mwh"] == pytest.approx(
            abs(total - measured), abs=0.02
        )


@pytest.mark.parametrize("summary_scope", ["daylight", "whole_day"])
def test_automatic_scores_a_valid_issue_when_an_older_issue_has_a_negative_total(
    series_reads: SeriesReads, summary_scope: str
) -> None:
    read = series_reads
    _meter_day(read, -1, 0)
    older = _issue(read, -1, _slot(-2, 8), 11)
    assert older.payloads is not None
    hourly = older.payloads["60"]
    summary = hourly["daylight"] if summary_scope == "daylight" else hourly
    summary["energy_mwh"] = -1
    stored_again(older)
    expected_total = 55
    newer = _issue(read, -1, _slot(-2, 9), expected_total)

    forecast = read.forecast(-1)["issue"]
    saved = days_by_date(read)[local_day(-1).isoformat()]["issue"]
    comparison = _comparison(read, first=-1)
    [compared] = comparison["days"]
    assert [
        datetime.fromisoformat(slot) if slot else None
        for slot in (forecast["slot_at"], saved["slot_at"], compared["forecast_slot_at"])
    ] == [newer.slot_at] * 3
    assert comparison["compared_days"] == 1
    assert sum(hour["forecast_energy_mwh"] for hour in compared["hours"]) == pytest.approx(
        expected_total
    )


def test_automatic_comparison_scores_daily_and_hourly_figures_from_each_days_pick(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in (-3, -2, -1):
        read.meter(offset, energy_mwh=1)
    gap = _slot(-1, 12, 0)
    ProductionObservation.objects.filter(plant=read.plant, starts_at=gap).delete()
    for offset, clock, power in ((-3, 8, 2), (-3, 9, 6), (-2, 8, 4), (-1, 8, 2), (-1, 9, 5)):
        slot = _slot(offset - 1, clock)
        read.issue(offset, slot_at=slot, issued_at=slot, power_mw=power)

    result = _comparison(read, first=-3)
    closest, single, partial_day = result["days"]
    assert result["compared_days"] == 3
    assert result["compared_intervals"] == 11 + 11 + 10
    assert result["forecast_error_total_mwh"] == pytest.approx(11 + 33 + 10)
    assert result["forecast_error_average_mwh"] == round((11 + 33 + 10) / 32, 2)
    for offset, day in zip((-3, -2, -1), (closest, single, partial_day), strict=True):
        forecast = read.forecast(offset)
        assert datetime.fromisoformat(day["forecast_slot_at"]) == datetime.fromisoformat(
            forecast["issue"]["slot_at"]
        )
    assert [
        (datetime.fromisoformat(hour["start"]).astimezone(ZONE).hour, hour["forecast_energy_mwh"])
        for hour in closest["hours"]
    ] == [(hour, 2) for hour in range(7, 18)]
    assert partial_day["reason"] is None
    assert datetime.fromisoformat(partial_day["forecast_slot_at"]) == _slot(-2, 8)


@pytest.mark.parametrize(
    ("chosen_clock", "closer_calculated_at"),
    [
        pytest.param(time(8, 40), NOW + timedelta(seconds=1), id="present-morning-time"),
        pytest.param(time(8, 50), NOW - timedelta(hours=1), id="newest-of-the-older-times"),
    ],
)
def test_a_past_day_keeps_one_estimate_even_when_another_is_closer_to_production(
    series_reads: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    chosen_clock: time,
    closer_calculated_at: datetime,
) -> None:
    read = series_reads
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(minutes=1))
    _meter_day(read, -2, 24)
    chosen = read.retrospective(-2, chosen_clock, power_mw=5)
    read.retrospective(-2, time(9, 40), calculated_at=closer_calculated_at, power_mw=2)
    read.issue(-1)

    [day] = read.compare(-2, -2)
    assert "issue" not in day
    assert "rule" not in day
    assert datetime.fromisoformat(day["forecast_slot_at"]) == chosen.slot_at
    with timezone.override(ISTANBUL_ZONE):
        estimates = recalculated_issues(
            read.plant.pk,
            chosen.target_date,
            chosen.target_date,
            local_day(0),
            known_by=timezone.now(),
        )
    assert estimates[chosen.target_date].pk == chosen.pk
    assert sum(hour["forecast_energy_mwh"] for hour in day["hours"]) == 55
    forecast = read.forecast(-2)
    assert (
        sum(hour["forecast_energy_mwh"] for hour in day["hours"])
        == (forecast["retrospective"]["daylight"]["energy_mwh"])
    )


def test_automatic_comparison_and_forecast_do_not_fall_back_to_older_forecast(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _meter_day(read, -1, 20)
    older = _issue(read, -1, _slot(-3, 9), 22)
    [compared] = read.compare(-1, -1)
    assert compared["forecast_slot_at"] is None
    assert compared["reason"] == "forecast_not_available"
    assert compared["compared_intervals"] == 0
    forecast = read.forecast(-1)
    assert forecast["issue"] is None
    assert forecast["result"] is None
    assert forecast["selection"]["forecast_id"] is None
    assert [opt["forecast_id"] for opt in forecast["selection"]["options"]] == [older.pk]
    manual = read.forecast(-1, forecast_id=older.pk)
    assert datetime.fromisoformat(manual["issue"]["slot_at"]) == older.slot_at


def test_a_day_without_production_does_not_count_in_comparison(series_reads: SeriesReads) -> None:
    read = series_reads
    _issue(read, -1, _slot(-2, 9), 22)
    answer = _comparison(read, first=-1)
    assert answer["compared_days"] == 0
    assert answer["days"][0]["reason"] == "production_not_in_yet"


def test_comparison_scores_the_forecast_with_the_recorded_full_outage(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _meter_day(read, -1, 20)
    read.outage()
    read.issue(-1, issued_at=_slot(-2, 9), frozen=True)
    [compared] = read.compare(-1, -1)
    automatic = read.forecast(-1)
    underlying = automatic["result"]["daylight"]["energy_mwh"]
    assert underlying > 0
    assert automatic["outage_scenario"]["result"]["daylight"]["energy_mwh"] == 0.0
    assert automatic["outage_scenario"]["result"]["daylight"]["energy_mwh"] != underlying
    assert compared["compared_intervals"] == 0
    assert compared["forecast_error_total_mwh"] is None
    assert compared["reason"] == "full_outage"
    expected_intervals = _daylight_intervals(read, -1, automatic["result"]["intervals"])
    assert len(compared["hours"]) == len(expected_intervals)
    for row, interval in zip(compared["hours"], expected_intervals, strict=True):
        assert datetime.fromisoformat(row["start"]) == datetime.fromisoformat(interval["start"])
        assert datetime.fromisoformat(row["end"]) == datetime.fromisoformat(interval["end"])
        assert row["actual_energy_mwh"] == pytest.approx(round(20 / 24, 3))
        assert row["outage"] is True
        assert row["scored"] is False
        assert row["forecast_energy_mwh"] == 0.0
        assert row["forecast_error_mwh"] is None


def _comparison(read: SeriesReads, first: int = -2, **query: str) -> dict[str, Any]:
    return read.read(
        "performance",
        start_date=local_day(first).isoformat(),
        end_date=local_day(-1).isoformat(),
        **query,
    )


def test_comparison_offers_only_day_before_update_times_in_the_plant_timezone(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    read = series_reads
    _issue(read, -2, _slot(-4, 7), 20)
    cutoff = _slot(-2, 6, 0)
    for minute, clock in enumerate((10, 11)):
        read.issue(
            -2,
            slot_at=_slot(-3, clock),
            issued_at=cutoff + timedelta(minutes=minute),
            cutoff_at=cutoff,
        )
    read.retrospective(-2, time(12, 50))

    answer = _comparison(read)
    assert answer["forecast_times"] == ["09:50", "08:50"]
    assert answer["forecast_time"] is None


def test_comparison_does_not_offer_update_times_for_saved_forecasts(
    series_reads: SeriesReads,
) -> None:
    answer = _comparison(series_reads)
    assert answer["forecast_times"] == []
    assert answer["forecast_time"] is None


def test_a_chosen_time_skips_saved_forecasts_without_reading_their_issuances(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-2)
    read.meter(-1)
    read.issue(-1, issued_at=_slot(-2, 9))

    answer = _comparison(read, forecast_time="09:50")

    saved, method = answer["days"]
    assert answer["compared_days"] == 1
    assert saved["reason"] == "no_forecast_at_time"
    assert all(row["forecast_energy_mwh"] is None for row in saved["hours"])
    assert method["reason"] is None


def test_comparison_at_one_time_keeps_the_pick_when_production_changes(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    earlier, _, _ = offered_issues
    answer = _comparison(series_reads, forecast_time="08:50")
    assert answer["forecast_time"] == "08:50"
    assert answer["forecast_times"] == ["09:50", "08:50"]
    assert answer["compared_days"] == 1
    compared, missing = answer["days"]
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == earlier.slot_at
    assert sum(hour["forecast_energy_mwh"] for hour in compared["hours"]) == pytest.approx(
        26, abs=0.02
    )
    assert compared["forecast_error_total_mwh"] == pytest.approx(6)
    assert missing["reason"] == "no_forecast_at_time"

    ProductionObservation.objects.filter(plant=series_reads.plant).delete()
    _meter_daylight(series_reads, -2, 26)

    compared, missing = series_reads.compare(-2, -1, forecast_time="08:50")
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == earlier.slot_at
    assert compared["forecast_error_total_mwh"] == pytest.approx(0, abs=1e-6)
    assert missing["reason"] == "production_not_in_yet"


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize("value", ["07:00", "8:50", "08:50:00", "25:00", "", ["07:00", "08:50"]])
def test_comparison_refuses_a_time_the_range_cannot_use(
    series_reads: SeriesReads,
    offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue],
    language: str,
    value: str | list[str],
) -> None:
    response = series_reads.client.get(
        series_reads.path("performance"),
        {
            "start_date": local_day(-2).isoformat(),
            "end_date": local_day(-1).isoformat(),
            "forecast_time": value,
        },
        HTTP_ACCEPT_LANGUAGE=language,
    )
    assert response.status_code == 400
    assert response.json()["fields"] == {
        "forecast_time": {
            "en": "Choose one of this range's forecast times.",
            "tr": "Bu tarih aral\u0131ğ\u0131n\u0131n tahmin saatlerinden birini seçin.",
        }[language]
    }
