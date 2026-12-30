import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import (
    Count,
    DurationField,
    Exists,
    ExpressionWrapper,
    Max,
    OuterRef,
    Q,
    Value,
)
from django.db.models.functions import TruncDate
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import log_failure, log_retry, log_yield
from pyracast.epias import (
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasDirection,
    EpiasError,
    EpiasPrice,
    kgup_day_bounds,
    response_changed,
)
from pyracast.metering import market_admission
from pyracast.metering.balancing_history import (
    HISTORY_CHUNK_DAYS,
    BalancingHistory,
    balancing_gap,
    operational_midnight,
    window,
)
from pyracast.metering.client import get_epias_client
from pyracast.metering.market_calendar import (
    PRICE_ALARM,
    PRICE_HOURS,
    PRICE_SLIP_END,
    PRICES_FINAL,
    calendar_month,
    newest_balancing_day,
    newest_priced_day,
    newest_settled_month,
    recent_balancing_start,
)
from pyracast.metering.market_price_models import (
    MarketPrice,
    MarketPriceFeed,
    PriceSeries,
    SystemDirection,
)
from pyracast.metering.market_priority import (
    PRICE,
    ExtraLiveDue,
    connected_plants,
    due_price_feeds,
    first_price_day,
    price_hours_open,
    published_price_day,
)

DAY = timedelta(days=1)
RETRY = timedelta(minutes=5)
SLOW_RETRY = timedelta(hours=1)
logger = logging.getLogger(__name__)


def _series_prices(
    series: PriceSeries, day: date, *, known_at: datetime | None = None
) -> tuple[MarketPrice, ...]:
    start, stop = kgup_day_bounds(day)
    rows = MarketPrice.objects.filter(series=series, starts_at__gte=start, starts_at__lt=stop)
    if known_at is not None:
        rows = rows.filter(first_seen_at__lte=known_at)
    return tuple(rows.order_by("starts_at", "-publication").distinct("starts_at"))


def day_ahead_prices(day: date, *, known_at: datetime | None = None) -> tuple[MarketPrice, ...]:
    """Every hour of the day in order, or nothing until the final prices are collected.

    `known_at` answers with the values a reader saw at that time.
    """
    return _series_prices(PriceSeries.DAY_AHEAD, day, known_at=known_at)


def system_marginal_prices(
    day: date, *, known_at: datetime | None = None
) -> tuple[MarketPrice, ...]:
    """Every hour's system marginal price in order, or nothing until collected with direction."""
    return _series_prices(PriceSeries.SYSTEM_MARGINAL, day, known_at=known_at)


def system_directions(
    day: date, *, known_at: datetime | None = None
) -> tuple[SystemDirection, ...]:
    """Every hour's balancing system direction in order, or nothing until collected with SMF."""
    start, stop = kgup_day_bounds(day)
    rows = SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=stop)
    if known_at is not None:
        rows = rows.filter(first_seen_at__lte=known_at)
    return tuple(rows.order_by("starts_at", "-publication").distinct("starts_at"))


def missing_price_condition(now: datetime, *, watched_since: datetime) -> Q:
    day_ahead = newest_priced_day(now, PRICE_ALARM)
    balancing = newest_balancing_day(now, PRICE_ALARM)
    day_ahead_missing = Q(series=PriceSeries.DAY_AHEAD) & (
        _missing_through(day_ahead, watched_since)
        & (
            ~_only_unpublished(day_ahead, watched_since=watched_since)
            | _missing_through(day_ahead - DAY, watched_since)
        )
    )
    # Allow the review day for collection before checking the last due balancing day.
    balancing_missing = Q(series=PriceSeries.SYSTEM_MARGINAL) & (
        _missing_balancing(balancing, watched_since)
        | _not_read_since_settlement(newest_settled_month(balancing))
    )
    return day_ahead_missing | balancing_missing


def _only_unpublished(day: date, *, watched_since: datetime) -> Q:
    """Feeds whose last read was answered while the market could still publish `day` late."""
    slip_ends = datetime.combine(day - DAY, PRICE_SLIP_END, TIMEZONE)
    return Q(answered_at__gte=watched_since - RETRY, answered_at__lt=slip_ends)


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


def _first_live_day(feed: MarketPriceFeed) -> date:
    return newest_balancing_day(feed.created_at) - DAY


