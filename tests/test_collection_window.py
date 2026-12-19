from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from pyracast.collection_window import nightly_window
from pyracast.forecasts.timing import ForecastTiming, next_forecast_slot
from pyracast.metering.requirements import _covers_full_period


def test_night_window_uses_region_timezone() -> None:
    assert nightly_window(date(2026, 11, 12), "Europe/Istanbul") == (
        datetime(2026, 11, 11, 21, tzinfo=UTC),
        datetime(2026, 11, 12, 6, tzinfo=UTC),
    )


def test_night_window_starts_at_first_real_half_hour_after_clock_gap() -> None:
    assert nightly_window(date(2026, 9, 6), "America/Santiago") == (
        datetime(2026, 9, 6, 4, tzinfo=UTC),
        datetime(2026, 9, 6, 12, tzinfo=UTC),
    )


def test_night_window_uses_first_repeated_midnight() -> None:
    assert nightly_window(date(2015, 11, 1), "America/Havana") == (
        datetime(2015, 11, 1, 4, tzinfo=UTC),
        datetime(2015, 11, 1, 14, tzinfo=UTC),
    )


def test_skipped_calendar_day_has_no_night_window() -> None:
    assert nightly_window(date(2011, 12, 30), "Pacific/Apia") is None


def test_retry_does_not_start_at_deadline_when_the_entire_window_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def skipped_window(day: date, clock: str, zone: ZoneInfo) -> datetime | None:
        return datetime(2026, 1, 1, 9, tzinfo=UTC) if clock == "09:00" else None

    monkeypatch.setattr("pyracast.collection_window.local_slot", skipped_window)
    assert nightly_window(date(2026, 1, 1), "UTC") is None


def test_next_forecast_slot_uses_the_utc_morning_across_a_clock_change() -> None:
    now = datetime(2026, 3, 28, 12, tzinfo=UTC)
    timing = ForecastTiming((time(5, 40, tzinfo=UTC),), now - timedelta(days=1), 1)

    assert next_forecast_slot(now, timing) == datetime(2026, 3, 29, 5, 40, tzinfo=UTC)


def test_next_forecast_slot_is_no_earlier_than_the_approval_boundary() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    timing = ForecastTiming((time(5, 40, tzinfo=UTC),), now + timedelta(days=4, hours=6), 1)
    assert next_forecast_slot(now, timing) == datetime(2026, 1, 6, 5, 40, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hour_spans", "covered"),
    [
        pytest.param((), False, id="empty"),
        pytest.param(((1, 24),), False, id="leading-gap"),
        pytest.param(((0, 8), (10, 24)), False, id="interior-gap"),
        pytest.param(((0, 12), (12, 23)), False, id="trailing-shortfall"),
        pytest.param(((0, 24),), True, id="exact-single"),
        pytest.param(((0, 8), (8, 16), (16, 24)), True, id="exact-contiguous"),
        pytest.param(((0, 14), (10, 24)), True, id="overlap"),
        pytest.param(((-1, 12), (12, 25)), True, id="extends-beyond-bounds"),
        pytest.param(((0, 12), (2, 6), (12, 24)), True, id="contained-span-covered"),
        pytest.param(((0, 6), (2, 4), (10, 11)), False, id="contained-span-then-gap"),
        pytest.param(((0, 12), (2, 6)), False, id="contained-span-shortfall"),
        pytest.param(((12, 24), (2, 6), (0, 12)), True, id="unsorted-with-contained-span"),
    ],
)
def test_covers_full_period_handles_gaps_overlaps_contained_and_unsorted_spans(
    hour_spans: tuple[tuple[int, int], ...],
    covered: bool,
) -> None:
    base = datetime(2026, 11, 12, tzinfo=UTC)
    spans = [
        (base + timedelta(hours=start), base + timedelta(hours=end)) for start, end in hour_spans
    ]
    assert _covers_full_period(base, base + timedelta(hours=24), spans) is covered
