import enum
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from pyracast import provider_retry
from pyracast.accounts.fairness import advance_turn, band, select_fair_ids
from pyracast.accounts.mail_authority import platform_recipient_keys
from pyracast.accounts.models import Tenant
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS
from pyracast.background.failures import log_failure
from pyracast.background.lease import (
    RELEASED,
    carries,
    expired,
    release,
    take,
)
from pyracast.background.retry_policy import FORECAST_MAIL, MAIL
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    SendCancelledError,
)
from pyracast.mail.send import send
from pyracast.notifications.cancellation import CANCELLING_REASONS
from pyracast.notifications.delivery_ends import superseded
from pyracast.notifications.eligibility import revision_can_notify
from pyracast.notifications.mail import build_message, build_unavailable_message
from pyracast.notifications.mail_queue import MailTier, preceding_work_due, reminders
from pyracast.notifications.models import (
    ForecastUpdateMailReason,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
    RecipientRole,
)
from pyracast.notifications.operations import list_refusal, recipient_limit
from pyracast.notifications.preparation import (
    FigureChangedError,
    ProductionDays,
    defer_for_morning_forecast,
    delivery_record,
    discard_freeze,
    freeze_outdated,
    limited_contradictions,
    limited_last_mail,
    precompute_production,
    prepare_delivery,
    revalidate_before_transmit,
)
from pyracast.notifications.recipients import (
    Resolved,
    carries_exactly,
    delivery_roles,
    headers,
    narrow_recipients,
    placements,
    recipient_key,
    recipient_keys,
    record_roles,
    resolve,
)
from pyracast.notifications.reminder_slot import later_mail_by, record_too_short
from pyracast.notifications.report_data import report_plant
from pyracast.notifications.send_window import (
    PREPARATION_GRACE,
    delivery_closed,
    is_late,
    last_start,
    overdue,
)
from pyracast.notifications.stops import one_click_url
from pyracast.notifications.transmitting import sender_at_work
from pyracast.notifications.unread_outages import UnreadOutages
from pyracast.notifications.update_assessment import (
    Assessment,
    current_assessment_key,
    day_deliveries,
)
from pyracast.notifications.update_causes import limited_update_causes
from pyracast.notifications.update_delivery import (
    WAITING,
    assess_delivery,
    close_update,
    defer_before_marker,
    locked_deliveries,
    reconcile_delivery,
    window_for,
)
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError

LEASE_DURATION = ACTORS["send_forecast_reminder"].lease
CLAIMED_FIELDS = (
    "status",
    "attempts",
    "lease_token",
    "lease_expires_at",
    "transmit_started_at",
    "recipient_count",
    "last_error",
)
logger = logging.getLogger(__name__)
_unread_outages = UnreadOutages()


def _authority_refusal(delivery: NotificationDelivery, now: datetime) -> str:
    schedule = delivery.schedule
    region = schedule.region
    approved_at = region.approved_at
    if (
        approved_at is None
        or (delivery.cutoff_at or delivery.scheduled_for) < approved_at
        or not revision_can_notify(region.pk, delivery.region_revision, now)
    ):
        return NotificationDeliveryError.SCHEDULE_OR_AUTHORITY_CHANGED
    if not schedule.enabled:
        return NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE
    return ""


def _authorize(
    delivery: NotificationDelivery,
    limit: int,
    now: datetime,
    *,
    check_authority: bool = True,
    leaving: bool = False,
) -> tuple[Resolved | None, str]:
    """What permits the delivery, its addresses narrowed in the database, or the skip reason."""
    if check_authority and (refusal := _authority_refusal(delivery, now)):
        return None, refusal
    schedule = delivery.schedule
    region = schedule.region
    resolved = resolve(schedule)
    if reason := list_refusal(resolved, limit):
        return None, reason
    permitted, refusal = resolved.addresses, NotificationDeliveryError.NO_RECIPIENTS
    if region.tenant.is_internal:
        allowed = platform_recipient_keys(recipient_keys(permitted))
        permitted = [address for address in permitted if recipient_key(address) in allowed]
        refusal = NotificationDeliveryError.SCHEDULE_OR_AUTHORITY_CHANGED
    addresses = narrow_recipients(delivery, permitted, leaving=leaving)
    if not addresses:
        return None, refusal
    return replace(resolved, addresses=addresses), ""


