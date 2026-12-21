import enum
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime

from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, transaction
from django.db.models import Case, F, Q, Value, When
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
    owns,
    release,
    take,
)
from pyracast.background.retry_policy import MAIL
from pyracast.local_time import slot_clock
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
    SendCancelledError,
)
from pyracast.mail.send import send
from pyracast.notifications.cancellation import CANCELLING_REASONS
from pyracast.notifications.eligibility import revision_can_notify
from pyracast.notifications.mail import build_message, build_unavailable_message
from pyracast.notifications.mail_queue import reminders
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.operations import recipient_limit
from pyracast.notifications.outbox import protected_mail_due
from pyracast.notifications.preparation import (
    FROZEN_FIELDS,
    defer_for_morning_forecast,
    discard_freeze,
    freeze_outdated,
    prepare_delivery,
    revalidate_before_transmit,
)
from pyracast.notifications.recipients import (
    Resolved,
    carries_exactly,
    headers,
    narrow_recipients,
    placements,
    recipient_key,
    recipient_keys,
    record_roles,
    resolve,
)
from pyracast.notifications.scheduler import recipient_refusal
from pyracast.notifications.send_window import (
    PREPARATION_GRACE,
    delivery_closed,
    is_late,
    overdue,
)
from pyracast.notifications.transmitting import sender_at_work
from pyracast.regions.models import Region

LEASE_DURATION = ACTORS["send_forecast_reminder"].lease
WAITING = (NotificationDeliveryStatus.PENDING, NotificationDeliveryStatus.RETRY)
CLAIMED_FIELDS = (
    "status",
    "attempts",
    "lease_token",
    "lease_expires_at",
    "transmit_started_at",
    "last_error",
)
logger = logging.getLogger(__name__)


def list_refusal(resolved: Resolved, limit: int) -> str:
    """Why the resolved list is not sent, or `""`; a read of people holding an address that is
    not plain refuses it first."""
    if resolved.members.holds_non_plain:
        return NotificationDeliveryError.INVALID_RECIPIENT
    return recipient_refusal(resolved.addresses, limit)


def _authorize(delivery: NotificationDelivery, limit: int) -> tuple[Resolved | None, str]:
    """What permits the delivery, its addresses narrowed in the database, or the skip reason."""
    schedule = delivery.schedule
    region = schedule.region
    approved_at = region.approved_at
    if (
        approved_at is None
        or delivery.scheduled_for < approved_at
        or not revision_can_notify(region.pk, delivery.region_revision)
    ):
        return None, NotificationDeliveryError.SCHEDULE_OR_AUTHORITY_CHANGED
    if (
        not schedule.enabled
        or slot_clock(delivery.scheduled_for, region.timezone) not in schedule.times
    ):
        return None, NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE
    resolved = resolve(schedule)
    if reason := list_refusal(resolved, limit):
        return None, reason
    addresses = narrow_recipients(delivery, resolved.addresses)
    if region.tenant.is_internal:
        allowed = platform_recipient_keys(recipient_keys(addresses))
        addresses = narrow_recipients(
            delivery, [a for a in addresses if recipient_key(a) in allowed]
        )
        if not addresses:
            return None, NotificationDeliveryError.SCHEDULE_OR_AUTHORITY_CHANGED
    if not addresses:
        return None, NotificationDeliveryError.NO_RECIPIENTS
    return replace(resolved, addresses=addresses), ""


def _recover_interrupted(delivery: NotificationDelivery, now: datetime) -> None:
    if delivery.transmit_started_at is not None:
        delivery.status, delivery.last_error = (
            NotificationDeliveryStatus.UNCERTAIN,
            NotificationDeliveryError.INTERRUPTED_SEND,
        )
    else:
        delivery.status = (
            NotificationDeliveryStatus.RETRY
            if not MAIL.exhausted(delivery.attempts) and not delivery_closed(delivery, now)
            else NotificationDeliveryStatus.FAILED
        )
        delivery.last_error = NotificationDeliveryError.INTERRUPTED_CONNECTION
        delivery.available_at = now
        release(delivery)
    delivery.save()


