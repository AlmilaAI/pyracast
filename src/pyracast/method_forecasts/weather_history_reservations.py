from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum, auto
from uuid import UUID

from django.db import transaction

from pyracast.background.lease import owns
from pyracast.hosted_weather.accounting import lock_receipt, reserve_receipt
from pyracast.hosted_weather.capacity import (
    MINUTE_FULL,
    PROCESSING_BUSY,
    Admission,
    admission,
    item_spec,
    lock_service,
)
from pyracast.hosted_weather.coordination import (
    ARMED_CLAIM_TTL,
    arm_attempt,
    expire_weather_claim,
    lock_attempt,
    lock_item,
    lock_items,
    reserve_attempt,
)
from pyracast.hosted_weather.incidents import point_key
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    AttemptPurpose,
    ChargeBucket,
    HostedRunRecheck,
    Usage,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.rechecks import next_history_trial_at
from pyracast.hosted_weather.roads import HISTORY_ENDPOINT, open_road
from pyracast.openmeteo.access import OPEN_FILES, Mode, Road, configured_access
from pyracast.openmeteo.client import RequestNotSentError
from pyracast.openmeteo.series import Point
from pyracast.update_clock import in_update_window

from .retrospective_throttle import live_priority_beside_requests
from .weather_extension_budget import history_remaining_room, ordinary_commitments
from .weather_extension_planning import archive_floors, extension_purchase
from .weather_feed_planning import Work, opportunity, pending_purchase, pending_purchases
from .weather_feeds import active_feeds, point_fields
from .weather_history_attempts import (
    pending_attempt,
    reconcile_pending_feed_attempt,
    weather_attempt_at,
)
from .weather_history_spending import in_month_end_guard, month_start
from .weather_history_state import PENDING_FIELDS

MINIMUM_REQUEST_LEASE = ARMED_CLAIM_TTL


@dataclass(frozen=True)
class ReservedCall:
    version: int
    started_at: datetime
    token: UUID
    debit_month: date
    trial: bool = False
    recheck: bool = False


class ReservationDecision(Enum):
    SKIP = auto()
    PAUSE = auto()
    ENTRY_LIMIT = auto()
    REPAIR_LIMIT = auto()
    LOST = auto()
    # The road has no place at this moment, or none for longer than a turn.
    WAIT = auto()
    CLOSED = auto()
    EXTENSION_MONTH_LIMIT = auto()
    EXTENSION_REPAIR_LIMIT = auto()
    EXTENSION_ENTRY_LIMIT = auto()


@dataclass(frozen=True)
class BusyItem:
    retry_at: datetime


@dataclass(frozen=True, slots=True)
class ArmedCall:
    item: HistoryItem
    token: UUID
    recheck: bool


@dataclass(frozen=True, slots=True)
class ArmedCalls:
    """The first `seen` of the items need no second look; `end` tells why the next got no call."""

    calls: tuple[ArmedCall, ...] = ()
    seen: int = 0
    busy: bool = False
    end: ReservationDecision | None = None


def request_fits_lease(expires: datetime | None, now: datetime) -> bool:
    return expires is not None and expires - now >= MINIMUM_REQUEST_LEASE


def _request_closed(
    feed: WeatherFeed,
    sampled: datetime,
    within_actor_time: Callable[[], bool],
    extension: WeatherPointSpend | None = None,
) -> bool:
    trial = feed.pending_attempt_prev_trial_at if feed.pending_attempt_trial else feed.next_trial_at
    if extension:
        trial = (
            feed.pending_attempt_prev_trial_at
            if feed.pending_attempt_trial
            else extension.extension_next_trial_at
        )
        due_at = weather_attempt_at(extension.extension_next_attempt_at, trial)
    else:
        due_at = weather_attempt_at(feed.next_attempt_at, trial)
    return (
        in_update_window(sampled)
        or in_month_end_guard(sampled)
        or (due_at is not None and due_at > sampled)
        or not within_actor_time()
        or not request_fits_lease(feed.lease_expires_at, sampled)
    )


