import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Exists, Max, Min, OuterRef, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import log_failure
from pyracast.epias import TIMEZONE, EpiasClient, EpiasError, EpiasPrice, kgup_day_bounds
from pyracast.metering import market_admission
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_calendar import (
    PRICE_ALARM,
    PRICE_SLIP_END,
    PRICES_FINAL,
    newest_priced_day,
)
from pyracast.metering.market_price_models import MarketPrice, MarketPriceFeed, PriceSeries
from pyracast.metering.market_priority import (
    PRICE,
    ExtraLiveDue,
    connected_plants,
    due_price_feeds,
    price_hours_open,
)
from pyracast.metering.models import MarketAccount

DAY = timedelta(days=1)
RETRY = timedelta(minutes=5)
SLOW_RETRY = timedelta(hours=1)
HISTORY_CHUNK_DAYS = 31
MARKET_OPENED = date(2011, 12, 1)
logger = logging.getLogger(__name__)


def day_ahead_prices(day: date, *, known_at: datetime | None = None) -> tuple[MarketPrice, ...]:
    """Every hour of the day in order, or nothing until the final prices are collected.

    `known_at` answers with the values a reader saw at that time.
    """
    start, stop = kgup_day_bounds(day)
    rows = MarketPrice.objects.filter(
        series=PriceSeries.DAY_AHEAD, starts_at__gte=start, starts_at__lt=stop
    )
    if known_at is not None:
        rows = rows.filter(first_seen_at__lte=known_at)
    return tuple(rows.order_by("starts_at", "-publication").distinct("starts_at"))


def missing_price_condition(now: datetime, *, watched_since: datetime) -> Q:
    expected = newest_priced_day(now, PRICE_ALARM)
    return _missing_through(expected, watched_since) & (
        ~_only_unpublished(expected, now, overdue_before=watched_since)
        | _missing_through(expected - DAY, watched_since)
    )


def _only_unpublished(day: date, now: datetime, *, overdue_before: datetime) -> Q:
    """Feeds whose last read was answered while the market could still publish `day` late.

    A feed keeps only the time of its next read: RETRY after an answer without the day, later
    after a refusal, past when reads do not run. The account keeps a failed call until one
    succeeds.
    """
    slip_ends = datetime.combine(day - DAY, PRICE_SLIP_END, TIMEZONE)
    failed = MarketAccount.objects.exclude(last_call="")
    return Q(
        ~Exists(failed),
        available_at__gte=overdue_before,
        available_at__lte=now + RETRY,
        available_at__lt=slip_ends + RETRY,
    )


def _missing_through(expected: date, watched_since: datetime) -> Q:
    """Feeds with a gap before `expected`, or without that day though watched for long enough."""
    prices = MarketPrice.objects.filter(series=OuterRef("series"))
    following = MarketPrice.objects.filter(
        series=OuterRef("series"), starts_at=OuterRef("starts_at") + timedelta(hours=1)
    )
    expected_start = kgup_day_bounds(expected)[0]
    gap = prices.filter(~Exists(following), starts_at__lt=expected_start)
    arrived = prices.filter(starts_at=expected_start)
    return Q(Exists(gap)) | (Q(created_at__lt=watched_since) & Q(~Exists(arrived)))


def watch_market_prices(now: datetime) -> None:
    if not price_hours_open(now):
        return
    for series in PriceSeries:
        watched = MarketPriceFeed.objects.filter(series=series)
        if connected_plants().filter(~Exists(watched)).exists():
            MarketPriceFeed.objects.bulk_create(
                [MarketPriceFeed(series=series, available_at=now, created_at=now)],
                ignore_conflicts=True,
            )


@dataclass(frozen=True, slots=True)
class Claim:
    feed_id: int
    token: UUID
    first: date
    last: date


def _days_back(newest: date, first: date) -> Iterator[date]:
    return (newest - offset * DAY for offset in range((newest - first).days + 1))


def _wanted_days(series: str, now: datetime) -> tuple[date, date] | None:
    newest = newest_priced_day(now)
    production_start = connected_plants().aggregate(
        day=Min("plant__current_configuration__production_start")
    )["day"]
    first = max(min(production_start or newest, newest - DAY), MARKET_OPENED)
    stored = set(
        MarketPrice.objects.filter(series=series, starts_at__gte=kgup_day_bounds(first)[0])
        .values_list(TruncDate("starts_at", tzinfo=TIMEZONE), flat=True)
        .distinct()
    )
    recent = next((day for day in _days_back(newest, newest - DAY) if day not in stored), None)
    if recent is not None:
        # The daily call also reads the day before, so a correction of its prices is seen.
        return newest - DAY, recent
    oldest = min(stored)
    # Older gaps go last: a day the provider never answers must not hold back earlier history.
    missing = (
        oldest - DAY
        if oldest > first
        else next((day for day in _days_back(newest, first) if day not in stored), None)
    )
    if missing is None:
        return None
    return max(first, missing - (HISTORY_CHUNK_DAYS - 1) * DAY), missing