def _recover_interrupted(delivery: NotificationDelivery, now: datetime) -> None:
    if delivery.transmit_started_at is not None:
        delivery.status, delivery.last_error = (
            NotificationDeliveryStatus.UNCERTAIN,
            NotificationDeliveryError.INTERRUPTED_SEND,
        )
    else:
        # A mail that kills every worker must not go on doing so until the window closes.
        delivery.interrupted_attempts += 1
        delivery.status = (
            NotificationDeliveryStatus.FAILED
            if MAIL.exhausted(delivery.interrupted_attempts) or delivery_closed(delivery, now)
            else NotificationDeliveryStatus.RETRY
        )
        delivery.last_error = NotificationDeliveryError.INTERRUPTED_CONNECTION
        delivery.available_at = now
        release(delivery)
    delivery.save()


def _locked_delivery(
    delivery_id: int, *, peers: list[NotificationDelivery] | None = None
) -> NotificationDelivery | None:
    row = (
        NotificationDelivery.objects.select_related("schedule__region")
        .defer("prepared_message")
        .filter(pk=delivery_id)
        .first()
    )
    if (
        row is None
        or Region.objects.select_for_update().filter(pk=row.schedule.region_id).first() is None
    ):
        return None
    condition = Q(pk=delivery_id)
    if peers is not None and row.target_date is not None:
        condition |= day_deliveries(row.schedule, row.target_date)
    rows = locked_deliveries(condition)
    if peers is not None:
        peers.extend(rows)
    return next((item for item in rows if item.pk == delivery_id), None)


def _lock_workspace(delivery_id: int) -> None:
    tenant_id = (
        NotificationDelivery.objects.filter(pk=delivery_id)
        .values_list("schedule__region__tenant_id", flat=True)
        .first()
    )
    if tenant_id is not None:
        Tenant.objects.select_for_update().filter(pk=tenant_id).first()


def _skip(delivery: NotificationDelivery, reason: str, *, decision: str = "") -> bool:
    delivery.status, delivery.last_error = NotificationDeliveryStatus.SKIPPED, reason
    if delivery.is_update:
        delivery.update_decision_reason = decision
    release(delivery)
    delivery.save()
    return False


def _defer_outlived(delivery: NotificationDelivery, now: datetime) -> None:
    """Its worker lives and only took longer than its lease: no death to count."""
    delivery.last_error = NotificationDeliveryError.INTERRUPTED_CONNECTION
    defer_before_marker(delivery, _retry_at(delivery, now))


def _stopped(delivery: NotificationDelivery, now: datetime, reason: str = "") -> bool:
    if expired(delivery, now):
        _defer_outlived(delivery, now)
        return True
    decision = ""
    if not reason and delivery_closed(delivery, now):
        if delivery.is_update:
            decision = ForecastUpdateMailReason.CUTOFF_PASSED
        reason = NotificationDeliveryError.DELIVERY_DEADLINE_EXCEEDED
    if not reason:
        return False
    _skip(delivery, reason, decision=decision)
    return True


def _revalidate_message(
    delivery: NotificationDelivery,
    now: datetime,
    message: EmailMultiAlternatives,
    production: ProductionDays,
) -> None:
    try:
        rebuilt = revalidate_before_transmit(delivery, now, production)
        if not rebuilt:
            return
        fresh = build_message(delivery)
    except DatabaseError, FigureChangedError:
        raise
    except Exception as error:
        log_failure(logger, "notification_revalidation_failed", error, delivery_id=delivery.pk)
        raise
    message.subject = fresh.subject
    message.body = fresh.body
    message.alternatives = list(fresh.alternatives)
    message.attachments = list(fresh.attachments)


def _verified_update(
    delivery: NotificationDelivery,
    peers: list[NotificationDelivery],
    assessment: Assessment | None,
    now: datetime,
    limit: int,
) -> bool:
    current = current_assessment_key(delivery.schedule, window_for(delivery), now)
    if assessment is None or current is None or current.key != assessment.key:
        raise FigureChangedError
    return reconcile_delivery(delivery, peers, assessment, now, limit)


