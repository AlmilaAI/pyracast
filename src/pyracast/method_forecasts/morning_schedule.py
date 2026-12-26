import logging
from datetime import datetime, timedelta
from itertools import batched

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError, isolate
from pyracast.background.lease import claimable
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import MorningOpportunity, WeatherFeed
from pyracast.hosted_weather.models import (
    MorningOpportunityStatus as Status,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.public_store.child import MAX_BATCH_POINTS
from pyracast.openmeteo.series import Point
from pyracast.update_clock import QUALIFIED_ZONES, catch_up_checks, morning_of, window_checks

from .assemble import morning_day_over
from .checking import due_check, next_check
from .feed_ranks import point_rank
from .models import SlotPhase
from .weather_feeds import current_point_feeds, point_fields

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
OPPORTUNITY_RETENTION = timedelta(days=7)


def following(row: MorningOpportunity) -> datetime | None:
    reference = row.reference_at
    return next_check((*window_checks(reference), *catch_up_checks(reference)), row.check_at)


def missed(row: MorningOpportunity, now: datetime) -> bool:
    after = following(row)
    return (after is not None and now >= after) or morning_day_over(
        row.reference_at, row.timezone, now
    )


def _profiles(reference: datetime, check: datetime) -> QuerySet[WeatherFeed]:
    opened = WeatherFeed.objects.filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=Mode.PAID,
        opened_at__lte=reference,
    )
    return (
        current_point_feeds()
        .filter(Exists(opened), timezone__in=QUALIFIED_ZONES)
        .exclude(contract_sha256=feed_contract_sha256(Mode.PAID), opened_at__gt=check)
    )


def admitted(row: MorningOpportunity) -> bool:
    mode = Mode(row.mode)
    if row.feed_contract_sha256 != feed_contract_sha256(mode):
        return False
    return (
        mode == Mode.FREE
        or _profiles(row.reference_at, row.check_at)
        .filter(**point_fields(row), timezone=row.timezone)
        .exists()
    )


def opportunity(
    point: Point, mode: Mode, zone: str, reference: datetime, check: datetime
) -> MorningOpportunity:
    return MorningOpportunity(
        latitude=coordinate_decimal(point.latitude),
        longitude=coordinate_decimal(point.longitude),
        mode=mode,
        timezone=zone,
        feed_contract_sha256=feed_contract_sha256(mode),
        reference_at=reference,
        check_at=check,
        available_at=check,
    )


def same_morning(row: MorningOpportunity) -> QuerySet[MorningOpportunity]:
    return MorningOpportunity.objects.filter(
        **point_fields(row),
        feed_contract_sha256=row.feed_contract_sha256,
        reference_at=row.reference_at,
    )


def settled(row: MorningOpportunity) -> bool:
    return same_morning(row).filter(check_at__lt=row.check_at, all_gates_settled=True).exists()


def open_check(row: MorningOpportunity, at: datetime) -> None:
    MorningOpportunity.objects.bulk_create(
        [
            MorningOpportunity(
                **point_fields(row),
                timezone=row.timezone,
                feed_contract_sha256=row.feed_contract_sha256,
                reference_at=row.reference_at,
                check_at=at,
                available_at=at,
            )
        ],
        ignore_conflicts=True,
    )


def _open_batch(
    feeds: tuple[WeatherFeed, ...], now: datetime, reference: datetime, check: datetime
) -> None:
    rows = {
        feed.pk: opportunity(
            Point(float(feed.latitude), float(feed.longitude)),
            Mode.PAID,
            feed.timezone,
            reference,
            check,
        )
        for feed in feeds
        if not morning_day_over(reference, feed.timezone, now)
    }
    try:
        MorningOpportunity.objects.bulk_create(list(rows.values()), ignore_conflicts=True)
    except Exception:
        # Keep publishing the other locations if one insert is refused.
        isolate(
            rows,
            lambda pk: open_check(rows[pk], check),
            logger=logger,
            event="morning_point_failed",
            name=str,
            back_off=lambda pk: DEFERRED.defer(pk, now),
        )