def _lock_counters(
    feed: WeatherFeed, month: date, previous: WeatherPurchaseAttempt | None = None
) -> tuple[WeatherPointSpend, WeatherPointRepairAllowance]:
    key = point_fields(feed)
    spend = WeatherPointSpend.objects.select_for_update().get(**key)
    WeatherPointRepairAllowance.objects.bulk_create(
        [WeatherPointRepairAllowance(**key, month=month)], ignore_conflicts=True
    )
    repair = WeatherPointRepairAllowance.objects.select_for_update().get(**key, month=month)
    if previous:
        reconcile_pending_feed_attempt(feed, previous, spend=spend)
    return spend, repair


def reserve_weather_call(
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    *,
    now: Callable[[], datetime],
    road: Road = Road.PAID,
    extension: bool = False,
    within_actor_time: Callable[[], bool] = lambda: True,
) -> ReservedCall | BusyItem | ReservationDecision:
    # Asked before the weather account is locked: every other request waits for that row.
    if live_priority_beside_requests(now()):
        return ReservationDecision.PAUSE
    for _ in range(3):
        try:
            with transaction.atomic(durable=True):
                result = _reserve(feed_id, token, item, now, within_actor_time, extension, road)
        except MonthChangedError:
            continue
        if not isinstance(result, WeatherPurchaseAttempt):
            return result
        expire_weather_claim(result.pk, clock=now)
    return ReservationDecision.PAUSE


def _extension_limit(
    feed: WeatherFeed,
    spend: WeatherPointSpend,
    repair: WeatherPointRepairAllowance,
    settings: WeatherHistorySettings,
    now: datetime,
    bucket: ChargeBucket,
    *,
    reserved: bool = False,
) -> ReservationDecision | None:
    ordinary = ordinary_commitments(feed, now, settings)
    if ordinary.ready:
        return ReservationDecision.PAUSE
    extra = 0 if reserved else 1
    service = WeatherService.objects.select_related("active_terms").get(
        mode=open_road(Mode(feed.mode), HISTORY_ENDPOINT, now)
    )
    if history_remaining_room(service, now) < ordinary.total + extra:
        return ReservationDecision.EXTENSION_MONTH_LIMIT
    if (
        bucket == ChargeBucket.ENTRY
        and spend.entry_calls + ordinary.local_entry + extra > settings.calls_per_point_entry
    ):
        return ReservationDecision.EXTENSION_ENTRY_LIMIT
    if (
        bucket == ChargeBucket.REPAIR
        and repair.calls + ordinary.local_repairs + extra > settings.calls_per_point_repair_month
    ):
        return ReservationDecision.EXTENSION_REPAIR_LIMIT
    return None


def _charge(
    spend: WeatherPointSpend,
    repair: WeatherPointRepairAllowance,
    settings: WeatherHistorySettings,
    bucket: ChargeBucket,
) -> ReservationDecision | None:
    """Counts one call against the limits of its point."""
    if bucket == ChargeBucket.ENTRY:
        if spend.entry_calls >= settings.calls_per_point_entry:
            return ReservationDecision.ENTRY_LIMIT
        spend.entry_calls += 1
        spend.save(update_fields=("entry_calls",))
    if bucket == ChargeBucket.REPAIR:
        if repair.calls >= settings.calls_per_point_repair_month:
            return ReservationDecision.REPAIR_LIMIT
        repair.calls += 1
        repair.save(update_fields=("calls",))
    return None


def _purpose(purchase: Work) -> AttemptPurpose:
    if purchase.bucket == ChargeBucket.REPAIR:
        return AttemptPurpose.RECHECK
    return AttemptPurpose.REPAIR if purchase.version > 1 else AttemptPurpose.INITIAL