def locked_deliveries(condition: Q) -> list[NotificationDelivery]:
    return list(
        NotificationDelivery.objects.select_for_update(of=("self",))
        .select_related("schedule__region__tenant")
        .defer("prepared_message")
        .filter(condition)
        .order_by("pk")
    )


def _locked_delivery(delivery_id: int) -> NotificationDelivery | None:
    region_id = (
        NotificationDelivery.objects.filter(pk=delivery_id)
        .values_list("schedule__region_id", flat=True)
        .first()
    )
    if region_id is None:
        return None
    if Region.objects.select_for_update().filter(pk=region_id).first() is None:
        return None
    rows = locked_deliveries(Q(pk=delivery_id))
    return rows[0] if rows else None


def _lock_workspace(delivery_id: int) -> None:
    tenant_id = (
        NotificationDelivery.objects.filter(pk=delivery_id)
        .values_list("schedule__region__tenant_id", flat=True)
        .first()
    )
    if tenant_id is not None:
        Tenant.objects.select_for_update().filter(pk=tenant_id).first()


def _skip(delivery: NotificationDelivery, reason: str) -> bool:
    delivery.status, delivery.last_error = NotificationDeliveryStatus.SKIPPED, reason
    release(delivery)
    delivery.save()
    return False


def _stopped(delivery: NotificationDelivery, now: datetime, reason: str = "") -> bool:
    if expired(delivery, now):
        _recover_interrupted(delivery, now)
        return True
    if not reason and delivery_closed(delivery, now):
        reason = NotificationDeliveryError.DELIVERY_DEADLINE_EXCEEDED
    if not reason:
        return False
    _skip(delivery, reason)
    return True


def _revalidate_message(
    delivery: NotificationDelivery, now: datetime, message: EmailMultiAlternatives
) -> None:
    try:
        rebuilt = revalidate_before_transmit(delivery, now)
        if not rebuilt:
            return
        fresh = build_message(delivery)
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, "notification_revalidation_failed", error, delivery_id=delivery.pk)
        raise
    message.subject = fresh.subject
    message.body = fresh.body
    message.alternatives = list(fresh.alternatives)
    message.attachments = list(fresh.attachments)


def _mark_transmit(
    delivery_id: int, token: uuid.UUID, now: datetime, message: EmailMultiAlternatives
) -> bool:
    clock = Clock(now)
    with transaction.atomic():
        _lock_workspace(delivery_id)
        limit = recipient_limit(lock=True)
        delivery = _locked_delivery(delivery_id)
        if (
            delivery is None
            or not carries(delivery, token, NotificationDeliveryStatus.SENDING)
            or delivery.transmit_started_at is not None
        ):
            return False
        resolved, reason = _authorize(delivery, limit)
        if _stopped(delivery, check_now := clock.now(), reason) or resolved is None:
            return False
        _revalidate_message(delivery, check_now, message)
        addresses = resolved.addresses
        placed = placements(delivery.schedule, resolved.members, addresses)
        message.to, message.cc, message.bcc = sent = headers(addresses, placed)
        if not carries_exactly(message, sent):
            return _skip(delivery, NotificationDeliveryError.INVALID_RECIPIENT)
        if _stopped(delivery, now := clock.now()):
            return False
        delivery.transmit_started_at = now
        delivery.save(update_fields=("transmit_started_at",))
        record_roles(delivery, addresses, placed)
        return True


class Readiness(enum.Enum):
    WAIT = enum.auto()
    READY = enum.auto()
    FAILED = enum.auto()


@dataclass(frozen=True, slots=True)
class ReminderClaim:
    delivery: NotificationDelivery
    token: uuid.UUID
    now: datetime
    addresses: list[str]
    readiness: Readiness


