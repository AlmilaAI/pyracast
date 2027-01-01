"""The central bank's buying rate of the US dollar, in which support prices are paid, by day."""

import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db import transaction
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
from pyracast.plants.models import PlantRegimeRow
from pyracast.plants.regime import FIXED_PRICE_SCHEMES
from pyracast.update_clock import past_days_rest

logger = logging.getLogger(__name__)
DAY = timedelta(days=1)
# 1 January 2026 had no bulletin, so its rate is the one of the day before.
FIRST_DAY = date(2025, 12, 31)
# Business rule: the law names the rate of the delivery day and is silent on days without a
# bulletin; the last one before them counts. The longest break of 2026 had six days.
CARRIED_AT_MOST = timedelta(days=10)
DOLLAR_RATE_UNREAD = "dollar_rate_unread"
UNREAD_FOR = timedelta(days=1)
_UNREAD: dict[str, str | int] = {"scope": DOLLAR_RATE_UNREAD, "workspace_id": 0}
_DAYS_AT_ONCE = 100
_FAILURES_AT_ONCE = 3
ASKED = Deferrals(timedelta(hours=1))


def rates_between(first: date, last: date) -> dict[date, Decimal]:
    """TL for a US dollar on each day whose rate is known; a day that was not read has none, nor
    have the days after it until the next bulletin."""
    start = first - CARRIED_AT_MOST
    held = dict(DollarRate.objects.filter(day__range=(start, last)).values_list("day", "buying"))
    rates: dict[date, Decimal] = {}
    newest: tuple[date, Decimal] | None = None
    for day in _days(start, last):
        buying = held.get(day)
        if buying is not None:
            newest = day, buying
        elif day not in held:
            newest = None
        if newest and day >= first and day - newest[0] <= CARRIED_AT_MOST:
            rates[day] = newest[1]
    return rates


def _days(first: date, last: date) -> list[date]:
    return [first + back * DAY for back in range((last - first).days + 1)]


def _missing_days(now: datetime) -> list[date]:
    """Only days that are over: until then a missing bulletin may still come."""
    yesterday = now.astimezone(TIMEZONE).date() - DAY
    held = set(DollarRate.objects.values_list("day", flat=True))
    return [day for day in _days(FIRST_DAY, yesterday) if day not in held]


def dispatch_dollar_rates(actor: Actor[[int], None], *, now: datetime) -> int:
    if ASKED.active(now) or past_days_rest(now) or queue_full(actor, logger):
        return 0
    ASKED.defer(0, now)
    # No rate is needed before a plant is paid by a fixed price.
    supported = PlantRegimeRow.objects.filter(scheme__in=FIXED_PRICE_SCHEMES)
    if not _missing_days(now) or not supported.exists():
        return 0
    # Before the sending, as a job that is lost or killed leaves no failure.
    ServiceCursor.objects.get_or_create(**_UNREAD, defaults={"updated_at": now})
    actor.send(0)
    return 1


def deliver_dollar_rates(_: int) -> None:
    clock = Clock(timezone.now())
    failures = 0
    with bank_client() as bank:
        for day in _missing_days(clock.entered)[:_DAYS_AT_ONCE]:
            if (
                failures == _FAILURES_AT_ONCE
                or clock.elapsed() > LAST_REQUEST_START.total_seconds()
            ):
                break
            try:
                _keep(day, read_bulletin(bank, day), clock.now())
            except BulletinError as error:
                failures += 1
                logger.warning("dollar_rate_not_read day=%s reason=%s", day.isoformat(), error)
    if not failures:
        ServiceCursor.objects.filter(**_UNREAD).delete()


def _keep(day: date, bulletin: Bulletin | None, read_at: datetime) -> None:
    before = DollarRate.objects.filter(day__lt=day, buying__isnull=False).order_by("-day").first()
    if bulletin is None:
        # An address that moved answers the same as a holiday does.
        if before is None or day - before.day > CARRIED_AT_MOST:
            raise BulletinError("no_bulletin_for_long")
        DollarRate.objects.get_or_create(day=day, defaults={"read_at": read_at})
        return
    with transaction.atomic():
        DollarRate.objects.get_or_create(
            day=day,
            defaults={
                "buying": bulletin.buying,
                "bulletin": bulletin.number,
                "read_at": read_at,
            },
        )
        if before and before.bulletin and _skips(before.bulletin, bulletin.number):
            # The bank counts its bulletins: one is missing, so these days are asked once more.
            DollarRate.objects.filter(day__gt=before.day, day__lt=day, buying__isnull=True).delete()


def _skips(before: str, after: str) -> bool:
    """Whether the bank issued another bulletin between these two; each year begins with 1."""
    (year, number), (next_year, next_number) = (
        map(int, bulletin.split("/")) for bulletin in (before, after)
    )
    return next_number > (number if year == next_year else 0) + 1