def _mark_transmit(
    delivery_id: int,
    token: uuid.UUID,
    now: datetime,
    message: EmailMultiAlternatives,
    production: ProductionDays,
    assessment: Assessment | None,
) -> bool:
    clock = Clock(now)
    with transaction.atomic():
        _lock_workspace(delivery_id)
        limit = recipient_limit(lock=True)
        peers: list[NotificationDelivery] = []
        delivery = _locked_delivery(delivery_id, peers=peers)
        if (
            delivery is None
            or not carries(delivery, token, NotificationDeliveryStatus.SENDING)
            or delivery.transmit_started_at is not None
        ):
            return False
        check_now = clock.now()
        if delivery.is_update and _stopped(delivery, check_now):
            return False
        if delivery.is_update and (refusal := _authority_refusal(delivery, check_now)):
            _stopped(delivery, clock.now(), refusal)
            return False
        try:
            if delivery.is_update and not _verified_update(
                delivery, peers, assessment, check_now, limit
            ):
                return False
            resolved, reason = _authorize(
                delivery, limit, check_now, check_authority=not delivery.is_update, leaving=True
            )
            if _stopped(delivery, check_now := clock.now(), reason) or resolved is None:
                return False
            if _only_on_page(delivery, check_now):
                return _skip(delivery, NotificationDeliveryError.PROVISIONAL_FORECAST)
            _revalidate_message(delivery, check_now, message, production)
        except FigureChangedError:
            _defer_changed(delivery, check_now)
            return False
        addresses = resolved.addresses
        placed = placements(delivery.schedule, resolved.members, addresses)
        if delivery.predecessor is not None:
            prior = {recipient_key(a): r for a, r in delivery_roles(delivery.predecessor) or ()}
            placed = [
                role if prior.get(recipient_key(a)) == role else RecipientRole.BCC
                for a, role in zip(addresses, placed, strict=True)
            ]
        message.to, message.cc, message.bcc = sent = headers(addresses, placed)
        if not carries_exactly(message, sent):
            return _skip(delivery, NotificationDeliveryError.INVALID_RECIPIENT)
        if _stopped(delivery, now := clock.now()):
            return False
        if (
            len(addresses) == 1
            and settings.PYRACAST_SMTP_DKIM_LIST_HEADERS
            and settings.PYRACAST_PUBLIC_ORIGIN.startswith("https://")
            and isinstance(delivery.prepared_message, dict)
            and delivery.prepared_message.get("stop_footer") is True
        ):
            message.extra_headers["List-Unsubscribe"] = f"<{one_click_url(delivery)}>"
            message.extra_headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        delivery.transmit_started_at = now
        delivery.recipient_count = len(addresses)
        delivery.save(update_fields=("transmit_started_at", "recipient_count"))
        record_roles(delivery, addresses, placed)
        return True


class Readiness(enum.Enum):
    WAIT = enum.auto()
    PROVISIONAL = enum.auto()
    READY = enum.auto()
    UNREAD = enum.auto()
    FAILED = enum.auto()


@dataclass(frozen=True, slots=True)
class ReminderClaim:
    delivery: NotificationDelivery
    token: uuid.UUID
    now: datetime
    addresses: list[str]
    readiness: Readiness
    outages_read: bool


def _only_on_page(delivery: NotificationDelivery, now: datetime) -> bool:
    """An update is refused by its own assessment, which sees no provisional forecast."""
    if delivery.is_update:
        return False
    plant = report_plant(delivery)
    return plant is not None and record_too_short(delivery, plant.pk, now)


def _readiness(
    delivery: NotificationDelivery,
    now: datetime,
    *,
    outages_read: bool,
    on_unread: Callable[[], None],
) -> Readiness:
    """A check that fails spends the attempt it would save."""
    try:
        with transaction.atomic():
            if defer_for_morning_forecast(
                delivery, now, outages_read=outages_read, on_unread=on_unread
            ):
                return Readiness.WAIT
            provisional = _only_on_page(delivery, now)
    except Exception as error:
        log_failure(logger, "notification_readiness_check_failed", error, delivery_id=delivery.pk)
        return Readiness.UNREAD if isinstance(error, DatabaseError) else Readiness.FAILED
    return Readiness.PROVISIONAL if provisional else Readiness.READY