def _readiness(delivery: NotificationDelivery, now: datetime) -> Readiness:
    """A check that fails is no reason to wait: the caller spends the attempt it would save."""
    try:
        with transaction.atomic():
            waiting = defer_for_morning_forecast(delivery, now)
    except Exception as error:
        log_failure(logger, "notification_readiness_check_failed", error, delivery_id=delivery.pk)
        return Readiness.FAILED
    return Readiness.WAIT if waiting else Readiness.READY


def _freeze_unavailable(
    delivery: NotificationDelivery, now: datetime, *, frozen: bool
) -> EmailMultiAlternatives:
    """Freezes the plain notice; a delivery prepared before keeps its day-ahead link and time."""
    if frozen:
        delivery.prepared_at = delivery.prepared_at or delivery.scheduled_for
    else:
        delivery.snapshot_id, delivery.method_issue_id, delivery.prepared_at = None, None, now
    delivery.today_issue_id = None
    delivery.method_issue_version_id = None
    delivery.today_issue_version_id = None
    delivery.today_overlay_revision_ids = None
    delivery.tomorrow_overlay_revision_ids = None
    delivery.today_served_minutes = None
    delivery.tomorrow_served_minutes = None
    delivery.today_update_status = ""
    delivery.tomorrow_update_status = ""
    delivery.forecast_kind = PreparedMessageKind.UNAVAILABLE
    delivery.forecast_complete = None
    message, delivery.prepared_message = build_unavailable_message(delivery)
    delivery.save(update_fields=FROZEN_FIELDS)
    return message


def _prepared_message(
    delivery: NotificationDelivery, now: datetime, readiness: Readiness
) -> EmailMultiAlternatives:
    frozen = delivery.prepared_message is not None
    if readiness is Readiness.FAILED and not frozen:
        return _freeze_unavailable(delivery, now, frozen=False)
    try:
        prepare_delivery(delivery, now)
        return build_message(delivery)
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, "notification_preparation_failed", error, delivery_id=delivery.pk)
        return _freeze_unavailable(delivery, now, frozen=frozen)


def _catch_up(delivery: NotificationDelivery, now: datetime) -> None:
    """On a waiting delivery, known not sent: an overdue one gets its one fixed wait, and an
    outdated freeze is discarded so this attempt composes as of its own moment."""
    changed: tuple[str, ...] = discard_freeze(delivery) if freeze_outdated(delivery, now) else ()
    if overdue(delivery, now) and not is_late(delivery):
        delivery.preparation_deadline = (
            now if delivery.forecast_update_waited_at is not None else now + PREPARATION_GRACE
        )
        changed = (*changed, "preparation_deadline")
    if changed:
        delivery.save(update_fields=changed)


def _claim(delivery_id: int, clock: Clock) -> ReminderClaim | None:
    """Ends with the attempt counted and committed, before anything is composed."""
    with transaction.atomic():
        _lock_workspace(delivery_id)
        limit = recipient_limit(lock=True)
        delivery = _locked_delivery(delivery_id)
        if delivery is None:
            return None
        now = clock.now()
        if delivery.status == NotificationDeliveryStatus.SENDING:
            if expired(delivery, now):
                _recover_interrupted(delivery, now)
            return None
        if delivery.status not in WAITING or delivery.available_at > now:
            return None
        region = delivery.schedule.region
        internal = region.tenant.is_internal
        if internal and (protected_mail_due(now) or reminders(now, internal=False).exists()):
            return None
        resolved, reason = _authorize(delivery, limit)
        if resolved is None:
            _skip(delivery, reason)
            return None
        if delivery_closed(delivery, now):
            _skip(delivery, NotificationDeliveryError.MISSED_SCHEDULE)
            return None
        _catch_up(delivery, now)
        readiness = _readiness(delivery, now)
        if readiness is Readiness.WAIT:
            return None
        token = take(delivery, NotificationDeliveryStatus.SENDING, now, LEASE_DURATION)
        delivery.transmit_started_at, delivery.last_error = None, ""
        delivery.save(update_fields=CLAIMED_FIELDS)
        advance_turn(
            band("mail:reminders", internal),
            workspace_id=region.tenant_id,
            item_id=region.pk,
            is_internal=internal,
            now=now,
        )
        return ReminderClaim(delivery, token, now, resolved.addresses, readiness)


