import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier

import pytest
from django.conf import settings
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext

from pyracast.epias import TIMEZONE
from pyracast.market_rules import months
from pyracast.market_rules.error_cost_reads import read_market_prices
from pyracast.market_rules.months import reconcile_months
from pyracast.metering.market_price_models import MarketPrice, MarketPriceFeed, SystemDirection

pytestmark = pytest.mark.django_db(transaction=True)

START = datetime(2026, 11, 1, tzinfo=TIMEZONE)
NOW = datetime(2026, 12, 1, 8, tzinfo=TIMEZONE)


def test_refresh_preserves_unchanged_prices_and_rechecks_after_five_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(months, "_next_refresh", None)
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", "")
    months.refresh_months(NOW)
    reconcile_months(NOW)
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    months.refresh_months(NOW)
    file = tmp_path / "month-2025-02.json"
    check = file.with_suffix(".check")
    stamp = file.stat().st_ino
    checked = check.read_bytes()
    with CaptureQueriesContext(connection) as queries:
        months.refresh_months(NOW + timedelta(seconds=299))
    assert len(queries) == 0
    assert check.read_bytes() == checked
    months.refresh_months(NOW + timedelta(minutes=5))
    assert check.read_bytes() != checked
    assert file.stat().st_ino == stamp


def test_independent_publications_repair_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))

    def price(series: str, value: int, publication: int = 1, offset: int = 0) -> None:
        MarketPrice.objects.create(
            series=series,
            starts_at=START + timedelta(hours=offset),
            publication=publication,
            price=Decimal(value),
            first_seen_at=NOW,
        )

    price("day_ahead", 1)
    price("day_ahead", 0, 2)
    price("system_marginal", 23)
    price("day_ahead", 71, offset=-1)
    price("day_ahead", 72, offset=720)
    price("day_ahead", 73, offset=719)

    def direction(publication: int, value: str) -> None:
        SystemDirection.objects.create(
            starts_at=START, publication=publication, direction=value, first_seen_at=NOW
        )

    direction(1, "short")
    feed = MarketPriceFeed.objects.create(series="system_marginal", available_at=NOW)
    file = tmp_path / "month-2026-11.json"
    check = file.with_suffix(".check")
    reconcile_months(NOW)
    rows = json.loads(file.read_bytes())["rows"]
    assert len(rows) == 720
    assert rows[0] == ["0.000000", "23.000000", "deficit"]
    assert rows[1] == [None, None, None]
    assert rows[-1] == ["73.000000", None, None]
    assert not json.loads(file.read_bytes())["settled"]
    stamp = file.stat().st_ino
    before = check.read_bytes()
    with CaptureQueriesContext(connection) as queries:
        reconcile_months(NOW + timedelta(minutes=5))
    assert len(queries) <= 7
    assert file.stat().st_ino == stamp
    assert check.read_bytes() != before
    direction(2, "surplus")
    reconcile_months(NOW)
    assert json.loads(file.read_bytes())["rows"][0][2] == "surplus"
    price("system_marginal", 24, 2)
    direction(3, "balanced")
    feed.settled_month = START.date()
    feed.save()
    dec = tmp_path / "month-2026-12.json"
    dec.unlink()
    replace = Path.replace

    def interrupt(self: Path, target: Path) -> Path:
        assert not connection.in_atomic_block
        if target == file:
            assert check.exists()
            raise OSError("interrupted")
        return replace(self, target)

    previous_check = check.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        for force in (False, True):
            with pytest.raises(ExceptionGroup):
                reconcile_months(NOW, force=force)
            assert check.read_bytes() == previous_check
    assert json.loads(file.read_bytes())["rows"][0][2] == "surplus"
    assert json.loads(dec.read_bytes())["rows"][0][0] == "72.000000"
    file.write_text("damaged")
    barrier = Barrier(2)

    def publish() -> None:
        try:
            barrier.wait(timeout=10)
            reconcile_months(NOW + timedelta(days=17))
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(publish) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    assert json.loads(file.read_bytes())["rows"][0] == ["0.000000", "24.000000", "balanced"]
    assert not json.loads(file.read_bytes())["settled"]
    file.write_text("{}")
    reconcile_months(NOW + timedelta(days=17))
    assert len(json.loads(file.read_bytes())["rows"]) == 720


def test_settlement_requires_all_three_series_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    feed = MarketPriceFeed.objects.create(series="system_marginal", available_at=NOW)
    file = tmp_path / "month-2026-11.json"
    after = NOW + timedelta(days=17)

    def settled(now: datetime = after) -> bool:
        reconcile_months(now)
        return bool(json.loads(file.read_bytes())["settled"])

    feed.settled_month = START.date()
    feed.save()
    assert not settled()
    hours = [START + timedelta(hours=i) for i in range(720)]
    MarketPrice.objects.bulk_create(
        [
            MarketPrice(starts_at=hour, series=series, price=0, publication=1, first_seen_at=NOW)
            for hour in hours
            for series in ("day_ahead", "system_marginal")
        ]
    )
    SystemDirection.objects.bulk_create(
        [
            SystemDirection(starts_at=hour, direction="short", publication=1, first_seen_at=NOW)
            for hour in hours[:-1]
        ]
    )
    assert not settled()
    SystemDirection.objects.create(
        starts_at=hours[-1], direction="balanced", publication=1, first_seen_at=NOW
    )
    assert not settled(NOW)
    feed.settled_month = None
    feed.save()
    assert not settled()
    feed.settled_month = START.date()
    feed.save()
    assert settled()


def test_one_failed_query_does_not_poison_other_months(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "PYRACAST_MARKET_RULES_DIR", str(tmp_path))
    monkeypatch.setattr(months, "_next_refresh", None)

    def interrupted(start: datetime, stop: datetime) -> object:
        if start == START:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 / 0")
        return read_market_prices(start, stop)

    with monkeypatch.context() as patch:
        patch.setattr(months, "read_market_prices", interrupted)
        with pytest.raises(ExceptionGroup) as failure:
            months.refresh_months(NOW)
    assert len(failure.value.exceptions) == 1
    assert (tmp_path / "month-2026-12.json").exists()
    assert not (tmp_path / "month-2026-11.json").exists()
    months.refresh_months(NOW + timedelta(minutes=1))
    assert (tmp_path / "month-2026-11.json").exists()