def schedule_morning_opportunities(now: datetime) -> None:
    reference = morning_of(now)
    profile = feed_contract_sha256(Mode.PAID)
    pending = MorningOpportunity.objects.filter(status=Status.PENDING)
    stale = [
        row.pk
        for row in pending.order_by("pk")
        if missed(row, now) or (row.mode == Mode.PAID and row.feed_contract_sha256 != profile)
    ]
    for batch in batched(stale, PUBLISH_BATCH, strict=False):
        with transaction.atomic():
            ids = list(
                pending.filter(pk__in=batch)
                .order_by("pk")
                .select_for_update(skip_locked=True)
                .values_list("pk", flat=True)
            )
            pending.filter(pk__in=ids).update(status=Status.SUPERSEDED)
    check = due_check(reference, SlotPhase.WINDOW, now)
    if check is None:
        return
    covered = MorningOpportunity.objects.filter(
        Q(all_gates_settled=True) | Q(check_at=check),
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        mode=Mode.PAID,
        reference_at=reference,
        feed_contract_sha256=profile,
    )
    feeds = (
        _profiles(reference, check)
        .exclude(Exists(covered))
        .exclude(pk__in=DEFERRED.active(now))
        .order_by("pk")
    )
    failures = 0
    for group in batched(feeds, PUBLISH_BATCH, strict=False):
        try:
            _open_batch(group, now, reference, check)
        except ItemsFailedError as error:
            failures += error.count
    if failures:
        raise ItemsFailedError(failures)


def pending_morning_opportunity_ids(now: datetime) -> list[int]:
    return list(
        MorningOpportunity.objects.filter(
            Q(status=Status.PENDING) | claimable(Status.RUNNING, now),
            available_at__lte=now,
        )
        .order_by(point_rank(MorningOpportunity.objects.all()), "available_at", "pk")
        .values_list("pk", flat=True)[:PUBLISH_BATCH]
    )


def waiting_store_points(
    reference: datetime, check: datetime, now: datetime, point: Point
) -> tuple[Point, ...]:
    profiles = _profiles(reference, check).filter(
        latitude=OuterRef("latitude"),
        longitude=OuterRef("longitude"),
        timezone=OuterRef("timezone"),
    )
    rows = (
        MorningOpportunity.objects.filter(
            Exists(profiles),
            mode=Mode.PAID,
            feed_contract_sha256=feed_contract_sha256(Mode.PAID),
            reference_at=reference,
            check_at=check,
            available_at__lte=now,
            status=Status.PENDING,
        )
        .exclude(
            latitude=coordinate_decimal(point.latitude),
            longitude=coordinate_decimal(point.longitude),
        )
        .order_by("pk")
        .values_list("latitude", "longitude")[: MAX_BATCH_POINTS - 1]
    )
    return tuple(Point(float(latitude), float(longitude)) for latitude, longitude in rows)


def open_morning_opportunities(now: datetime, lookahead: datetime) -> QuerySet[MorningOpportunity]:
    return MorningOpportunity.objects.filter(
        Q(status=Status.RUNNING) | Q(status=Status.PENDING, available_at__lte=lookahead)
    )


def morning_opportunity_open(now: datetime, lookahead: datetime) -> bool:
    return open_morning_opportunities(now, lookahead).exists()


def prune_old_morning_opportunities(now: datetime, *, limit: int = 500) -> int:
    expired = MorningOpportunity.objects.filter(
        status__in=(Status.SEALED, Status.SUPERSEDED), available_at__lte=now - OPPORTUNITY_RETENTION
    )
    ids = list(expired.order_by("available_at", "pk").values_list("pk", flat=True)[:limit])
    return expired.filter(pk__in=ids).delete()[0]