def _reserve(  # noqa: C901
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
    extension: bool,
    road: Road,
) -> ReservedCall | BusyItem | ReservationDecision | WeatherPurchaseAttempt:
    feed = active_feeds().select_for_update().filter(pk=feed_id).first()
    if feed is None:
        return ReservationDecision.LOST
    sampled = now()
    if not owns(feed, token, WeatherFeedStatus.COLLECTING, sampled):
        return ReservationDecision.LOST
    previous = pending_attempt(feed)
    if previous and previous.status in ACTIVE_CLAIMS:
        return previous if previous.claim_expires_at <= sampled else ReservationDecision.PAUSE
    month = month_start(sampled)
    spend, repair = _lock_counters(feed, month, previous)
    if feed.status != WeatherFeedStatus.COLLECTING:
        return ReservationDecision.LOST
    if not request_fits_lease(feed.lease_expires_at, sampled) or not within_actor_time():
        return ReservationDecision.PAUSE
    access = configured_access().by(road)
    service = lock_service(road, access)
    settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
    sampled = now()
    state = spend if extension else None
    if _request_closed(feed, sampled, within_actor_time, state):
        return ReservationDecision.PAUSE
    floors = archive_floors(feed.mode, lock=True) if extension else {}
    receipt = lock_item(Point(float(feed.latitude), float(feed.longitude)), feed.mode, item)
    purchase = (
        extension_purchase(feed, spend, item, now(), floors, own=receipt.active_claim_token)
        if extension
        else pending_purchase(feed, item, now(), own=receipt.active_claim_token)
    )
    if purchase is None:
        transaction.set_rollback(True)
        return ReservationDecision.SKIP
    if receipt.active_claim_token:
        active = WeatherPurchaseAttempt.objects.get(token=receipt.active_claim_token)
        return active if active.claim_expires_at <= now() else BusyItem(active.claim_expires_at)
    if extension and (
        limit := _extension_limit(feed, spend, repair, settings, now(), purchase.bucket)
    ):
        return limit
    sampled = now()
    if _request_closed(feed, sampled, within_actor_time, state):
        return ReservationDecision.PAUSE
    if month != month_start(sampled):
        raise MonthChangedError
    usage = Usage("history_" + purchase.bucket)
    spec = item_spec(item.kind)
    decision = admission(service, access, spec, usage, sampled, item_key=point_key(receipt))
    if isinstance(decision, str):
        return ReservationDecision.PAUSE
    if road not in OPEN_FILES and (over := _charge(spend, repair, settings, purchase.bucket)):
        return over
    recheck = purchase.bucket == ChargeBucket.REPAIR
    previous_trial = spend.extension_next_trial_at if extension else feed.next_trial_at
    trial = previous_trial is not None
    attempt = reserve_attempt(
        receipt,
        purchase.version,
        sampled,
        purpose=_purpose(purchase),
        opportunity=opportunity(feed, sampled),
        month=month,
    )
    reserve_receipt(
        service,
        decision,
        spec,
        usage,
        sampled,
        attempt=attempt,
        bucket="" if road in OPEN_FILES else purchase.bucket,
    )
    feed.pending_attempt_token = attempt.token
    feed.pending_attempt_trial = trial
    feed.pending_attempt_recheck = recheck
    feed.pending_attempt_is_extension = extension
    feed.pending_attempt_prev_trial_at = previous_trial
    feed.pending_attempt_bucket = purchase.bucket
    if trial and extension:
        spend.extension_next_trial_at = next_history_trial_at(now())
        spend.save(update_fields=("extension_next_trial_at",))
    elif trial:
        feed.next_trial_at = next_history_trial_at(now())
    feed.save(update_fields=("next_trial_at", *PENDING_FIELDS))
    final = now()
    if _request_closed(feed, final, within_actor_time, state):
        transaction.set_rollback(True)
        return ReservationDecision.PAUSE
    if final.date() != sampled.date() or (decision.period and final >= decision.period.ends_at):
        raise MonthChangedError
    return ReservedCall(purchase.version, sampled, attempt.token, month, trial, recheck)


class MonthChangedError(Exception):
    pass


