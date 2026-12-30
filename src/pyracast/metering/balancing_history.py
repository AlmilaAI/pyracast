import logging
from collections.abc import Set
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import partial
from math import ceil
from typing import Literal

from django.db import connection, transaction
from django.db.models import CharField, DateField, DateTimeField, Func, OuterRef, Subquery, Value
from django.db.models.functions import Cast, Coalesce, Concat, TruncDate

from pyracast.accounts.fairness import advance_discovery_cursor
from pyracast.accounts.models import ServiceCursor
from pyracast.epias import TIMEZONE, EpiasCall, EpiasError, kgup_day_bounds, response_changed
from pyracast.metering.market_calendar import PRICE_HOURS, newest_balancing_day
from pyracast.metering.market_price_models import PriceSeries

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
HISTORY_CHUNK_DAYS = 31


def balancing_gap(first: date, last: date) -> date | None:
    # Only complete pairs commit, so publication one at midnight identifies a held day.
    if last < first:
        return None
    # The unique scalar lookup avoids hashing the entire price series for a long interval.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT %s::date - min(days.n)
            FROM generate_series(0, %s) AS days(n)
            WHERE (
                SELECT p.starts_at FROM metering_marketprice p
                WHERE p.series = %s AND p.publication = 1
                  AND p.starts_at = ((%s::date - days.n)::timestamp AT TIME ZONE %s)
            ) IS NULL
            """,
            [last, (last - first).days, PriceSeries.SYSTEM_MARGINAL, last, TIMEZONE.key],
        )
        row: tuple[date | None] = cursor.fetchone()
        return row[0]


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


@dataclass(slots=True)
class BalancingHistory:
    prefix: str
    values: dict[str, int]
    changes: dict[str, int] = field(default_factory=dict)

    @classmethod
    def load(cls, feed_id: int) -> BalancingHistory:
        prefix = f"smf:{feed_id}:"
        rows = ServiceCursor.objects.filter(workspace_id=0, scope__startswith=prefix)
        return cls(
            prefix,
            {
                scope.removeprefix(prefix): value
                for scope, value in rows.values_list("scope", "last_item_id")
            },
        )

    def save(self, now: datetime) -> None:
        for name, value in self.changes.items():
            advance_discovery_cursor(self.prefix + name, value, now)

    def _day(self, name: str) -> date | None:
        value = self.changes.get(name, self.values.get(name))
        return date.fromordinal(value) if value else None

    def _set_day(self, name: str, day: date) -> None:
        self.changes[name] = day.toordinal()

    def operational_start(self) -> date | None:
        return self._day("operational")

    def start(self, first: date) -> None:
        self._set_day("operational", first)
        self._set_day("before", first)

    def retry_at(self, name: Literal["repair", "settlement"]) -> datetime | None:
        value = self.changes.get(name, self.values.get(name))
        return datetime.fromtimestamp(value, TIMEZONE) if value else None

    def settlement_retry(self, until: datetime | None) -> None:
        self.changes["settlement"] = ceil(until.timestamp()) if until else 0

    def defer_repair(self, first: date, until: datetime, now: datetime) -> None:
        # Keep sweeping earlier windows without postponing the first retry.
        retry = self.retry_at("repair")
        self.changes["repair"] = ceil((retry if retry and retry > now else until).timestamp())
        self._set_day("repair_before", first)

    def repair_through(self, last: date, now: datetime) -> date:
        retry = self.retry_at("repair")
        if retry and retry > now and (before := self._day("repair_before")):
            return min(last, before - DAY)
        return last

    def recent_gap(self, first: date, newest: date, now: datetime) -> date | None:
        gap = balancing_gap(first, newest)
        if gap is None or gap >= newest - DAY:
            return gap
        through = self.repair_through(newest, now)
        return balancing_gap(first, through) if gap > through else gap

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
        self._set_day("pending", first)
        self._set_day("resume", newest_balancing_day(now) + DAY)

    def failed(self, first: date, last: date, error: Exception, now: datetime) -> None:
        if not isinstance(error, EpiasError) or error.call not in (
            EpiasCall.SYSTEM_MARGINAL,
            EpiasCall.SYSTEM_DIRECTION,
        ):
            return
        if response_changed(error) or (not error.retryable and error.http_status in (400, 422)):
            self._set_day("blocked", first)
            self._set_day("pending", first)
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
            self._set_day("confirmation", first)
            self._defer(first, now)
        else:
            self._set_day("before", first)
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