def _freeze_unavailable(
    delivery: NotificationDelivery, now: datetime, *, frozen: bool
) -> EmailMultiAlternatives:
    """Freezes the plain notice; a delivery prepared before keeps its day-ahead link and time."""
    message, payload = build_unavailable_message(delivery, now)
    kept_issue_id = delivery.method_issue_id if frozen else None
    prepared_at = (delivery.prepared_at or delivery.scheduled_for) if frozen else now
    fields = discard_freeze(delivery)
    delivery.method_issue_id = kept_issue_id
    delivery.prepared_at = prepared_at
    delivery.forecast_kind = PreparedMessageKind.UNAVAILABLE
    delivery.prepared_message = payload
    delivery.save(update_fields=fields)
    return message


def _notice_or_retry(
    delivery: NotificationDelivery, now: datetime, production: ProductionDays, *, frozen: bool
) -> EmailMultiAlternatives | None:
    """The plain notice answers the day only while an update can still bring the figures."""
    if delivery.is_update or not production.outages_read or later_mail_by(delivery, now) is None:
        return None
    return _freeze_unavailable(delivery, now, frozen=frozen)


def _prepared_message(
    delivery: NotificationDelivery,
    now: datetime,
    readiness: Readiness,
    production: ProductionDays,
) -> EmailMultiAlternatives | None:
    frozen = delivery.prepared_message is not None
    if readiness is Readiness.UNREAD and now < delivery.preparation_deadline:
        return None
    if readiness is Readiness.FAILED and not frozen and not delivery.is_update:
        return _notice_or_retry(delivery, now, production, frozen=False)
    try:
        if delivery.is_update and readiness is Readiness.FAILED:
            raise ValueError("Cannot establish forecast readiness.")
        prepare_delivery(delivery, now, production)
        return build_message(delivery)
    except DatabaseError, FigureChangedError:
        raise
    except Exception as error:
        if isinstance(error, DamagedStoredDataError) and error.kind == "incident_revision":
            raise
        log_failure(logger, "notification_preparation_failed", error, delivery_id=delivery.pk)
        return _notice_or_retry(delivery, now, production, frozen=frozen)


def _catch_up(delivery: NotificationDelivery, now: datetime) -> None:
    """On a waiting delivery, known not sent: an overdue one gets its one fixed wait, and an
    outdated freeze is discarded so this attempt composes as of its own moment."""
    changed: tuple[str, ...] = discard_freeze(delivery) if freeze_outdated(delivery, now) else ()
    if not delivery.is_update and overdue(delivery, now) and not is_late(delivery):
        waited = (
            delivery.forecast_update_waited_at is not None
            or delivery.last_error == MailFailure.PREPARATION_FAILED
        )
        delivery.preparation_deadline = now if waited else now + PREPARATION_GRACE
        changed = (*changed, "preparation_deadline")
    if changed:
        delivery.save(update_fields=changed)


def _claim(delivery_id: int, clock: Clock, *, outages_read: bool = True) -> ReminderClaim | None:
    found_unread: list[bool] = []

    def look(delivery: NotificationDelivery) -> None:
        found_unread.append(_unread_outages.found_by(delivery, clock))

    for _ in range(3):
        peek = (
            NotificationDelivery.objects.exclude(gate="")
            .filter(pk=delivery_id, status__in=WAITING)
            .select_related("schedule__region")
            .defer("prepared_message")
            .first()
        )
        if peek and not outages_read:
            _postpone_update(delivery_id, clock)
            return None
        assessment = _assess_update(peek, clock) if peek else None
        try:
            claim = _claim_assessed(
                delivery_id, clock, assessment, outages_read=outages_read, on_unread=look
            )
        except FigureChangedError:
            continue
        return replace(claim, outages_read=False) if claim and any(found_unread) else claim
    return None


def _assess_update(delivery: NotificationDelivery, clock: Clock) -> Assessment | None:
    try:
        return assess_delivery(delivery, clock.now())
    except DatabaseError:
        _unread_outages.found_by(delivery, clock)
        raise