def arm_history(
    feed_id: int,
    token: UUID,
    item: HistoryItem,
    reservation: ReservedCall,
    now: Callable[[], datetime],
    within_actor_time: Callable[[], bool],
) -> None:
    live = live_priority_beside_requests(now())
    with transaction.atomic(durable=True):
        feed = active_feeds().select_for_update().filter(pk=feed_id).first()
        if feed is not None:
            spend, repair = _lock_counters(feed, reservation.debit_month)
        charge = lock_receipt(reservation.token, refund=feed is None)
        settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
        floors = (
            archive_floors(feed.mode, lock=True)
            if feed and feed.pending_attempt_is_extension
            else {}
        )
        attempt = lock_attempt(reservation.token)
        allowed = False
        if not live and feed and feed.pending_attempt_token == attempt.token:
            extension = feed.pending_attempt_is_extension
            purchase = (
                extension_purchase(feed, spend, item, now(), floors, own=attempt.token)
                if extension
                else pending_purchase(feed, item, now(), own=attempt.token)
            )
            allowed = bool(
                purchase
                and purchase.bucket == feed.pending_attempt_bucket
                and purchase.version == attempt.target_version
                and (
                    purchase.bucket != ChargeBucket.ENTRY
                    or spend.entry_calls <= settings.calls_per_point_entry
                )
                and (
                    purchase.bucket != ChargeBucket.REPAIR
                    or repair.calls <= settings.calls_per_point_repair_month
                )
                and (
                    not extension
                    or (
                        _extension_limit(
                            feed,
                            spend,
                            repair,
                            settings,
                            now(),
                            purchase.bucket,
                            reserved=True,
                        )
                        is None
                        and not _request_closed(feed, now(), within_actor_time, spend)
                    )
                )
            )
        sampled = now()
        allowed = bool(
            allowed
            and feed
            and owns(feed, token, WeatherFeedStatus.COLLECTING, sampled)
            and request_fits_lease(feed.lease_expires_at, sampled)
            and within_actor_time()
            and not in_update_window(sampled)
            and not in_month_end_guard(sampled)
            and month_start(sampled) == reservation.debit_month
            and isinstance(
                admission(
                    charge.service,
                    configured_access().by(Road(charge.service.mode)),
                    item_spec(item.kind),
                    charge.usage_class,
                    sampled,
                    own=charge,
                    item_key=point_key(attempt.item),
                ),
                Admission,
            )
        )
        final = now()
        if arm_attempt(
            attempt,
            final,
            receipt=charge,
            allowed=bool(
                allowed
                and feed
                and request_fits_lease(feed.lease_expires_at, final)
                and within_actor_time()
                and not in_update_window(final)
            ),
        ):
            return
        if feed and feed.pending_attempt_token == attempt.token:
            reconcile_pending_feed_attempt(feed, attempt, spend=spend)
    raise RequestNotSentError


class ExpiredClaimError(Exception):
    def __init__(self, attempt_id: int) -> None:
        super().__init__(attempt_id)
        self.attempt_id = attempt_id


def arm_weather_calls(
    feed_id: int,
    token: UUID,
    items: Sequence[HistoryItem],
    *,
    now: Callable[[], datetime],
    road: Road,
    within_actor_time: Callable[[], bool],
) -> ArmedCalls:
    """Calls by a road without an account that stand ready to leave: one transaction takes their
    place, their share of the road and their time, and they leave as soon as this returns. The feed
    records none as its pending attempt: a call whose worker dies ends with its own claim."""
    if live_priority_beside_requests(now()):
        return ArmedCalls(end=ReservationDecision.PAUSE)
    for _ in range(3):
        try:
            with transaction.atomic(durable=True):
                return _arm_calls(feed_id, token, tuple(items), now, road, within_actor_time)
        except MonthChangedError:
            continue
        except ExpiredClaimError as error:
            expire_weather_claim(error.attempt_id, clock=now)
    return ArmedCalls(end=ReservationDecision.PAUSE)


