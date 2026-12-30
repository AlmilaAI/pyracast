import logging
from collections.abc import Set
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import partial
from math import ceil

from django.db import transaction
from django.db.models import CharField, DateField, DateTimeField, Func, OuterRef, Subquery, Value
from django.db.models.functions import Cast, Coalesce, Concat, TruncDate

from pyracast.accounts.fairness import advance_discovery_cursor, read_discovery_cursor
from pyracast.accounts.models import ServiceCursor
from pyracast.epias import TIMEZONE, EpiasCall, EpiasError, kgup_day_bounds, response_changed
from pyracast.metering.market_calendar import PRICE_HOURS, newest_balancing_day
from pyracast.metering.market_price_models import MarketPrice, PriceSeries

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
HISTORY_CHUNK_DAYS = 31


def balancing_gap(first: date, last: date) -> date | None:
    # Only complete pairs commit, so publication one at midnight identifies a held day.
    days = (last - offset * DAY for offset in range((last - first).days + 1))
    starts = {kgup_day_bounds(day)[0]: day for day in days}
    held = set(
        MarketPrice.objects.filter(
            series=PriceSeries.SYSTEM_MARGINAL, publication=1, starts_at__in=starts
        ).values_list("starts_at", flat=True)
    )
    return next((day for stamp, day in starts.items() if stamp not in held), None)


def operational_midnight() -> Func:
    scope = Concat(
        Value("smf:"), Cast(OuterRef(OuterRef("pk")), CharField()), Value(":operational")
    )
    boundary = ServiceCursor.objects.filter(scope=scope, workspace_id=0).values("last_item_id")
    # Decode the ordinal in the health query. Before the first successful live
    # pair, watch from the feed's first eligible delivery day.
    fixed = Func(
        Subquery(boundary),
        template="(DATE '0001-01-01' + (%(expressions)s::int - 1))",
        output_field=DateField(),
    )
    initial = TruncDate(
        Cast(OuterRef("created_at"), DateTimeField()) - timedelta(hours=PRICE_HOURS[0].hour),
        tzinfo=TIMEZONE,
    ) - Value(2)
    return Func(
        Value(TIMEZONE.key),
        Func(
            Coalesce(fixed, initial, output_field=DateField()),
            template="(%(expressions)s)::timestamp",
        ),
        function="timezone",
        output_field=DateTimeField(),
    )


def window(first: date, last: date) -> tuple[date, date]:
    first = max(first, last - (HISTORY_CHUNK_DAYS - 1) * DAY)
    # Before permanent UTC+3 a 31-day Istanbul window could contain 745 hours.
    start, stop = kgup_day_bounds(first)[0], kgup_day_bounds(last)[1]
    if stop.astimezone(UTC) - start.astimezone(UTC) > HISTORY_CHUNK_DAYS * DAY:
        first += DAY
    return first, last


@dataclass(frozen=True, slots=True)
class BalancingHistory:
    feed_id: int

    def _scope(self, name: str) -> str:
        return f"smf:{self.feed_id}:{name}"

    def _day(self, name: str) -> date | None:
        value = read_discovery_cursor(self._scope(name))
        return date.fromordinal(value) if value else None

    def _save(self, name: str, day: date, now: datetime) -> None:
        advance_discovery_cursor(self._scope(name), day.toordinal(), now)

    def operational_start(self) -> date | None:
        return self._day("operational")

    def start(self, first: date, now: datetime) -> None:
        self._save("operational", first, now)
        self._save("before", first, now)

    def repair_after(self) -> datetime | None:
        value = read_discovery_cursor(self._scope("repair"))
        return datetime.fromtimestamp(value, TIMEZONE) if value else None

    def defer_repair(self, until: datetime, now: datetime) -> None:
        advance_discovery_cursor(self._scope("repair"), ceil(until.timestamp()), now)

    def next_window(self, floor: date, now: datetime) -> tuple[date, date] | None:
        before = self._day("before")
        if before is None or before <= floor or self._day("blocked"):
            return None
        if (resume := self._day("resume")) and resume > newest_balancing_day(now):
            return None
        # A newly discovered plan must not enlarge a window awaiting confirmation.
        pending = self._day("pending")
        if pending is not None and pending < before:
            return max(floor, pending), before - DAY
        return window(floor, before - DAY)

    def _defer(self, first: date, now: datetime) -> None:
        self._save("pending", first, now)
        self._save("resume", newest_balancing_day(now) + DAY, now)

    def failed(self, first: date, last: date, error: Exception, now: datetime) -> None:
        if not isinstance(error, EpiasError) or error.call not in (
            EpiasCall.SYSTEM_MARGINAL,
            EpiasCall.SYSTEM_DIRECTION,
        ):
            return
        if response_changed(error) or (not error.retryable and error.http_status in (400, 422)):
            self._save("blocked", first, now)
            self._save("pending", first, now)
            event = "market_history_blocked"
        elif error.received and str(error) == "epias_request_failed":
            self._defer(first, now)
            event = "market_history_deferred"
        else:
            return
        transaction.on_commit(
            partial(
                logger.error,
                "%s first=%s last=%s endpoint=%s reason=%s",
                event,
                first,
                last,
                error.call,
                error.http_status or str(error),
            )
        )

    def answered(
        self, first: date, last: date, prices: Set[date], directions: Set[date], now: datetime
    ) -> None:
        paired = prices & directions
        confirm = not paired and self._day("confirmation") is None
        if confirm:
            self._save("confirmation", first, now)
            self._defer(first, now)
        else:
            self._save("before", first, now)
        days = (first + offset * DAY for offset in range((last - first).days + 1))
        omitted = ",".join(day.isoformat() for day in days if day not in paired)
        transaction.on_commit(
            partial(
                logger.info,
                "market_history_range first=%s last=%s smf_days=%d direction_days=%d "
                "paired=%d omitted=%s action=%s",
                first,
                last,
                len(prices),
                len(directions),
                len(paired),
                omitted or "-",
                "confirm" if confirm else "advance",
            )
        )
