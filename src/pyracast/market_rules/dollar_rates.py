"""The central bank's buying rate of the US dollar, in which support prices are paid, by day."""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import OuterRef, Subquery
from django.utils import timezone
from dramatiq import Actor

from pyracast.accounts.models import ServiceCursor
from pyracast.background.clock import Clock
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.background.failures import Deferrals, queue_full
from pyracast.epias import TIMEZONE
from pyracast.market_rules.central_bank import (
    Bulletin,
    BulletinError,
    bank_client,
    read_bulletin,
)
from pyracast.market_rules.models import DollarRate
from pyracast.plants.models import PlantRegime, PlantRegimeRow
from pyracast.plants.regime import FIXED_PRICE_SCHEMES
from pyracast.update_clock import past_days_rest

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
# 1 January 2026 had no bulletin, so its rate is the one of the day before.
FIRST_DAY = date(2025, 12, 31)
# Business rule: the law names the rate of the delivery day and is silent on days without a
# bulletin; the last one before them counts. The longest break of 2026 had six days.
CARRIED_AT_MOST = timedelta(days=10)
# Business rule: a bulletin that the bank's numbers promise and that it still denies after a week
# counts as never issued. The rate before it is off by less than 0.1 %, and nobody can enter one.
BELIEVED_AFTER = timedelta(days=7)
DOLLAR_RATE_UNREAD = "dollar_rate_unread"
UNREAD_FOR = timedelta(days=1)
_UNREAD: dict[str, str | int] = {"scope": DOLLAR_RATE_UNREAD, "workspace_id": 0}
_DAYS_AT_ONCE = 100
_FAILURES_AT_ONCE = 3
ASKED = Deferrals(timedelta(hours=1))


@dataclass(frozen=True, slots=True)
class UnreadDay:
    day: date
    # When the bank last said that it has no bulletin, for a day on which that is in doubt.
    denied_at: datetime | None = None
    # From when on that answer is believed; None while nothing but a bulletin settles the day.
    believed_from: datetime | None = None


def rates_between(first: date, last: date) -> dict[date, Decimal]:
    """TL for a US dollar on each day whose rate is known; an unread day has none, nor have the
    days after it until the next bulletin."""
    start = first - CARRIED_AT_MOST
    # Also later days, as the number of the next bulletin tells whether one is missing.
    rows = DollarRate.objects.filter(day__gte=start).order_by("day")
    held = {row.day: row.buying for row in rows}
    doubts = _doubts(rows)
    rates: dict[date, Decimal] = {}
    newest: tuple[date, Decimal] | None = None
    for day in _days(start, last):
        buying = held.get(day)
        if buying is not None:
            newest = day, buying
        elif day not in held or day in doubts:
            newest = None
        if newest and day >= first and day - newest[0] <= CARRIED_AT_MOST:
            rates[day] = newest[1]
    return rates


def _days(first: date, last: date) -> list[date]:
    return [first + back * DAY for back in range((last - first).days + 1)]


def _doubts(rows: Iterable[DollarRate]) -> dict[date, UnreadDay]:
    """The days on which the bank denied a bulletin that its numbers promise, or all of them for
    longer than any holiday, as an address that moved does."""
    doubts: dict[date, UnreadDay] = {}
    before: tuple[date, str] | None = None
    denied: list[DollarRate] = []
    for row in rows:
        if row.bulletin is None:
            denied.append(row)
            continue
        if before is None or _skips(before[1], row.bulletin):
            believed_from = row.read_at + BELIEVED_AFTER
            for empty in denied:
                if empty.read_at < believed_from:
                    doubts[empty.day] = UnreadDay(empty.day, empty.read_at, believed_from)
        before, denied = (row.day, row.bulletin), []
    for empty in denied:
        if before is None or empty.day - before[0] > CARRIED_AT_MOST:
            doubts[empty.day] = UnreadDay(empty.day, empty.read_at)
    return doubts


def _skips(before: str, after: str) -> bool:
    """Whether the bank issued another bulletin between these two; each year begins with 1."""
    (year, number), (next_year, next_number) = (
        map(int, bulletin.split("/")) for bulletin in (before, after)
    )
    return next_number > (number if year == next_year else 0) + 1


def _unread_days(now: datetime) -> list[UnreadDay]:
    """Only days that are over: until then a missing bulletin may still come."""
    rows = list(DollarRate.objects.order_by("day"))
    held = {row.day for row in rows}
    doubts = _doubts(rows)
    yesterday = now.astimezone(TIMEZONE).date() - DAY
    return [
        doubts.get(day, UnreadDay(day))
        for day in _days(FIRST_DAY, yesterday)
        if day not in held or day in doubts
    ]


def _due(unread: Iterable[UnreadDay], now: datetime) -> list[UnreadDay]:
    return [day for day in unread if day.denied_at is None or now - day.denied_at >= DAY]


def _in_turn(due: list[UnreadDay], now: datetime) -> list[UnreadDay]:
    """The newest day, then from the oldest on, one day further each hour: days that cannot be
    read would otherwise use up every run."""
    *older, newest = due
    turn = int(now.timestamp()) // 3600 % max(len(older), 1)
    return [newest, *older[turn:], *older[:turn]]


def _supported_plants() -> bool:
    newest = PlantRegime.objects.filter(plant=OuterRef("plant")).order_by("-revision").values("pk")
    return PlantRegimeRow.objects.filter(
        scheme__in=FIXED_PRICE_SCHEMES, regime=Subquery(newest[:1])
    ).exists()


def dispatch_dollar_rates(actor: Actor[[int], None], *, now: datetime) -> int:
    if ASKED.active(now) or past_days_rest(now):
        return 0
    # No rate is needed before a plant is paid by a fixed price.
    unread = _unread_days(now) if _supported_plants() else []
    # The mark says since when days are unread. It follows the days held and no job touches it, so
    # it also speaks when the queue is full or a job never ends.
    if unread:
        ServiceCursor.objects.get_or_create(**_UNREAD, defaults={"updated_at": now})
        if queue_full(actor, logger):
            return 0
    else:
        ServiceCursor.objects.filter(**_UNREAD).delete()
    ASKED.defer(0, now)
    if not _due(unread, now):
        return 0
    actor.send(0)
    return 1


def deliver_dollar_rates(_: int) -> None:
    clock = Clock(timezone.now())
    due = _due(_unread_days(clock.entered), clock.entered)
    if not due:
        return
    failures = 0
    with bank_client() as bank:
        for unread in _in_turn(due, clock.entered)[:_DAYS_AT_ONCE]:
            if (
                failures == _FAILURES_AT_ONCE
                or clock.elapsed() > LAST_REQUEST_START.total_seconds()
            ):
                break
            try:
                _keep(unread, read_bulletin(bank, unread.day), clock.now())
            except BulletinError as error:
                failures += 1
                logger.warning(
                    "dollar_rate_not_read day=%s reason=%s", unread.day.isoformat(), error
                )


def _keep(unread: UnreadDay, bulletin: Bulletin | None, read_at: datetime) -> None:
    day = unread.day
    if bulletin is not None:
        DollarRate.objects.update_or_create(
            day=day,
            defaults={
                "buying": bulletin.buying,
                "bulletin": bulletin.number,
                "read_at": read_at,
            },
        )
        return
    # Never over a bulletin that another worker has just read.
    if not DollarRate.objects.filter(day=day, bulletin=None).update(read_at=read_at):
        DollarRate.objects.get_or_create(day=day, defaults={"read_at": read_at})
    if unread.believed_from and read_at >= unread.believed_from:
        logger.warning("dollar_rate_number_passed_over day=%s", day.isoformat())
