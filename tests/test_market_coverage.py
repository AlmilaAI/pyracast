import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.epias import EpiasDirection, EpiasPrice
from pyracast.metering.market_price_models import PriceSeries
from pyracast.metering.market_prices import PriceBatch, _store


def _report(*args: str) -> str:
    output = StringIO()
    call_command("report_market_coverage", *args, stdout=output)
    return output.getvalue()


@pytest.mark.django_db
def test_independent_corrections_keep_all_hours_in_one_read_only_snapshot() -> None:
    day = date(2025, 2, 1)
    starts = [datetime(2025, 1, 31, 21, tzinfo=UTC) + timedelta(hours=h) for h in range(24)]
    seen = datetime(2025, 2, 2, 9, tzinfo=UTC)
    prices = tuple(EpiasPrice(start, Decimal(0)) for start in starts)
    _store(PriceSeries.DAY_AHEAD, PriceBatch({day: prices}), seen)
    for revision in range(3):
        smf = tuple(
            EpiasPrice(start, Decimal(3200 if revision >= 1 and h == 12 else 2800))
            for h, start in enumerate(starts)
        )
        directions = tuple(
            EpiasDirection(start, "surplus" if revision == 2 and h == 13 else "short")
            for h, start in enumerate(starts)
        )
        _store(
            PriceSeries.SYSTEM_MARGINAL,
            PriceBatch({day: smf}, {day: directions}),
            seen + timedelta(days=revision),
        )

    with CaptureQueriesContext(connection) as queries:
        january, february = json.loads(_report("--to-month", "2025-02", "--json"))
    assert len(queries) == 1
    assert queries[0]["sql"].split("CURSOR FOR ")[-1].lstrip("(").startswith("SELECT")
    assert january["month"] == "2025-01"
    assert january["expected_hours"] == 744
    assert january["ptf_hours"] == january["complete_hours"] == 0
    assert january["last_observed_at"] is None
    assert len(january["missing_days"]) == 31
    assert february == {
        "month": "2025-02",
        "expected_hours": 672,
        "ptf_hours": 24,
        "smf_hours": 24,
        "direction_hours": 24,
        "complete_hours": 24,
        "missing_days": [f"2025-02-{day:02d}" for day in range(2, 29)],
        "last_observed_at": "2025-02-04T09:00:00+00:00",
        "corrected_hours": 2,
    }


@pytest.mark.django_db
def test_partial_month_counts_overlap_and_only_flags_finished_istanbul_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: datetime(2028, 2, 2, 22, tzinfo=UTC))
    day = date(2028, 2, 1)
    start = datetime(2028, 2, 1, tzinfo=UTC)
    other = start + timedelta(hours=1)
    for price in (1, 2):
        seen = start + timedelta(hours=price)
        _store(PriceSeries.DAY_AHEAD, PriceBatch({day: (EpiasPrice(start, Decimal(price)),)}), seen)
        _store(
            PriceSeries.SYSTEM_MARGINAL,
            PriceBatch(
                {day: (EpiasPrice(start, Decimal(price)), EpiasPrice(other, Decimal(4)))},
                {day: (EpiasDirection(other, "balanced"),)},
            ),
            seen,
        )
    args = ("--from-month", "2028-02")
    [row] = json.loads(_report(*args, "--json"))
    assert row == {
        "month": "2028-02",
        "expected_hours": 696,
        "ptf_hours": 1,
        "smf_hours": 2,
        "direction_hours": 1,
        "complete_hours": 0,
        "missing_days": ["2028-02-01", "2028-02-02"],
        "last_observed_at": "2028-02-01T02:00:00+00:00",
        "corrected_hours": 1,
    }
    table = _report(*args)
    assert "complete_hours" in table
    assert "2028-02-02" in table


@pytest.mark.parametrize(
    "args",
    [
        ("--from-month", "2025-1"),
        ("--to-month", "2025-13"),
        ("--from-month", "2025-03", "--to-month", "2025-02"),
        ("--to-month", "9999-12"),
    ],
)
def test_invalid_months_are_rejected_before_reading(args: tuple[str, ...]) -> None:
    with pytest.raises(CommandError, match="month"):
        _report(*args)