def _postpone_update(delivery_id: int, clock: Clock) -> None:
    with transaction.atomic():
        for delivery in locked_deliveries(Q(pk=delivery_id, status__in=WAITING)):
            next_try = _next_try(delivery, clock.now())
            if delivery_closed(delivery, next_try):
                close_update(delivery, next_try)
            else:
                delivery.last_error = MailFailure.PREPARATION_FAILED
                defer_before_marker(delivery, next_try)


def _claim_assessed(
    delivery_id: int,
    clock: Clock,
    assessment: Assessment | None,
    *,
    outages_read: bool,
    on_unread: Callable[[NotificationDelivery], None],
) -> ReminderClaim | None:
    with transaction.atomic():
        _lock_workspace(delivery_id)
        limit = recipient_limit(lock=True)
        peers: list[NotificationDelivery] = []
        delivery = _locked_delivery(delivery_id, peers=peers)
        if delivery is None:
            return None
        now = clock.now()
        if delivery.status == NotificationDeliveryStatus.SENDING:
            if expired(delivery, now):
                _recover_interrupted(delivery, now)
            return None
        if delivery.is_update and delivery.status in WAITING and delivery_closed(delivery, now):
            close_update(delivery, now)
            return None
        if delivery.status not in WAITING or delivery.available_at > now:
            return None
        region = delivery.schedule.region
        internal = region.tenant.is_internal
        if internal and preceding_work_due(MailTier.INTERNAL_FORECAST, now):
            return None
        if delivery.is_update:
            if refusal := _authority_refusal(delivery, now):
                _skip(delivery, refusal)
                return None
            if not _verified_update(delivery, peers, assessment, now, limit):
                return None
        resolved, reason = _authorize(delivery, limit, now, check_authority=not delivery.is_update)
        if resolved is None:
            _skip(delivery, reason)
            return None
        if delivery_closed(delivery, now):
            _skip(delivery, NotificationDeliveryError.MISSED_SCHEDULE)
            return None
        _catch_up(delivery, now)
        readiness = _readiness(
            delivery,
            now,
            outages_read=outages_read,
            on_unread=lambda: transaction.on_commit(partial(on_unread, delivery), robust=True),
        )
        if readiness is Readiness.WAIT:
            return None
        if readiness is Readiness.PROVISIONAL:
            _skip(delivery, NotificationDeliveryError.PROVISIONAL_FORECAST)
            return None
        token = take(delivery, NotificationDeliveryStatus.SENDING, now, LEASE_DURATION)
        delivery.transmit_started_at, delivery.last_error = None, ""
        delivery.recipient_count = None
        delivery.save(update_fields=CLAIMED_FIELDS)
        advance_turn(
            band("mail:reminders", internal),
            workspace_id=region.tenant_id,
            item_id=region.pk,
            is_internal=internal,
            now=now,
        )
        return ReminderClaim(delivery, token, now, resolved.addresses, readiness, outages_read)


def _read_before_locks(
    delivery: NotificationDelivery, now: datetime, known: ProductionDays
) -> ProductionDays:
    contradictions = (
        limited_contradictions(delivery, now, known.contradictions)
        if known.outages_read
        else known.contradictions
    )
    production = replace(
        precompute_production(delivery, now, replace(known, contradictions=contradictions)),
        last_mail=limited_last_mail(delivery, known.last_mail),
        contradictions=contradictions,
    )
    if not delivery.is_update:
        return production
    return replace(production, update_causes=limited_update_causes(delivery, now))


def _prepare(
    claim: ReminderClaim, clock: Clock, *, outages_read: bool = True
) -> tuple[EmailMultiAlternatives, ProductionDays] | None:
    record = delivery_record(claim.delivery, clock.now())
    production = ProductionDays({}, record, outages_read=outages_read)
    for attempt in range(2):
        production = _read_before_locks(claim.delivery, clock.now(), production)
        with transaction.atomic():
            delivery = _locked_delivery(claim.delivery.pk)
            if delivery is None or not carries(
                delivery, claim.token, NotificationDeliveryStatus.SENDING
            ):
                return None
            if expired(delivery, now := clock.now()):
                _defer_outlived(delivery, now)
                return None
            delivery.refresh_from_db(fields=("prepared_message",))
            try:
                message = _prepared_message(delivery, now, claim.readiness, production)
            except FigureChangedError:
                if attempt:
                    _defer_changed(delivery, now)
                continue
            if message is None:
                _defer_unprepared(delivery, clock.now())
                return None
            message.bcc = claim.addresses
            return message, production
    return None


