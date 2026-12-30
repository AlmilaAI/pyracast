import fcntl
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from django.db.models import Count, Max, Value
from django.db.models.functions import TruncMonth

from pyracast.db import read_snapshot
from pyracast.epias import TIMEZONE, kgup_day_bounds
from pyracast.error_cost import Direction
from pyracast.market_rules.error_cost_reads import read_market_prices
from pyracast.market_rules.publication import destination, replace_file
from pyracast.metering.market_coverage import FIRST_MONTH
from pyracast.metering.market_price_models import (
    MarketPrice,
    MarketPriceFeed,
    PriceSeries,
    SystemDirection,
)
from pyracast.settlement_calendar import next_month_first, settlement_calendar

_next_refresh: datetime | None = None


def refresh_months(now: datetime) -> None:
    global _next_refresh
    if destination() is None or (_next_refresh and now < _next_refresh):
        return
    _next_refresh = now + timedelta(minutes=5)
    reconcile_months(now)


def _signatures(last: date) -> dict[date, dict[str, object]]:
    start = kgup_day_bounds(FIRST_MONTH)[0]
    stop = kgup_day_bounds(next_month_first(last))[0]
    month = TruncMonth("starts_at", tzinfo=TIMEZONE)
    prices = (
        MarketPrice.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .values("series", month=month)
        .annotate(count=Count("pk"), observed=Max("first_seen_at"), latest=Max("publication"))
    )
    directions = (
        SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        .values(series=Value("direction"), month=month)
        .annotate(count=Count("pk"), observed=Max("first_seen_at"), latest=Max("publication"))
    )
    result: dict[date, dict[str, object]] = defaultdict(dict)
    for row in prices.union(directions, all=True):
        result[row["month"].date()][row["series"]] = [
            row["count"],
            row["observed"].isoformat(),
            row["latest"],
        ]
    return result


def _snapshot(first: date, settled: bool) -> bytes:
    start = kgup_day_bounds(first)[0]
    stop = kgup_day_bounds(next_month_first(first))[0]
    prices = read_market_prices(start, stop)
    rows = []
    hour = start
    while hour < stop:
        price = prices.get(hour)
        rows.append(
            (
                str(price.day_ahead) if price and price.day_ahead is not None else None,
                str(price.balancing) if price and price.balancing is not None else None,
                "deficit"
                if price and price.direction == Direction.SHORT
                else price.direction
                if price
                else None,
            )
        )
        hour += timedelta(hours=1)
    return json.dumps(
        dict(version=1, month=first.strftime("%Y-%m"), settled=settled, rows=rows),
        separators=(",", ":"),
    ).encode()


def _unchanged(file: Path, check: Path, signature: str) -> str | None:
    try:
        record = json.loads(check.read_bytes())
        if record["signature"] == signature:
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            if record["digest"] == digest:
                return digest
    except OSError, ValueError, TypeError, KeyError:
        pass
    return None


def _publish(file: Path, first: date, now: datetime, series: object, settled: bool) -> None:
    check = file.with_suffix(".check")
    fingerprint = json.dumps([1, series, settled], sort_keys=True)
    signature = hashlib.sha256(fingerprint.encode()).hexdigest()
    digest = _unchanged(file, check, signature)
    if not digest:
        check.unlink(missing_ok=True)
        content = _snapshot(first, settled)
        replace_file(file, content)
        digest = hashlib.sha256(content).hexdigest()
    record = dict(signature=signature, digest=digest, checked=now.isoformat())
    replace_file(check, json.dumps(record).encode())


def reconcile_months(now: datetime, *, force: bool = False) -> None:
    register = destination()
    if not register:
        return
    root = register.parent
    today = now.astimezone(TIMEZONE).date()
    months = {}
    first = FIRST_MONTH
    while first <= today:
        months[first] = root / f"month-{first:%Y-%m}.json"
        first = next_month_first(first)
    errors = []
    with (root / ".months.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if force:
            for marker in root.glob("month-*.check"):
                marker.unlink()
            for old in root.glob("month-*.json"):
                if old not in months.values():
                    old.unlink()
        with read_snapshot():
            signatures = _signatures(today)
            through = (
                MarketPriceFeed.objects.filter(series=PriceSeries.SYSTEM_MARGINAL)
                .values_list("settled_month", flat=True)
                .first()
            )
            for first, file in months.items():
                try:
                    settled = bool(
                        through
                        and through >= first
                        and today >= settlement_calendar(first).review_on
                    )
                    _publish(file, first, now, signatures.get(first), settled)
                except Exception as exc:
                    errors.append(exc)
    if errors:
        raise ExceptionGroup("Market month publication failed", errors)