def _prepare(claim: ReminderClaim, clock: Clock) -> EmailMultiAlternatives | None:
    """Composes under the claim's lease and the Region lock that every plant rename takes first,
    so one email names one plant; a failure here is counted when the lease is recovered."""
    with transaction.atomic():
        delivery = _locked_delivery(claim.delivery.pk)
        if delivery is None or not owns(
            delivery, claim.token, NotificationDeliveryStatus.SENDING, (now := clock.now())
        ):
            return None
        delivery.refresh_from_db(fields=("prepared_message",))
        message = _prepared_message(delivery, now, claim.readiness)
    message.bcc = claim.addresses
    return message


def process_notification(delivery_id: int, now: datetime) -> bool:
    clock = Clock(now)
    claim = claim_unless_contended(
        "send_forecast_reminder", delivery_id, lambda: _claim(delivery_id, clock)
    )
    if claim is None:
        return False
    message = _prepare(claim, clock)
    if message is None:
        return False
    delivery, token, now = claim.delivery, claim.token, claim.now
    available_at = now
    error_code: str
    transmitting = False

    def retry_or_fail() -> tuple[NotificationDeliveryStatus, datetime]:
        retry_at = clock.now() + MAIL.delay(
            delivery.attempts, jitter_seconds=provider_retry.draw_jitter_seconds()
        )
        if not MAIL.exhausted(delivery.attempts) and not delivery_closed(delivery, retry_at):
            return NotificationDeliveryStatus.RETRY, retry_at
        return NotificationDeliveryStatus.FAILED, now

    with sender_at_work(delivery_id=delivery_id) as at_work:

        def before_send() -> bool:
            nonlocal transmitting
            with transaction.atomic():
                at_work.take()
                transmitting = _mark_transmit(delivery_id, token, clock.now(), message)
            return transmitting

        try:
            send(message, before_send=before_send)
        except SendCancelledError:
            return False
        except PermanentlyNotSentError as error:
            status, error_code = NotificationDeliveryStatus.FAILED, error.code
        except NotSentError as error:
            (status, available_at), error_code = retry_or_fail(), error.code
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
    cancelled = Q(last_error__in=CANCELLING_REASONS)
    stored_status: Case | NotificationDeliveryStatus = status
    stored_error: Case | str = error_code
    if status in (NotificationDeliveryStatus.RETRY, NotificationDeliveryStatus.FAILED):
        # Decided on the row version this update locks, so a cancellation committed meanwhile wins.
        stored_status = Case(
            When(cancelled, then=Value(NotificationDeliveryStatus.CANCELLED)), default=Value(status)
        )
        stored_error = Case(When(cancelled, then=F("last_error")), default=Value(error_code))
    updated = NotificationDelivery.objects.filter(
        pk=delivery_id,
        lease_token=token,
        status__in=(NotificationDeliveryStatus.SENDING, NotificationDeliveryStatus.UNCERTAIN),
    ).update(
        status=stored_status,
        last_error=stored_error,
        sent_at=timezone.now() if status == NotificationDeliveryStatus.SENT else None,
        available_at=available_at,
        **RELEASED,
    )
    return status == NotificationDeliveryStatus.SENT and bool(updated)


def pending_notification_ids(now: datetime, limit: int = 100) -> list[int]:
    for internal in (False, True):
        if internal and protected_mail_due(now):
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
    deliveries.filter(status__in=(*WAITING, NotificationDeliveryStatus.SENDING)).update(
        status=NotificationDeliveryStatus.SKIPPED,
        last_error=NotificationDeliveryError.RESTORED,
        **RELEASED,
    )
    deliveries.filter(
        status=NotificationDeliveryStatus.UNCERTAIN, lease_token__isnull=False
    ).update(**RELEASED)