def _leaves_as_issued(delivery: NotificationDelivery, now: datetime) -> bool:
    """The day's email waits its fixed time for the outages, not longer; one failed read alone
    is tried again."""
    return not delivery.is_update and delivery.attempts > 1 and now >= delivery.preparation_deadline


def _prepare_or_defer(
    claim: ReminderClaim, clock: Clock
) -> tuple[EmailMultiAlternatives, ProductionDays] | None:
    outages_read = claim.outages_read
    if outages_read:
        try:
            return _prepare(claim, clock)
        except Exception as error:
            _log_unprepared(claim, error)
    try:
        if outages_read:
            outages_read = not _unread_outages.found_by(claim.delivery, clock)
        if not outages_read and _leaves_as_issued(claim.delivery, clock.now()):
            return _prepare(claim, clock, outages_read=False)
    except Exception as error:
        _log_unprepared(claim, error)
    with transaction.atomic():
        delivery = _locked_delivery(claim.delivery.pk)
        if delivery is not None and carries(
            delivery, claim.token, NotificationDeliveryStatus.SENDING
        ):
            _defer_unprepared(delivery, clock.now())
    return None


def _log_unprepared(claim: ReminderClaim, error: Exception) -> None:
    log_failure(logger, "notification_preparation_failed", error, delivery_id=claim.delivery.pk)
    close_old_connections()


def _retry_at(delivery: NotificationDelivery, now: datetime) -> datetime:
    """The last retry falls on the last moment a send may start, not past it."""
    retry_at = now + FORECAST_MAIL.delay(
        delivery.attempts, jitter_seconds=provider_retry.draw_jitter_seconds()
    )
    latest = last_start(delivery, now)
    return min(retry_at, latest) if now < latest else retry_at


def _next_try(delivery: NotificationDelivery, now: datetime) -> datetime:
    retry_at, deadline = _retry_at(delivery, now), delivery.preparation_deadline
    return min(retry_at, deadline) if now < deadline else retry_at


def _defer_unprepared(delivery: NotificationDelivery, now: datetime) -> None:
    delivery.last_error = MailFailure.PREPARATION_FAILED
    defer_before_marker(delivery, _next_try(delivery, now))


def _defer_changed(delivery: NotificationDelivery, now: datetime) -> None:
    """Figures that still differ after many attempts are a fault, not news: slow down, tell."""
    if MAIL.exhausted(delivery.attempts):
        _defer_unprepared(delivery, now)
    else:
        defer_before_marker(delivery, now)


def process_notification(delivery_id: int, now: datetime) -> bool:
    clock = Clock(now)
    outages_read = not _unread_outages.met_by(delivery_id, clock)
    claim = claim_unless_contended(
        "send_forecast_reminder",
        delivery_id,
        lambda: _claim(delivery_id, clock, outages_read=outages_read),
    )
    if claim is None:
        return False
    prepared = _prepare_or_defer(claim, clock)
    if prepared is None:
        return False
    message, prepared_production = prepared
    delivery, token, now = claim.delivery, claim.token, claim.now
    available_at = now
    error_code: str
    transmitting = False

    def retry_or_fail() -> tuple[NotificationDeliveryStatus, datetime]:
        retry_at = _retry_at(delivery, clock.now())
        if delivery_closed(delivery, retry_at):
            return NotificationDeliveryStatus.FAILED, now
        return NotificationDeliveryStatus.RETRY, retry_at

    with sender_at_work(delivery_id=delivery_id) as at_work:

        def before_send() -> bool:
            nonlocal transmitting
            frozen = (
                NotificationDelivery.objects.select_related("schedule__region")
                .defer("prepared_message")
                .get(pk=delivery_id)
            )
            assessment = assess_delivery(frozen, clock.now()) if frozen.is_update else None
            production = _read_before_locks(frozen, clock.now(), prepared_production)
            with transaction.atomic():
                at_work.take()
                transmitting = _mark_transmit(
                    delivery_id, token, clock.now(), message, production, assessment
                )
            return transmitting

        try:
            send(message, before_send=before_send)
        except SendCancelledError:
            return False
        except NotSentError as error:
            error_code = error.code
            if error.refuses_message:
                status = NotificationDeliveryStatus.FAILED
            else:
                status, available_at = retry_or_fail()
        except DeliveryUncertainError:
            status, error_code = NotificationDeliveryStatus.UNCERTAIN, MailFailure.OUTCOME_UNCERTAIN
            logger.warning("notification_delivery_uncertain delivery_id=%s", delivery_id)
        except Exception as error:
            log_failure(
                logger,
                "notification_send_failed",
                error,
                delivery_id=delivery_id,
                transmitting=transmitting,
            )
            if transmitting:
                status, error_code = (
                    NotificationDeliveryStatus.UNCERTAIN,
                    MailFailure.OUTCOME_UNCERTAIN,
                )
            else:
                (status, available_at), error_code = retry_or_fail(), MailFailure.NOT_SENT
        else:
            status, error_code = NotificationDeliveryStatus.SENT, ""
        return _record_outcome(delivery_id, token, status, error_code, available_at)