def _next_check(claim: Claim, series: str, now: datetime, error: Exception | None) -> datetime:
    newest = newest_priced_day(now)
    wanted = _wanted_days(series, now)
    next_final = datetime.combine(newest, PRICES_FINAL, TIMEZONE)
    if wanted is None:
        return next_final
    if error is None and wanted[1] != claim.last:
        return now
    refused = isinstance(error, EpiasError) and not error.retryable
    if wanted[1] == newest and not refused:
        return now + RETRY
    return min(now + SLOW_RETRY, next_final)


def _claim(
    feed_id: int,
    now: datetime,
    *,
    extra_live_due: ExtraLiveDue | None,
) -> Claim | None:
    skipped = market_admission.probe_reserved(PRICE, feed_id, now, extra_live_due=extra_live_due)
    with transaction.atomic():
        if not market_admission.may_claim(
            PRICE,
            feed_id,
            now,
            require_reservation=True,
            extra_live_due=extra_live_due,
            skipped=skipped,
        ):
            return None
        feed = due_price_feeds(now).select_for_update(of=("self",)).filter(pk=feed_id).first()
        if feed is None:
            return None
        newest = newest_priced_day(now)
        wanted = _wanted_days(feed.series, now) or (newest - DAY, newest)
        token = uuid4()
        market_admission.grant(PRICE, feed_id, token, now + ACTORS[PRICE].lease)
        return Claim(feed_id, token, *wanted)


def _store(series: str, days: Mapping[date, tuple[EpiasPrice, ...]], seen_at: datetime) -> None:
    for day, prices in days.items():
        start, stop = kgup_day_bounds(day)
        rows = MarketPrice.objects.filter(series=series, starts_at__gte=start, starts_at__lt=stop)
        known = dict(rows.order_by("publication").values_list("starts_at", "price"))
        publication = (rows.aggregate(last=Max("publication"))["last"] or 0) + 1
        MarketPrice.objects.bulk_create(
            MarketPrice(
                series=series,
                starts_at=hour.starts_at,
                publication=publication,
                price=hour.price,
                first_seen_at=seen_at,
            )
            for hour in prices
            if known.get(hour.starts_at) != hour.price
        )


@transaction.atomic
def _finish(
    claim: Claim, clock: Clock, result: Mapping[date, tuple[EpiasPrice, ...]] | Exception
) -> bool:
    now = clock.now()
    error = result if isinstance(result, Exception) else None
    if not market_admission.finish_permit(claim.token, now, error):
        return False
    feed = MarketPriceFeed.objects.select_for_update().get(pk=claim.feed_id)
    if not isinstance(result, Exception):
        _store(feed.series, result, now)
    feed.available_at = _next_check(claim, feed.series, now, error)
    feed.save(update_fields=("available_at",))
    return error is None


def collect_market_price(
    feed_id: int,
    *,
    now: datetime | None = None,
    client: EpiasClient | None = None,
    extra_live_due: ExtraLiveDue | None = None,
) -> bool:
    clock = Clock(now or timezone.now())
    claim = claim_unless_contended(
        PRICE,
        feed_id,
        lambda: _claim(
            feed_id,
            clock.entered,
            extra_live_due=extra_live_due,
        ),
    )
    if claim is None:
        return False
    try:
        with market_admission.request_scope(claim.token, clock, lambda: True):
            days = (client or get_epias_client()).day_ahead_prices(
                claim.first,
                claim.last,
                deadline=clock.started + LAST_REQUEST_START.total_seconds(),
            )
    except Exception as error:
        log_failure(logger, "market_price_collection_failed", error, last_day=claim.last)
        _finish(claim, clock, error)
        if not isinstance(error, EpiasError):
            raise
        return False
    return _finish(claim, clock, days)


def deliver_market_price(feed_id: int, *, extra_live_due: ExtraLiveDue | None = None) -> None:
    collect_market_price(feed_id, extra_live_due=extra_live_due)
