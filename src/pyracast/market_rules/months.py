import fcntl
import hashlib
import json
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

from django.db import transaction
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

INTERVAL = timedelta(minutes=5)
RETRY = timedelta(minutes=1)


class MonthRefresh:
    """Starts due, so a new process brings every month file up to date at once."""

    def __init__(self) -> None:
        self._due_at: datetime | None = None

    def run(self, now: datetime) -> None:
        if destination() is None or (self._due_at and now < self._due_at):
            return
        self._due_at = now + RETRY
        reconcile_months(now)
        self._due_at = now + INTERVAL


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


def _snapshot(first: date, eligible: bool, now: datetime) -> bytes:
    start = kgup_day_bounds(first)[0]
    stop = kgup_day_bounds(next_month_first(first))[0]
    # Roll back a failed query without losing the shared read snapshot.
    with transaction.atomic():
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
    data = dict(
        version=1,
        month=first.strftime("%Y-%m"),
        settled=eligible and all(None not in row for row in rows),
        rows=rows,
        checked=now.isoformat(),
    )
    checksum = hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()
    return json.dumps({**data, "checksum": checksum}, separators=(",", ":")).encode()


def _previous(file: Path) -> tuple[str, str] | None:
    try:
        record = json.loads(file.with_suffix(".check").read_bytes())
        digest = hashlib.sha256(file.read_bytes()).hexdigest()
        return (record["signature"], digest) if record["digest"] == digest else None
    except OSError, ValueError, TypeError, KeyError:
        return None


def _prepare(
    months: dict[date, Path], now: datetime, force: bool, errors: list[Exception]
) -> dict[Path, tuple[bytes | None, bytes]]:
    today = now.astimezone(TIMEZONE).date()
    previous = {} if force else {file: _previous(file) for file in months.values()}
    pending = {}
    with read_snapshot():
        signatures = _signatures(today)
        through = (
            MarketPriceFeed.objects.filter(series=PriceSeries.SYSTEM_MARGINAL)
            .values_list("settled_month", flat=True)
            .first()
        )
        for first, file in months.items():
            try:
                eligible = bool(
                    through and through >= first and today >= settlement_calendar(first).review_on
                )
                fingerprint = json.dumps([2, signatures.get(first), eligible], sort_keys=True)
                signature = hashlib.sha256(fingerprint.encode()).hexdigest()
                prior = previous.get(file)
                content = None
                if prior and prior[0] == signature:
                    digest = prior[1]
                else:
                    content = _snapshot(first, eligible, now)
                    digest = hashlib.sha256(content).hexdigest()
                record = dict(signature=signature, digest=digest, checked=now.isoformat())
                pending[file] = content, json.dumps(record).encode()
            except Exception as exc:
                errors.append(exc)
    return pending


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
    errors: list[Exception] = []
    with (root / ".months.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if force:
            for old in root.glob("month-*.json"):
                if old not in months.values():
                    old.unlink()
                    old.with_suffix(".check").unlink(missing_ok=True)
        for file, (content, marker) in _prepare(months, now, force, errors).items():
            try:
                if content is not None:
                    replace_file(file, content)
                replace_file(file.with_suffix(".check"), marker)
            except OSError as exc:
                errors.append(exc)
    if errors:
        raise ExceptionGroup("Market month publication failed", errors)