def _record_outcome(
    delivery_id: int,
    token: uuid.UUID,
    status: NotificationDeliveryStatus,
    error_code: str,
    available_at: datetime,
) -> bool:
    rows = NotificationDelivery.objects.filter(
        pk=delivery_id,
        lease_token=token,
        status__in=(NotificationDeliveryStatus.SENDING, NotificationDeliveryStatus.UNCERTAIN),
    )
    with transaction.atomic():
        # Decided on the locked row: a cancellation or an update committed meanwhile wins.
        delivery = rows.select_for_update(no_key=True).defer("prepared_message").first()
        if delivery is None:
            return False
        unsent = status in (NotificationDeliveryStatus.RETRY, NotificationDeliveryStatus.FAILED)
        if unsent and delivery.last_error in CANCELLING_REASONS:
            status, error_code = NotificationDeliveryStatus.CANCELLED, delivery.last_error
        elif status == NotificationDeliveryStatus.RETRY and superseded(delivery):
            status = NotificationDeliveryStatus.FAILED
        delivery.status, delivery.last_error = status, error_code
        delivery.available_at = available_at
        delivery.interrupted_attempts = 0
        delivery.sent_at = timezone.now() if status == NotificationDeliveryStatus.SENT else None
        if delivery.is_update and status == NotificationDeliveryStatus.RETRY:
            delivery.transmit_started_at = None
            delivery.recipient_count = None
        release(delivery)
        delivery.save()
    return status == NotificationDeliveryStatus.SENT


def pending_notification_ids(now: datetime, limit: int = 100) -> list[int]:
    for internal in (False, True):
        if internal and preceding_work_due(MailTier.INTERNAL_FORECAST, now):
            return []
        ids = select_fair_ids(
            band("mail:reminders", internal),
            reminders(now, internal=internal),
            tenant_field="schedule__region__tenant_id",
            plant_field="schedule__region_id",
            limit=limit,
        )
        if ids:
            return ids
    return []


def settle_archive_deliveries() -> None:
    """When a restore holds, before any process starts: every open delivery came with the archive
    and may have gone out after its dump, so none is sent again, and no process owns a lease.
    Past the transmit marker one stays uncertain; recipients and markers stay as they were."""
    deliveries = NotificationDelivery.objects
    deliveries.filter(
        status=NotificationDeliveryStatus.SENDING, transmit_started_at__isnull=False
    ).update(
        status=NotificationDeliveryStatus.UNCERTAIN,
        last_error=NotificationDeliveryError.INTERRUPTED_SEND,
        **RELEASED,
    )
    open_rows = deliveries.filter(status__in=(*WAITING, NotificationDeliveryStatus.SENDING))
    open_rows.exclude(gate="").update(
        status=NotificationDeliveryStatus.SKIPPED,
        last_error="",
        update_decision_reason=ForecastUpdateMailReason.RESTORED,
        **RELEASED,
    )
    open_rows.filter(gate="").update(
        status=NotificationDeliveryStatus.SKIPPED,
        last_error=NotificationDeliveryError.RESTORED,
        **RELEASED,
    )
    deliveries.filter(
        status=NotificationDeliveryStatus.UNCERTAIN, lease_token__isnull=False
    ).update(**RELEASED)