def _missing_balancing(expected: date, watched_since: datetime) -> Q:
    start = operational_midnight()
    stop = kgup_day_bounds(expected)[1]
    held = MarketPrice.objects.filter(
        series=PriceSeries.SYSTEM_MARGINAL, publication=1, starts_at__gte=start, starts_at__lt=stop
    )
    # The first publication is unique per hour. Compare elapsed hours so the
    # first missing day and historical clock changes are both accounted for.
    duration = ExpressionWrapper(
        Count("starts_at") * Value(timedelta(hours=1)), output_field=DurationField()
    )
    complete = held.values("series").annotate(covered=duration).filter(covered=Value(stop) - start)
    return Q(created_at__lt=watched_since) & Q(~Exists(complete))


def _not_read_since_settlement(month: date) -> Q:
    start, stop = kgup_day_bounds(month)[0], kgup_day_bounds(calendar_month(month)[1])[1]
    held = MarketPrice.objects.filter(
        series=OuterRef("series"), starts_at__gte=start, starts_at__lt=stop
    )
    return Q(settled_month__lt=month) & Q(Exists(held))


def watch_market_prices(now: datetime) -> None:
    present = (
        connected_plants()
        .annotate(
            day_ahead=Exists(MarketPriceFeed.objects.filter(series=PriceSeries.DAY_AHEAD)),
            balancing=Exists(MarketPriceFeed.objects.filter(series=PriceSeries.SYSTEM_MARGINAL)),
        )
        .values_list("day_ahead", "balancing")
        .first()
    )
    if present is None:
        return
    missing = [series for series, exists in zip(PriceSeries, present, strict=True) if not exists]
    if not missing:
        return
    MarketPriceFeed.objects.bulk_create(
        [
            MarketPriceFeed(
                series=series,
                available_at=now,
                created_at=now,
                settled_month=_settled_before_first_read(series, now),
            )
            for series in missing
        ],
        ignore_conflicts=True,
    )


def _settled_before_first_read(series: PriceSeries, now: datetime) -> date | None:
    if series == PriceSeries.SYSTEM_MARGINAL:
        return newest_settled_month(now.astimezone(TIMEZONE).date())
    return None


@dataclass(frozen=True, slots=True)
class Wanted:
    first: date
    last: date
    settled_month: date | None = None
    history: bool = False
    repair: bool = False


@dataclass(frozen=True, slots=True)
class Claim:
    feed_id: int
    series: str
    token: UUID
    wanted: Wanted
    history: BalancingHistory | None


