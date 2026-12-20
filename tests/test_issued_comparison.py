import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.issue_basis import forecast_basis_by_id
from pyracast.method_forecasts.plan_replay import verified_plan_replays
from pyracast.plants import performance
from pyracast.plants.models import MethodIssue, ProductionObservation
from pyracast.plants.performance import production_comparison
from pyracast.solar import daylight_window
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

ZONE = ZoneInfo("Europe/Istanbul")


def _slot(offset: int, hour: int, minute: int = 50) -> datetime:
    return datetime.combine(local_day(offset), time(hour, minute), ZONE)


def _issue(
    read: SeriesReads, offset: int, slot: datetime, total: float, *, delay: int = 0
) -> MethodIssue:
    binding = read.system.binding
    start, end = local_day_bounds(local_day(offset), binding.timezone)
    daylight = daylight_window(
        local_day(offset), binding.timezone, binding.latitude, binding.longitude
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


@pytest.fixture
def offered_issues(series_reads: SeriesReads) -> tuple[MethodIssue, MethodIssue, MethodIssue]:
    read = series_reads
    _meter_day(read, -2, 20)
    _meter_day(read, -1, 30)
    earlier = _issue(read, -2, _slot(-3, 8), 26, delay=7)
    latest = _issue(read, -2, _slot(-3, 9).astimezone(UTC), 22)
    _issue(read, -2, _slot(-4, 9), 20.5)
    tomorrow = _issue(read, -1, _slot(-2, 9), 33)
    return earlier, latest, tomorrow


def test_comparison_uses_current_series_for_each_past_day(series_reads: SeriesReads) -> None:
    for offset in range(-5, 0):
        series_reads.meter(offset)
        series_reads.snapshot(offset)
    series_reads.issue(-4)
    series_reads.issue(-2, damage=True)
    series_reads.issue(-1, partial=True)

    legacy_only, issued, missing, damaged, partial = series_reads.compare(-5, -1)
    assert legacy_only["reason"] == "forecast_not_available"
    assert legacy_only["predicted_energy_mwh"] is None
    assert legacy_only["issue"] is None
    automatic = series_reads.forecast(-4)
    assert issued["issue"] == automatic["issue"]
    assert issued["predicted_energy_mwh"] == automatic["result"]["daylight"]["energy_mwh"] == 836
    assert missing["reason"] == "forecast_not_available"
    assert damaged["reason"] == partial["reason"] == "invalid_forecast_data"
    assert all(day["predicted_energy_mwh"] is None for day in (missing, damaged, partial))
    assert partial["hours"] == []


def test_comparison_scores_historical_estimates_and_live_issues_in_one_range(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    for offset in range(-4, 0):
        _meter_day(read, offset, 24)
    early = read.retrospective(-4, time(8, 40), power_mw=6)
    late = read.retrospective(-4, time(9, 40), power_mw=3)
    read.retrospective(-4, time(10, 40), calculated_at=NOW + timedelta(minutes=1))
    read.retrospective(-3, time(9, 40), damage=True)
    read.retrospective(-2, time(8, 40))
    published = _issue(read, -2, _slot(-3, 9), 30)
    read.retrospective(-1, time(8, 40))

    automatic = _comparison(read, first=-4)
    estimated, damaged, live, missing = automatic["days"]
    assert automatic["forecast_times"] == ["09:50", "09:40", "08:40"]
    assert automatic["matched_days"] == 2
    assert automatic["matched_intervals"] == len(estimated["hours"]) + len(live["hours"])
    assert estimated["status"] == live["status"] == "matched"
    assert estimated["issue"] is None
    assert datetime.fromisoformat(estimated["forecast_slot_at"]) == late.slot_at
    assert datetime.fromisoformat(live["forecast_slot_at"]) == published.slot_at
    assert live["predicted_energy_mwh"] == pytest.approx(30)
    assert estimated["measured_energy_mwh"] == pytest.approx(24)
    assert estimated["predicted_energy_mwh"] == pytest.approx(len(estimated["hours"]) * 3)
    assert [hour["predicted_energy_mwh"] for hour in estimated["hours"]] == pytest.approx(
        [3] * len(estimated["hours"])
    )
    assert damaged["reason"] == "invalid_forecast_data"
    assert missing["reason"] == "forecast_not_available"
    assert estimated.keys() == live.keys()
    assert all("rule" not in day for day in automatic["days"])

    by_time = _comparison(read, first=-4, forecast_time="09:40")
    assert by_time["forecast_time"] == "09:40"
    assert by_time["matched_days"] == 1
    assert by_time["days"][0] == estimated
    assert by_time["days"][2]["reason"] == "no_forecast_at_time"

    earlier_slot = _comparison(read, first=-4, forecast_time="08:40")
    assert earlier_slot["matched_days"] == 1
    earlier_day = earlier_slot["days"][0]
    assert earlier_day["issue"] is None
    assert datetime.fromisoformat(earlier_day["forecast_slot_at"]) == early.slot_at
    assert earlier_day["predicted_energy_mwh"] == pytest.approx(len(earlier_day["hours"]) * 6)


def test_comparison_keeps_an_estimate_for_an_unmeasured_day(series_reads: SeriesReads) -> None:
    series_reads.retrospective(-1, time(8, 40), power_mw=1)

    answer = series_reads.read("performance")
    [day] = answer["days"]
    assert day["reason"] == "production_not_in_yet"
    assert day["predicted_energy_mwh"] > 0
    assert day["measured_energy_mwh"] is None
    assert day["hours"]
    assert all(
        hour["predicted_energy_mwh"] == pytest.approx(1)
        and hour["measured_energy_mwh"] is None
        and hour["error_mwh"] is None
        for hour in day["hours"]
    )
    assert answer["matched_days"] == answer["matched_intervals"] == 0
    assert answer["interval_mae_mw"] is None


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
    assert day["reason"] == "production_not_in_yet"
    assert day["measured_energy_mwh"] is day["error_mwh"] is None
    [gap] = [hour for hour in day["hours"] if datetime.fromisoformat(hour["start"]) == gap_start]
    assert gap["predicted_energy_mwh"] == pytest.approx(3)
    assert gap["measured_energy_mwh"] is gap["error_mwh"] is None
    assert result["matched_days"] == 0
    assert result["daily_mae_mwh"] is None
    assert result["matched_intervals"] == len(day["hours"]) - 1 > 0
    assert result["interval_mae_mw"] == pytest.approx(1)


def test_comparison_scores_hours_of_an_incomplete_forecast(series_reads: SeriesReads) -> None:
    read = series_reads

    def incomplete_day(result: dict[str, Any]) -> None:
        result["daylight"]["complete"] = False
        result["intervals"][12]["energy_mwh"] = None

    read.retrospective(-1, time(8, 40), power_mw=3, edit_hourly_result=incomplete_day)
    read.meter(-1, energy_mwh=2)

    answer = read.read("performance")
    [day] = answer["days"]
    assert day["reason"] == "invalid_forecast_data"
    assert day["predicted_energy_mwh"] is day["error_mwh"] is None
    [gap] = [hour for hour in day["hours"] if hour["predicted_energy_mwh"] is None]
    assert gap["measured_energy_mwh"] == pytest.approx(2)
    assert gap["error_mwh"] is None
    assert answer["matched_days"] == 0
    assert answer["matched_intervals"] == len(day["hours"]) - 1 > 0
    assert answer["interval_mae_mw"] == pytest.approx(1)


@pytest.mark.parametrize("period", [10, 365])
@pytest.mark.parametrize("chosen", [None, "09:50"], ids=["automatic", "update-time"])
def test_comparison_fetches_issued_options_and_picks_once_per_range(
    series_reads: SeriesReads, period: int, chosen: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_reads.snapshot(-5)
    for offset in range(-4, 0):
        _meter_day(series_reads, offset, 20)
        for clock in (time(8, 50), time(9, 50), time(9, 50, 30)):
            slot = datetime.combine(local_day(offset - 1), clock, ZONE)
            _issue(series_reads, offset, slot, 22, delay=7)
    comparison_queries = CaptureQueriesContext(connection)

    def measure(*args: Any, **kwargs: Any) -> dict[str, Any]:
        with comparison_queries:
            return production_comparison(*args, **kwargs)

    if chosen is None:
        with comparison_queries:
            result = production_comparison(
                series_reads.plant,
                verify_plan_replays=verified_plan_replays,
                forecast_basis_by_id=forecast_basis_by_id,
                start_date=local_day(-period),
                end_date=local_day(-1),
            )
        queries = comparison_queries
    else:
        monkeypatch.setattr(performance, "production_comparison", measure)
        with CaptureQueriesContext(connection) as queries:
            result = _comparison(series_reads, first=-period, forecast_time=chosen)
    assert not [
        query["sql"]
        for query in queries
        if any(
            table in query["sql"]
            for table in (
                "plants_publishedseries",
                "plants_forecastissuance",
                "forecasts_forecastsnapshot",
            )
        )
    ]
    assert (
        sum(
            'FROM "plants_methodissue"' in query["sql"]
            and 'FROM "plants_plantproductionplan"' not in query["sql"]
            for query in queries
        )
        == 3
    )
    assert len(comparison_queries) <= 8
    assert result["matched_intervals"] > 0


def _daylight_intervals(
    read: SeriesReads, offset: int, intervals: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    binding = read.system.binding
    windows = daylight_window(
        local_day(offset), binding.timezone, binding.latitude, binding.longitude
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
        assert day["status"] == "missing"
        assert day["predicted_energy_mwh"] == 0.0
        assert day["error_mwh"] is None
        assert answer["matched_days"] == 0
        assert answer["matched_intervals"] == 0
    else:
        assert day["status"] == "matched"
    for row, interval in zip(rows, intervals, strict=True):
        start = datetime.fromisoformat(row["start"])
        assert start == datetime.fromisoformat(interval["start"])
        assert datetime.fromisoformat(row["end"]) == datetime.fromisoformat(interval["end"])
        actual = 0 if start.astimezone(ZONE).hour == 12 else 4
        assert row["measured_energy_mwh"] == actual
        assert interval["energy_mwh"] == pytest.approx(power_mw)
        if outage:
            assert row["scored"] is False
            assert row["predicted_energy_mwh"] == 0.0
            assert row["error_mwh"] is None
        else:
            assert row["scored"] is True
            assert row["predicted_energy_mwh"] == interval["energy_mwh"] == pytest.approx(power_mw)
            assert row["error_mwh"] == pytest.approx(power_mw - actual)
    if not outage:
        assert answer["matched_intervals"] == len(intervals)
        assert answer["interval_mae_mw"] == round(power_mw - 4 + 4 / len(intervals), 2)


def test_comparison_omits_hours_for_a_stored_forecast_without_an_interval_start(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.issue(-2, power_mw=5, missing_interval_start=True)
    read.issue(-1, power_mw=6)
    for offset in (-2, -1):
        read.meter(offset, 4)
    affected, intact = read.compare(-2, -1)
    assert affected["status"] == "missing"
    assert affected["reason"] == "invalid_forecast_data"
    assert intact["status"] == "matched"
    assert affected["hours"] == []
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]


def test_comparison_keeps_daily_scores_when_issued_hours_overlap(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    read = series_reads
    issue = read.issue(-2, power_mw=5, repeated_hour=12)
    read.issue(-1, power_mw=6)
    read.meter(-2, 4)
    read.meter(-1, 4)

    logger = "pyracast.forecasts.faults"
    with caplog.at_level(logging.WARNING, logger=logger):
        answer = _comparison(read)
    assert [
        (level, message)
        for name, level, message in caplog.record_tuples
        if name == logger and message.startswith("forecast_read_fault ")
    ] == [
        (
            logging.WARNING,
            f"forecast_read_fault plant {read.plant.pk} day={local_day(-2)} "
            "step=performance record=None error=ValueError",
        )
    ]
    affected, intact = answer["days"]
    assert answer["matched_days"] == 2
    assert affected["status"] == intact["status"] == "matched"
    assert issue.payloads is not None
    assert affected["predicted_energy_mwh"] == issue.payloads["60"]["daylight"]["energy_mwh"] == 55
    assert affected["measured_energy_mwh"] > 0
    assert affected["error_mwh"] == pytest.approx(
        affected["predicted_energy_mwh"] - affected["measured_energy_mwh"]
    )
    assert affected["hours"] == []
    expected = _daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"])
    assert [datetime.fromisoformat(row["start"]) for row in intact["hours"]] == [
        datetime.fromisoformat(row["start"]) for row in expected
    ]
    assert answer["matched_intervals"] == len(expected) > 0
    assert answer["interval_mae_mw"] == pytest.approx(2)


def test_comparison_weights_each_compared_hour_equally(series_reads: SeriesReads) -> None:
    read = series_reads
    read.issue(-2, power_mw=5, missing_hour_energy=12)
    read.issue(-1, power_mw=8)
    read.meter(-2, 4)
    read.meter(-1, 4, by_hour={12: 0})
    first_count = len(_daylight_intervals(read, -2, read.forecast(-2)["result"]["intervals"])) - 1
    last_count = len(_daylight_intervals(read, -1, read.forecast(-1)["result"]["intervals"]))

    answer = _comparison(read)
    assert answer["matched_days"] == 2
    assert first_count != last_count
    assert [
        sum(hour["error_mwh"] is not None for hour in day["hours"]) for day in answer["days"]
    ] == [first_count, last_count]
    last_error = 4 * (last_count - 1) + 8
    assert answer["matched_intervals"] == first_count + last_count
    assert answer["interval_mae_mw"] == round(
        (first_count + last_error) / (first_count + last_count), 2
    )
    assert answer["interval_mae_mw"] != pytest.approx((1 + last_error / last_count) / 2)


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
                assert day["hours"] == []
                continue
            assert datetime.fromisoformat(day["issue"]["slot_at"]) == issue.slot_at
            assert issue.payloads is not None
            offset = (issue.target_date - local_day(0)).days
            expected = _daylight_intervals(series_reads, offset, issue.payloads["60"]["intervals"])
            assert [
                (datetime.fromisoformat(row["start"]), row["predicted_energy_mwh"])
                for row in day["hours"]
            ] == [(datetime.fromisoformat(row["start"]), hourly[issue]) for row in expected]


def test_comparison_omits_hours_for_a_damaged_forecast(series_reads: SeriesReads) -> None:
    read = series_reads
    read.meter(-2)
    read.issue(-2, damage=True)
    read.issue(-1)
    damaged, missing = read.compare(-2, -1)
    assert damaged["reason"] == "invalid_forecast_data"
    assert missing["reason"] == "production_not_in_yet"
    assert damaged["hours"] == []
    assert missing["hours"]
    assert all(hour["measured_energy_mwh"] is None for hour in missing["hours"])


def test_automatic_comparison_scores_the_closest_day_ahead_forecast(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    _, latest, tomorrow = offered_issues
    for compared, issue, total, error in zip(
        series_reads.compare(-2, -1), (latest, tomorrow), (22, 33), (2, 3), strict=True
    ):
        assert datetime.fromisoformat(compared["issue"]["slot_at"]) == issue.slot_at
        assert compared["predicted_energy_mwh"] == pytest.approx(total)
        assert compared["error_mwh"] == pytest.approx(error)
        assert "rule" not in compared


@pytest.mark.parametrize(
    ("measured", "older", "newer", "expected"),
    [
        (20, 20, 22, 0),
        (None, 21, 40, 1),
        (20, 20, 20.000000001, 1),
        (0, 1, 40, 0),
        (20, None, None, 2),
        (20, None, 55, 1),
    ],
    ids=["older-closer", "no-meter", "watt-hour-tie", "zero-meter", "older-only", "one-day-ahead"],
)
def test_automatic_comparison_scores_the_forecast_shown_for_the_day(
    series_reads: SeriesReads,
    measured: float | None,
    older: float | None,
    newer: float | None,
    expected: int,
) -> None:
    read = series_reads
    if measured is not None:
        _meter_day(read, -1, measured)
    totals = (older, newer, 22 if expected == 2 else 0)
    slots = (_slot(-2, 8), _slot(-2, 9), _slot(-3, 9))
    for slot, total, delay in zip(slots, totals, (67, 0, 0), strict=True):
        if total is not None:
            _issue(read, -1, slot, total, delay=delay)

    [compared] = read.compare(-1, -1)
    forecast = read.forecast(-1)["issue"]
    saved_day = days_by_date(read)[local_day(-1).isoformat()]
    total = totals[expected]
    assert total is not None
    assert datetime.fromisoformat(forecast["slot_at"]) == slots[expected]
    assert forecast == saved_day["issue"]
    assert compared["issue"] == forecast
    assert datetime.fromisoformat(compared["forecast_slot_at"]) == slots[expected]
    assert compared["predicted_energy_mwh"] == pytest.approx(total)
    if measured is None:
        assert compared["error_mwh"] is None
    else:
        assert compared["error_mwh"] == pytest.approx(total - measured, abs=1e-8)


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
        datetime.fromisoformat(issue["slot_at"]) if issue else None
        for issue in (forecast, saved, compared["issue"])
    ] == [newer.slot_at] * 3
    assert comparison["matched_days"] == 1
    assert compared["predicted_energy_mwh"] == pytest.approx(expected_total)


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
    closest, single, incomplete = result["days"]
    assert result["matched_days"] == 2
    assert result["daily_mae_mwh"] == pytest.approx((2 + 20) / 2)
    assert result["matched_intervals"] == 11 + 11 + 10
    assert result["interval_mae_mw"] == 2.63
    for offset, day in zip((-3, -2, -1), (closest, single, incomplete), strict=True):
        forecast = read.forecast(offset)
        assert day["issue"] == forecast["issue"]
    assert [
        (datetime.fromisoformat(hour["start"]).astimezone(ZONE).hour, hour["predicted_energy_mwh"])
        for hour in closest["hours"]
    ] == [(hour, 2) for hour in range(7, 18)]
    assert incomplete["reason"] == "production_not_in_yet"
    assert datetime.fromisoformat(incomplete["forecast_slot_at"]) == _slot(-2, 9)


def test_automatic_comparison_scores_the_newest_estimate_when_the_older_is_closer(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _meter_day(read, -2, 24)
    read.retrospective(-2, time(8, 40), power_mw=2)
    newest = read.retrospective(-2, time(9, 40), power_mw=5)
    read.issue(-1)

    [day] = read.compare(-2, -2)
    assert day["issue"] is None
    assert "rule" not in day
    assert datetime.fromisoformat(day["forecast_slot_at"]) == newest.slot_at
    assert day["predicted_energy_mwh"] == 55
    forecast = read.forecast(-2)
    assert day["predicted_energy_mwh"] == forecast["retrospective"]["daylight"]["energy_mwh"]


def test_automatic_comparison_scores_the_same_older_fallback_as_the_forecast_read(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    _meter_day(read, -1, 20)
    older = _issue(read, -1, _slot(-3, 9), 22)
    [compared] = read.compare(-1, -1)
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == older.slot_at
    forecast = read.forecast(-1)
    assert compared["issue"] == forecast["issue"]


def test_a_day_without_production_does_not_count_in_comparison(series_reads: SeriesReads) -> None:
    read = series_reads
    _issue(read, -1, _slot(-2, 9), 22)
    answer = _comparison(read, first=-1)
    assert answer["matched_days"] == 0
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
    assert compared["predicted_energy_mwh"] == 0.0
    assert compared["matched_intervals"] == 0
    assert compared["error_mwh"] is None
    assert compared["status"] == "missing"
    expected_intervals = _daylight_intervals(read, -1, automatic["result"]["intervals"])
    assert len(compared["hours"]) == len(expected_intervals)
    for row, interval in zip(compared["hours"], expected_intervals, strict=True):
        assert datetime.fromisoformat(row["start"]) == datetime.fromisoformat(interval["start"])
        assert datetime.fromisoformat(row["end"]) == datetime.fromisoformat(interval["end"])
        assert row["measured_energy_mwh"] == pytest.approx(round(20 / 24, 3))
        assert row["scored"] is False
        assert row["predicted_energy_mwh"] == 0.0
        assert row["error_mwh"] is None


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
    series_reads.snapshot(-1)
    answer = _comparison(series_reads)
    assert answer["forecast_times"] == []
    assert answer["forecast_time"] is None


def test_a_chosen_time_skips_saved_forecasts_without_reading_their_issuances(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    read.meter(-2)
    read.meter(-1)
    read.snapshot(-2)
    read.issue(-1, issued_at=_slot(-2, 9))

    with CaptureQueriesContext(connection) as queries:
        answer = _comparison(read, forecast_time="09:50")

    saved, method = answer["days"]
    assert answer["matched_days"] == 1
    assert saved["reason"] == "no_forecast_at_time"
    assert saved["predicted_energy_mwh"] is None
    assert method["status"] == "matched"
    assert not any("plants_forecastissuance" in query["sql"] for query in queries)


def test_comparison_at_one_time_keeps_the_pick_when_production_changes(
    series_reads: SeriesReads, offered_issues: tuple[MethodIssue, MethodIssue, MethodIssue]
) -> None:
    earlier, _, _ = offered_issues
    answer = _comparison(series_reads, forecast_time="08:50")
    assert answer["forecast_time"] == "08:50"
    assert answer["forecast_times"] == ["09:50", "08:50"]
    assert answer["matched_days"] == 1
    compared, missing = answer["days"]
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == earlier.slot_at
    assert compared["predicted_energy_mwh"] == pytest.approx(26)
    assert compared["error_mwh"] == pytest.approx(6)
    assert missing["reason"] == "no_forecast_at_time"

    ProductionObservation.objects.filter(plant=series_reads.plant).delete()
    _meter_day(series_reads, -2, 26)

    compared, missing = series_reads.compare(-2, -1, forecast_time="08:50")
    assert datetime.fromisoformat(compared["issue"]["slot_at"]) == earlier.slot_at
    assert compared["error_mwh"] == pytest.approx(0, abs=1e-8)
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