def _arm_calls(
    feed_id: int,
    token: UUID,
    items: tuple[HistoryItem, ...],
    now: Callable[[], datetime],
    road: Road,
    within_actor_time: Callable[[], bool],
) -> ArmedCalls:
    feed = active_feeds().select_for_update().filter(pk=feed_id).first()
    sampled = now()
    if feed is None or not owns(feed, token, WeatherFeedStatus.COLLECTING, sampled):
        return ArmedCalls(end=ReservationDecision.LOST)
    # Asked before the service is locked, for which others wait; only these items get a row.
    wanted = pending_purchases(feed, items, sampled, own={})
    month = month_start(sampled)
    spend, repair = _lock_counters(feed, month)
    service = lock_service(road)
    settings = WeatherHistorySettings.objects.select_for_update().get(pk=1)
    rows = lock_items(Point(float(feed.latitude), float(feed.longitude)), feed.mode, wanted)
    own = {item: row.active_claim_token for item, row in rows.items()}
    works = pending_purchases(feed, tuple(rows), now(), own=own)
    sampled = now()
    if _request_closed(feed, sampled, within_actor_time):
        return ArmedCalls(end=ReservationDecision.PAUSE)
    if month != month_start(sampled):
        raise MonthChangedError
    booked: list[tuple[WeatherPurchaseAttempt, WeatherReceipt, ArmedCall]] = []
    seen, busy, end = 0, False, None
    for item in items:
        if work := works.get(item):
            if _claimed_elsewhere(rows[item], sampled):
                busy = True
            else:
                booking = _book(feed, service, spend, repair, settings, rows[item], work, sampled)
                if isinstance(booking, ReservationDecision):
                    end = booking
                    break
                booked.append(booking)
        seen += 1
    final = now()
    if _request_closed(feed, final, within_actor_time):
        transaction.set_rollback(True)
        return ArmedCalls(end=ReservationDecision.PAUSE)
    if final.date() != sampled.date():
        raise MonthChangedError
    for attempt, receipt, _ in booked:
        if not arm_attempt(attempt, final, receipt=receipt, allowed=True):
            transaction.set_rollback(True)
            return ArmedCalls(end=ReservationDecision.PAUSE)
    return ArmedCalls(tuple(call for _, _, call in booked), seen, busy, end)


def _claimed_elsewhere(row: HostedRunRecheck, now: datetime) -> bool:
    if row.active_claim_token is None:
        return False
    claim = WeatherPurchaseAttempt.objects.get(token=row.active_claim_token)
    if claim.claim_expires_at <= now:
        raise ExpiredClaimError(claim.pk)
    return True


def _book(
    feed: WeatherFeed,
    service: WeatherService,
    spend: WeatherPointSpend,
    repair: WeatherPointRepairAllowance,
    settings: WeatherHistorySettings,
    row: HostedRunRecheck,
    work: Work,
    now: datetime,
) -> tuple[WeatherPurchaseAttempt, WeatherReceipt, ArmedCall] | ReservationDecision:
    road = Road(service.mode)
    usage, spec = Usage("history_" + work.bucket), item_spec(work.item.kind)
    decision = admission(
        service, configured_access().by(road), spec, usage, now, item_key=point_key(row)
    )
    if isinstance(decision, str):
        waits = decision in (MINUTE_FULL, PROCESSING_BUSY)
        return ReservationDecision.WAIT if waits else ReservationDecision.CLOSED
    if road not in OPEN_FILES and (over := _charge(spend, repair, settings, work.bucket)):
        return over
    attempt = reserve_attempt(
        row,
        work.version,
        now,
        purpose=_purpose(work),
        opportunity=opportunity(feed, now),
        month=month_start(now),
    )
    receipt = reserve_receipt(
        service,
        decision,
        spec,
        usage,
        now,
        attempt=attempt,
        bucket="" if road in OPEN_FILES else work.bucket,
    )
    recheck = work.bucket == ChargeBucket.REPAIR
    return attempt, receipt, ArmedCall(work.item, attempt.token, recheck)