@dataclass(frozen=True, slots=True)
class PriceBatch:
    prices: Mapping[date, tuple[EpiasPrice, ...]]
    directions: Mapping[date, tuple[EpiasDirection, ...]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _FinishResult:
    succeeded: bool
    deferred: bool = False


def _days_back(newest: date, first: date) -> Iterator[date]:
    return (newest - offset * DAY for offset in range((newest - first).days + 1))


def _next_publication(series: str, now: datetime) -> datetime:
    if series == PriceSeries.SYSTEM_MARGINAL:
        return datetime.combine(newest_balancing_day(now) + 2 * DAY, PRICE_HOURS[0], TIMEZONE)
    return datetime.combine(newest_priced_day(now), PRICES_FINAL, TIMEZONE)


def _month_to_settle(feed: MarketPriceFeed, now: datetime) -> date | None:
    """The oldest held month due for a post-notification re-read."""
    eligible_through = newest_settled_month(now.astimezone(TIMEZONE).date())
    if feed.settled_month is None or feed.settled_month >= eligible_through:
        return None
    settled_through = kgup_day_bounds(calendar_month(feed.settled_month)[1])[1]
    # Called once the newest days are held, so a later price always exists.
    oldest = MarketPrice.objects.filter(
        series=feed.series, starts_at__gte=settled_through
    ).earliest("starts_at")
    month = oldest.starts_at.astimezone(TIMEZONE).date().replace(day=1)
    return month if month <= eligible_through else None


def _held_days(series: str, first: date, last: date) -> set[date]:
    start, stop = kgup_day_bounds(first)[0], kgup_day_bounds(last)[1]
    return set(
        MarketPrice.objects.filter(series=series, starts_at__gte=start, starts_at__lt=stop)
        .values_list(TruncDate("starts_at", tzinfo=TIMEZONE), flat=True)
        .distinct()
    )


def _balancing_days(
    feed: MarketPriceFeed, newest: date, floor: date, now: datetime, history: BalancingHistory
) -> Wanted | None:
    start = history.operational_start()
    recent_start = max(start or floor, recent_balancing_start(now))
    gap = history.recent_gap(recent_start, newest, now)
    if gap and gap >= newest - DAY:
        return Wanted(newest - DAY, gap)
    if start is None:
        # Freeze the contiguous tail before the first history reply can extend it.
        last_gap = gap or balancing_gap(floor, recent_start - DAY)
        tail = last_gap + DAY if last_gap else floor
        start = max(floor, min(tail, _first_live_day(feed), recent_balancing_start(now)))
        history.start(start)
    retry = history.retry_at("settlement")
    if (retry is None or retry <= now) and (month := _month_to_settle(feed, now)) is not None:
        return Wanted(*calendar_month(month), settled_month=month)
    if gap:
        return Wanted(*window(recent_start, gap), repair=True)
    if bounds := history.next_window(floor, now):
        return Wanted(*bounds, history=True)
    if older := balancing_gap(start, history.repair_through(recent_start - DAY, now)):
        return Wanted(*window(start, older), repair=True)
    return None


def _wanted_days(
    feed: MarketPriceFeed, now: datetime, history: BalancingHistory | None
) -> Wanted | None:
    newest = published_price_day(feed.series, now)
    first = first_price_day(feed.series, newest)
    if history is not None:
        return _balancing_days(feed, newest, first, now, history)
    stored = _held_days(feed.series, first, newest)
    recent = next((day for day in _days_back(newest, newest - DAY) if day not in stored), None)
    if recent is not None:
        # The daily call also reads the day before, so a correction of its prices is seen.
        return Wanted(newest - DAY, recent)
    oldest = min(stored)
    # Older gaps go last: a day the provider never answers must not hold back earlier history.
    if oldest > first:
        missing = oldest - DAY
        return Wanted(max(first, missing - (HISTORY_CHUNK_DAYS - 1) * DAY), missing)
    gap = next((day for day in _days_back(newest, first) if day not in stored), None)
    if gap is None:
        return None
    return Wanted(max(first, gap - (HISTORY_CHUNK_DAYS - 1) * DAY), gap)


def _idle_until(series: str, now: datetime, history: BalancingHistory | None) -> datetime:
    publication = _next_publication(series, now)
    if history is None:
        return publication
    for retry in (history.retry_at("settlement"), history.retry_at("repair")):
        if retry and now < retry < publication:
            publication = retry
    return publication


def _next_check(
    claim: Claim, feed: MarketPriceFeed, now: datetime, error: Exception | None
) -> datetime:
    newest = published_price_day(feed.series, now)
    wanted = _wanted_days(feed, now, claim.history)
    if wanted is None:
        if (
            feed.series == PriceSeries.DAY_AHEAD
            and not price_hours_open(now)
            and not MarketPrice.objects.filter(
                series=feed.series,
                publication=1,
                starts_at=kgup_day_bounds(newest_priced_day(now))[0],
            ).exists()
        ):
            return datetime.combine(newest_priced_day(now), time(0), TIMEZONE)
        return _idle_until(feed.series, now, claim.history)
    if error is None and (
        wanted.last != claim.wanted.last or wanted.settled_month != claim.wanted.settled_month
    ):
        return now
    refused = isinstance(error, EpiasError) and not error.retryable
    yielded = isinstance(error, EpiasError) and str(error) == "market_account_unavailable"
    if yielded or (wanted.last == newest and not refused):
        return now + RETRY
    return min(now + SLOW_RETRY, _idle_until(feed.series, now, claim.history))


def _save_progress(
    feed: MarketPriceFeed, history: BalancingHistory | None, now: datetime, *extra_fields: str
) -> None:
    if history is not None:
        history.save(now)
    feed.save(update_fields=("available_at", *extra_fields))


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
        newest = published_price_day(feed.series, now)
        history = (
            BalancingHistory.load(feed.pk) if feed.series == PriceSeries.SYSTEM_MARGINAL else None
        )
        wanted = _wanted_days(feed, now, history)
        if wanted is None:
            if not price_hours_open(now) or history is not None:
                feed.available_at = _idle_until(feed.series, now, history)
                _save_progress(feed, history, now)
                return None
            wanted = Wanted(newest - DAY, newest)
        token = uuid4()
        market_admission.grant(PRICE, feed_id, token, now + ACTORS[PRICE].lease)
        return Claim(feed_id, feed.series, token, wanted, history)


def _store_prices(
    series: str, days: Mapping[date, tuple[EpiasPrice, ...]], seen_at: datetime
) -> None:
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


def _store_directions(days: Mapping[date, tuple[EpiasDirection, ...]], seen_at: datetime) -> None:
    for day, directions in days.items():
        start, stop = kgup_day_bounds(day)
        rows = SystemDirection.objects.filter(starts_at__gte=start, starts_at__lt=stop)
        known = dict(rows.order_by("publication").values_list("starts_at", "direction"))
        publication = (rows.aggregate(last=Max("publication"))["last"] or 0) + 1
        SystemDirection.objects.bulk_create(
            SystemDirection(
                starts_at=hour.starts_at,
                publication=publication,
                direction=hour.direction,
                first_seen_at=seen_at,
            )
            for hour in directions
            if known.get(hour.starts_at) != hour.direction
        )


def _store(series: str, batch: PriceBatch, seen_at: datetime) -> None:
    _store_prices(series, batch.prices, seen_at)
    if batch.directions:
        _store_directions(batch.directions, seen_at)


@transaction.atomic
def _finish(claim: Claim, clock: Clock, result: PriceBatch | Exception) -> _FinishResult:
    now = clock.now()
    error = result if isinstance(result, Exception) else None
    if not market_admission.finish_permit(claim.token, now, error):
        return _FinishResult(False)
    feed = MarketPriceFeed.objects.select_for_update().get(pk=claim.feed_id)
    wanted = claim.wanted
    history = claim.history
    feed_error = error
    if isinstance(result, Exception):
        if history and wanted.history:
            history.failed(wanted.first, wanted.last, result, now)
        elif (
            history
            and wanted.settled_month is not None
            and isinstance(result, EpiasError)
            and result.call in (EpiasCall.SYSTEM_MARGINAL, EpiasCall.SYSTEM_DIRECTION)
        ):
            # Admission still enforces account cooldowns. Only this review waits an hour.
            history.settlement_retry(now + SLOW_RETRY)
            feed_error = None
    else:
        if history is not None:
            complete = result.prices.keys() & result.directions.keys()
            if wanted.history:
                history.answered(
                    wanted.first, wanted.last, result.prices.keys(), result.directions.keys(), now
                )
            result = PriceBatch(
                prices={day: result.prices[day] for day in complete},
                directions={day: result.directions[day] for day in complete},
            )
        _store(feed.series, result, now)
        if history and wanted.repair and balancing_gap(wanted.first, wanted.last):
            history.defer_repair(wanted.first, now + SLOW_RETRY, now)
        if history and wanted.settled_month is not None:
            if result.prices.keys() >= _held_days(feed.series, wanted.first, wanted.last):
                feed.settled_month = wanted.settled_month
                history.settlement_retry(None)
            else:
                history.settlement_retry(now + SLOW_RETRY)
        elif (
            history
            and (wanted.history or wanted.repair)
            and feed.settled_month is not None
            and history.retry_at("settlement") is None
        ):
            # First reads after notification count only when no held month awaits review.
            eligible = newest_settled_month(clock.entered.astimezone(TIMEZONE).date())
            feed.settled_month = max(
                (
                    day.replace(day=1)
                    for day in result.prices
                    if feed.settled_month < day.replace(day=1) <= eligible
                ),
                default=feed.settled_month,
            )
    feed.available_at = _next_check(claim, feed, now, feed_error)
    feed.answered_at = now if error is None else None
    _save_progress(feed, history, now, "answered_at", "settled_month")
    return _FinishResult(error is None, deferred=error is not None)


def _log_price_failure(last_day: date, error: Exception, *, deferred: bool) -> None:
    if deferred and type(error) is EpiasError and error.retryable and not response_changed(error):
        if str(error) == "market_account_unavailable":
            log_yield(logger, "market_price_collection_failed", error, last_day=last_day)
        else:
            log_retry(logger, "market_price_collection_failed", error, last_day=last_day)
    else:
        log_failure(logger, "market_price_collection_failed", error, last_day=last_day)


def _fetch(client: EpiasClient, claim: Claim, clock: Clock) -> PriceBatch:
    deadline = clock.started + LAST_REQUEST_START.total_seconds()
    first, last = claim.wanted.first, claim.wanted.last
    if claim.series == PriceSeries.SYSTEM_MARGINAL:
        prices = client.system_marginal_prices(first, last, deadline=deadline)
        market_admission.next_unit_turn(claim.token, clock.now())
        directions = client.system_directions(first, last, deadline=deadline)
        return PriceBatch(prices, directions)
    return PriceBatch(prices=client.day_ahead_prices(first, last, deadline=deadline))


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
        with market_admission.request_scope(
            claim.token, clock, lambda: True, honor_allowance=claim.wanted.history
        ):
            batch = _fetch(client or get_epias_client(), claim, clock)
    except Exception as error:
        result = _finish(claim, clock, error)
        _log_price_failure(claim.wanted.last, error, deferred=result.deferred)
        if not isinstance(error, EpiasError):
            raise
        return False
    return _finish(claim, clock, batch).succeeded


def deliver_market_price(feed_id: int, *, extra_live_due: ExtraLiveDue | None = None) -> None:
    collect_market_price(feed_id, extra_live_due=extra_live_due)
