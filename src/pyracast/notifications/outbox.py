import logging
import uuid
from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from typing import cast

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    Expression,
    F,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.views.decorators.debug import sensitive_variables

from pyracast import provider_retry
from pyracast.accounts.account_mail import compose_account_mail
from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.event_mail import role_change_to_tell
from pyracast.accounts.fairness import advance_turn, band, select_fair_ids
from pyracast.accounts.invitations import compose_invitation
from pyracast.accounts.mail_intents import CODE_CONTEXT
from pyracast.accounts.models import (
    ANONYMOUS_MAIL,
    EVENT_MAIL,
    OPEN_MAIL,
    PLANT_NOTICE_MAIL,
    REQUESTED_MAIL,
    ROLE_MAIL,
    WAITING_ACCOUNT_MAIL,
    InvitationDeliveryStatus,
    OutboundMail,
    OutboundMailError,
    OutboundMailKind,
    OutboundMailStatus,
    Tenant,
    WorkspaceInvitation,
)
from pyracast.accounts.processes import lock_account
from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, PUBLISH_BATCH
from pyracast.background.lease import carries, expired, release, take
from pyracast.background.retry_policy import MAIL
from pyracast.encryption import secret_cipher
from pyracast.links.installers import compose_installer_mail
from pyracast.links.models import SourceAccount
from pyracast.links.notices import compose_notice, next_window
from pyracast.mail.errors import (
    DeliveryUncertainError,
    MailFailure,
    NotSentError,
    PermanentlyNotSentError,
    SendCancelledError,
)
from pyracast.mail.send import send
from pyracast.notifications.event_messages import compose_approvals_mail, compose_event_mail
from pyracast.notifications.first_email import record_step_mail
from pyracast.notifications.mail_queue import (
    LINK_KINDS,
    WAITING_OUTBOUND,
    WORKSPACE_KINDS,
    WORKSPACE_MAIL,
    MailTier,
    ScopedMail,
    due_outbound,
    mail_tier,
    preceding_work_due,
    protected_mail_due,
    scoped_mail,
)
from pyracast.notifications.transmitting import sender_at_work
from pyracast.notifications.unreachable import GONE, open_entries, record_told
from pyracast.outreach.waiting_mail import compose_waiting_tasks, last_told
from pyracast.plants.approval import locked_plant_id
from pyracast.regions.models import Region

logger = logging.getLogger(__name__)

LEASE_DURATION = ACTORS["send_outbound_mail"].lease
REPUBLISH_AFTER = timedelta(minutes=1)
FINISHED_MAIL_KEPT = timedelta(days=7)
ANONYMOUS_MAIL_PER_HOUR = 20
SIGNUP_CODE_PER_HOUR = 60
SIGNUP_CODE_PER_DAY = 300
# Two-key advisory locks ("PYOB", key) that serialize shared outbox budgets across workers.
ANONYMOUS_BUDGET_LOCK = (0x50594F42, 1)
SIGNUP_CODE_BUDGET_LOCK = (0x50594F42, 2)
WAITING = WAITING_OUTBOUND
UNDELIVERED = (OutboundMailStatus.FAILED, OutboundMailStatus.UNCERTAIN)
_due = due_outbound


@sensitive_variables()
def unseal_code(sealed: str) -> str:
    return secret_cipher(CODE_CONTEXT).decrypt(sealed.encode("ascii")).decode()


def requested_mail(after: int) -> Q:
    """Mail a person asked for after a restore: written after the archive's last mail."""
    return Q(pk__gt=after, kind__in=REQUESTED_MAIL)


def _prioritized(
    rows: QuerySet[ScopedMail],
    limit: int,
    now: datetime,
    *,
    urgent_only: bool = False,
    respect_forecasts: bool = True,
) -> list[int]:
    waiting = rows.filter(kind__in=WAITING_ACCOUNT_MAIL)
    ids = list(waiting.order_by("available_at", "pk").values_list("pk", flat=True)[:limit])
    if len(ids) >= limit or urgent_only:
        return ids
    if respect_forecasts and preceding_work_due(MailTier.PERSONAL_MAIL, now):
        return ids
    other_personal = rows.exclude(kind__in=WAITING_ACCOUNT_MAIL).exclude(WORKSPACE_MAIL)
    ids.extend(
        other_personal.order_by("available_at", "pk").values_list("pk", flat=True)[
            : limit - len(ids)
        ]
    )
    if len(ids) < limit:
        notices = rows.filter(WORKSPACE_MAIL)
        internal = not notices.filter(internal_mail=False).exists()
        if internal and (
            ids
            or (respect_forecasts and preceding_work_due(MailTier.INTERNAL_NOTICE, now))
            or protected_mail_due(now)
        ):
            return ids
        ids.extend(
            select_fair_ids(
                band("mail:notices", internal),
                notices.filter(internal_mail=internal),
                tenant_field="workspace_key",
                plant_field="region_key",
                limit=limit - len(ids),
            )
        )
    return ids


def claim_and_send_one_urgent_mail(now: datetime, eligible: Q | None = None) -> bool | None:
    """None if none was claimed, otherwise whether it left."""
    rows = scoped_mail().filter(_due(now), eligible or Q(kind__in=WAITING_ACCOUNT_MAIL))
    ids = _prioritized(
        rows,
        1,
        now,
        urgent_only=eligible is None,
        respect_forecasts=eligible is None,
    )
    return _attempt_send(ids[0], now, respect_forecasts=eligible is None) if ids else None


def _lock_workspace(mail_id: int) -> Tenant | None:
    scope = (
        scoped_mail()
        .filter(WORKSPACE_MAIL, pk=mail_id)
        .values_list("workspace_key", "kind", "context__subject_id")
        .first()
    )
    if not scope:
        return None
    workspace_id, kind, subject = scope
    if workspace_id is None:
        return None
    if settings.PYRACAST_PLANT_LINKS and kind == OutboundMailKind.ACCOUNT_DISCONNECTED:
        SourceAccount.objects.select_for_update().filter(pk=subject).exists()
    return Tenant.objects.select_for_update(no_key=True).filter(pk=workspace_id).first()


def publish_due_mail(
    publish: Callable[[int], object],
    now: datetime,
    limit: int = PUBLISH_BATCH,
    *,
    eligible: Q | None = None,
) -> int:
    """Hand each due intent to the mailer at most once a minute; a lost message is published
    again by a later call. `eligible`, when given, narrows the mail that may go out."""
    with transaction.atomic():
        rows = (
            scoped_mail()
            .filter(_due(now), eligible or Q())
            .filter(Q(published_at__isnull=True) | Q(published_at__lte=now - REPUBLISH_AFTER))
        )
        ids = _prioritized(rows, limit, now, respect_forecasts=eligible is None)
        available = set(
            OutboundMail.objects.select_for_update(skip_locked=True)
            .filter(pk__in=ids)
            .values_list("pk", flat=True)
        )
        ids = [pk for pk in ids if pk in available]
        OutboundMail.objects.filter(pk__in=ids).update(published_at=now)
    for mail_id in ids:
        publish(mail_id)
    return len(ids)


def _report(mail: OutboundMail) -> None:
    if mail.status in UNDELIVERED:
        logger.error(
            "outbound_mail_failed mail_id=%s kind=%s status=%s error_code=%s",
            mail.pk,
            mail.kind,
            mail.status,
            mail.last_error,
        )
    elif mail.status == OutboundMailStatus.SKIPPED:
        reason = "budget" if mail.last_error == OutboundMailError.BUDGET_EXHAUSTED else ""
        logger.info(
            "outbound_mail_skipped mail_id=%s kind=%s reason=%s",
            mail.pk,
            mail.kind,
            reason or mail.last_error,
        )


def invitation_delivery(status: str, error: str) -> InvitationDeliveryStatus | None:
    """What an invitation shows of its mail's final status and error; None leaves it as it is."""
    if status in (OutboundMailStatus.SENT, *UNDELIVERED):
        return InvitationDeliveryStatus(status)
    if status == OutboundMailStatus.SKIPPED and error == OutboundMailError.RECIPIENT_UNAVAILABLE:
        return InvitationDeliveryStatus.FAILED
    if error == OutboundMailError.RESTORED:
        return InvitationDeliveryStatus.UNCERTAIN
    return None


def _finish(mail: OutboundMail, status: OutboundMailStatus, error: str, now: datetime) -> None:
    mail.status, mail.last_error, mail.finished_at, mail.sealed_code = status, error, now, ""
    if status != OutboundMailStatus.UNCERTAIN:
        release(mail)
    mail.save()
    delivery = invitation_delivery(status, error)
    if mail.invitation_id is not None and delivery is not None:
        WorkspaceInvitation.objects.filter(pk=mail.invitation_id).update(delivery_status=delivery)
    if mail.kind == OutboundMailKind.FIRST_EMAIL_STEP:
        record_step_mail(mail)
    if mail.kind == OutboundMailKind.ADDRESS_UNREACHABLE and status in (
        OutboundMailStatus.SENT,
        OutboundMailStatus.UNCERTAIN,
    ):
        record_told(mail, now)
    _report(mail)


def _tried_until_expiry(mail: OutboundMail) -> bool:
    """Nobody asks again for the warning before a purge, and the purge does not wait for it."""
    return mail.kind == OutboundMailKind.PURGE_WARNING


def _interrupted_warning(mail: OutboundMail) -> bool:
    """A warning neither cancelled nor erased while its worker waited for the server's answer."""
    return (
        _tried_until_expiry(mail)
        and mail.last_error == OutboundMailError.INTERRUPTED_SEND
        and mail.tenant_id is not None
    )


def _backoff(mail: OutboundMail) -> timedelta:
    return MAIL.delay(mail.attempts, jitter_seconds=provider_retry.draw_jitter_seconds())


def _retry_or_fail(mail: OutboundMail, now: datetime, error: str, delay: timedelta) -> None:
    retry_at = now + delay
    spent = MAIL.exhausted(mail.attempts) and not _tried_until_expiry(mail)
    if not spent and retry_at < mail.expires_at:
        mail.status, mail.last_error, mail.available_at = OutboundMailStatus.RETRY, error, retry_at
        release(mail)
        mail.transmit_started_at = mail.finished_at = None
        mail.save()
        logger.warning(
            "outbound_mail_retry mail_id=%s kind=%s attempts=%s error_code=%s",
            mail.pk,
            mail.kind,
            mail.attempts,
            error,
        )
    else:
        _finish(mail, OutboundMailStatus.FAILED, error, now)


def _recover(mail: OutboundMail, now: datetime) -> None:
    # The worker that held the lease is gone: after the transmit marker the mail may have left.
    if mail.transmit_started_at is not None:
        _finish(mail, OutboundMailStatus.UNCERTAIN, OutboundMailError.INTERRUPTED_SEND, now)
    else:
        # A warning is tried for days, so one that kills its worker must not return at once.
        delay = _backoff(mail) if _tried_until_expiry(mail) else timedelta()
        _retry_or_fail(mail, now, OutboundMailError.INTERRUPTED_CONNECTION, delay)


def _claim(
    mail_id: int, now: datetime, *, respect_forecasts: bool = False
) -> tuple[OutboundMail, uuid.UUID] | None:
    with transaction.atomic():
        tenant = _lock_workspace(mail_id)
        mail = OutboundMail.objects.select_for_update(nowait=True).filter(pk=mail_id).first()
        if mail is None or mail.status not in OPEN_MAIL:
            return None
        if mail.status == OutboundMailStatus.SENDING:
            if expired(mail, now):
                _recover(mail, now)
            return None
        if mail.available_at > now:
            return None
        if mail.expires_at <= now:
            _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.EXPIRED, now)
            return None
        # Ended before connecting: an overtaken mail must not fail on a mail server that is down.
        if mail.kind in ROLE_MAIL and role_change_to_tell(mail) is None:
            _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.SUBJECT_UNAVAILABLE, now)
            return None
        tier = mail_tier(
            mail.kind,
            internal=bool(tenant and tenant.is_internal),
            installer=_plant_link(mail),
        )
        if (respect_forecasts or tier == MailTier.INTERNAL_NOTICE) and preceding_work_due(
            tier, now
        ):
            return None
        token = take(mail, OutboundMailStatus.SENDING, now, LEASE_DURATION)
        mail.transmit_started_at = None
        mail.save()
        if tenant:
            advance_turn(
                band("mail:notices", tenant.is_internal),
                workspace_id=tenant.pk,
                item_id=scoped_mail().values_list("region_key", flat=True).get(pk=mail_id) or 0,
                is_internal=tenant.is_internal,
                now=now,
            )
        return mail, token


def _anonymous_budget_left(clock: Callable[[], datetime]) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", ANONYMOUS_BUDGET_LOCK)
    now = clock()
    sent = OutboundMail.objects.filter(
        kind__in=ANONYMOUS_MAIL, transmit_started_at__gt=now - timedelta(hours=1)
    ).count()
    return sent < ANONYMOUS_MAIL_PER_HOUR


def _signup_code_budget_exhausted(clock: Callable[[], datetime]) -> str | None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", SIGNUP_CODE_BUDGET_LOCK)
    now = clock()
    counts = OutboundMail.objects.filter(
        kind=OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP,
        transmit_started_at__gt=now - timedelta(days=1),
    ).aggregate(
        hour=Count("pk", filter=Q(transmit_started_at__gt=now - timedelta(hours=1))),
        day=Count("pk"),
    )
    if counts["day"] >= SIGNUP_CODE_PER_DAY:
        return "daily"
    if counts["hour"] >= SIGNUP_CODE_PER_HOUR:
        return "hourly"
    return None


def _plant_link(mail: OutboundMail) -> bool:
    return mail.kind in LINK_KINDS and "subject_id" in mail.context


@sensitive_variables()
def _compose(mail: OutboundMail, now: datetime) -> EmailMultiAlternatives | OutboundMailError:
    if _plant_link(mail):
        if mail.kind == OutboundMailKind.ACCOUNT_DISCONNECTED:
            if (
                not settings.PYRACAST_PLANT_LINKS
                or open_entries(int(mail.context["provider"]))
                .filter(GONE, key__iexact=mail.recipient)
                .exists()
            ):
                return OutboundMailError.RECIPIENT_UNAVAILABLE
            return compose_notice(mail, now)
        return compose_installer_mail(mail, now)
    if mail.invitation_id is not None:
        return compose_invitation(mail.invitation_id, mail.language, now)
    if mail.kind in EVENT_MAIL:
        return compose_event_mail(mail)
    if mail.kind == OutboundMailKind.WAITING_TASKS:
        return compose_waiting_tasks(mail, now)
    code = unseal_code(mail.sealed_code) if mail.sealed_code else ""
    return compose_account_mail(mail, code, now=now)


def _ended(mail: OutboundMail, now: datetime) -> bool:
    if expired(mail, now):
        _recover(mail, now)
        return True
    if mail.expires_at <= now:
        _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.EXPIRED, now)
        return True
    if (
        _plant_link(mail)
        and mail.kind == OutboundMailKind.ACCOUNT_DISCONNECTED
        and next_window(now) > now
    ):
        mail.available_at = next_window(now)
        mail.status = OutboundMailStatus.PENDING
        release(mail)
        mail.save()
        return True
    return False


def _approvals_beside(mail_id: int, now: datetime) -> QuerySet[OutboundMail]:
    """The other unsent approval mails of the person whom the mail tells of one: held ones, due
    retries, and rows another worker has claimed and not yet authorized, which takes the account
    first."""
    first = OutboundMail.objects.filter(
        pk=mail_id,
        kind=OutboundMailKind.PLANT_APPROVED,
        recipient_user_id=OuterRef("recipient_user_id"),
        recipient=OuterRef("recipient"),
        language=OuterRef("language"),
    )
    claimed = Q(status=OutboundMailStatus.SENDING, transmit_started_at=None)
    held = Q(status=OutboundMailStatus.PENDING)
    due = Q(status=OutboundMailStatus.RETRY, available_at__lte=now)
    return OutboundMail.objects.filter(
        Exists(first), held | due | claimed, kind=OutboundMailKind.PLANT_APPROVED
    ).exclude(pk=mail_id)


def _lock_notice_subjects(tenant_ids: Collection[int], region_ids: Collection[int]) -> set[int]:
    """Workspaces before their plants' locations, each in key order; the locations that exist."""
    list(Tenant.objects.select_for_update(no_key=True).filter(pk__in=tenant_ids).order_by("pk"))
    regions = Region.objects.select_for_update(no_key=True).filter(pk__in=region_ids)
    found = set()
    for region in regions.order_by("pk"):
        locked_plant_id(region)
        found.add(region.pk)
    return found


def _lock_for_transmission(mail_id: int, now: datetime) -> tuple[OutboundMail | None, list[int]]:
    """The mail about to leave, locked after what it names, and the other approval mails whose
    workspaces are locked with it and may leave in the same message."""
    rows = OutboundMail.objects.filter(pk=mail_id)
    hint = rows.values_list(
        "kind",
        "recipient_user_id",
        "tenant_id",
        "audit_event_id",
        "plant_id",
        "audit_event__region_id",
    ).first()
    if hint is None:
        return None, []
    kind, user_id, tenant_id, event_id, plant_id, region_id = hint
    beside: list[int] = []
    if kind in PLANT_NOTICE_MAIL and tenant_id is not None and region_id is not None:
        others = list(
            _approvals_beside(mail_id, now).values_list("pk", "tenant_id", "audit_event__region_id")
        )
        beside = [pk for pk, _, _ in others]
        # Never wait for an account or workspace while holding a notice that cleanup needs.
        lock_account(user_id)
        # An approval mail always names its workspace.
        locked = _lock_notice_subjects(
            {tenant_id, *(cast(int, tenant) for _, tenant, _ in others)},
            {region_id, *(region for _, _, region in others)},
        )
        if region_id not in locked:
            return None, []
        rows = rows.filter(
            recipient_user_id=user_id,
            tenant_id=tenant_id,
            audit_event_id=event_id,
            plant_id=plant_id,
            audit_event__region_id=region_id,
        )
    elif kind in WORKSPACE_KINDS or kind in LINK_KINDS:
        _lock_workspace(mail_id)
    return rows.filter(kind=kind).select_for_update(of=("self",)).first(), beside


def _join_approvals(
    mail: OutboundMail, alone: EmailMultiAlternatives, beside: list[int], now: datetime
) -> tuple[EmailMultiAlternatives, list[OutboundMail]]:
    """The message that also tells the other approvals, and their rows. Each is checked as if it
    left alone; one that a transaction holds keeps its own turn."""
    rows = (
        _approvals_beside(mail.pk, now)
        .filter(pk__in=beside, expires_at__gt=now)
        .select_for_update(skip_locked=True, of=("self",))
        .order_by("pk")
    )
    standing = []
    for row in rows:
        refusal = compose_event_mail(row)
        if isinstance(refusal, OutboundMailError):
            _finish(row, OutboundMailStatus.SKIPPED, refusal, now)
        else:
            standing.append(row)
    if not standing:
        return alone, []
    return compose_approvals_mail([mail, *standing]), standing


def _authorize(
    mail_id: int, token: uuid.UUID, clock: Callable[[], datetime], message: EmailMultiAlternatives
) -> bool:
    """Runs on the open connection, just before the mail transaction: re-checks the lease and
    the intent, renders the message in memory, checks them again on a fresh reading, since the
    budget lock and the composition may outlast the lease, and sets the transmit marker to it."""
    with transaction.atomic():
        mail, beside = _lock_for_transmission(mail_id, clock())
        now = clock()
        if mail is None or not carries(mail, token, OutboundMailStatus.SENDING):
            return False
        if _ended(mail, now):
            return False
        if mail.kind in ANONYMOUS_MAIL and not _anonymous_budget_left(clock):
            _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.BUDGET_EXHAUSTED, clock())
            return False
        if (
            mail.kind == OutboundMailKind.EMAIL_CONFIRMATION_SIGNUP
            and (budget_reason := _signup_code_budget_exhausted(clock)) is not None
        ):
            record_security_event(
                SecurityEvent.MAIL_BUDGET_REACHED,
                scope="signup_code",
                reason=budget_reason,
            )
            _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.BUDGET_EXHAUSTED, clock())
            return False
        composed = _compose(mail, now)
        if isinstance(composed, OutboundMailError):
            _finish(mail, OutboundMailStatus.SKIPPED, composed, now)
            return False
        composed, joined = _join_approvals(mail, composed, beside, now)
        if _ended(mail, now := clock()):
            return False
        message.subject, message.body, message.to = composed.subject, composed.body, composed.to
        message.from_email, message.extra_headers = composed.from_email, composed.extra_headers
        message.alternatives = composed.alternatives
        mail.transmit_started_at = now
        mail.save(update_fields=["transmit_started_at"])
        # They share the lease, and so the outcome.
        for row in joined:
            if row.status != OutboundMailStatus.SENDING:
                row.status, row.attempts = OutboundMailStatus.SENDING, row.attempts + 1
            row.lease_token, row.lease_expires_at = token, mail.lease_expires_at
            row.transmit_started_at = now
            row.save()
        return True


def _record(token: uuid.UUID, now: datetime, outcome: OutboundMailStatus, error: str) -> bool:
    with transaction.atomic():
        mails = list(
            OutboundMail.objects.select_for_update()
            .filter(
                lease_token=token,
                status__in=(OutboundMailStatus.SENDING, OutboundMailStatus.UNCERTAIN),
            )
            .order_by("pk")
        )
        if not mails:
            return False
        # Rows of one message are retried at one time, so they leave in one message again.
        delay = _backoff(max(mails, key=lambda mail: mail.attempts))
        for mail in mails:
            _settle(mail, now, outcome, error, delay)
        return outcome == OutboundMailStatus.SENT


def _settle(
    mail: OutboundMail,
    now: datetime,
    outcome: OutboundMailStatus,
    error: str,
    delay: timedelta,
) -> None:
    if (
        outcome == OutboundMailStatus.RETRY
        and mail.status == OutboundMailStatus.UNCERTAIN
        and not _interrupted_warning(mail)
    ):
        # Its code was erased when it became uncertain, so the intent never reopens.
        _finish(mail, OutboundMailStatus.FAILED, error, now)
    elif outcome == OutboundMailStatus.RETRY:
        _retry_or_fail(mail, now, error, delay)
    else:
        _finish(mail, outcome, error, now)


def send_outbound_mail(mail_id: int, now: datetime, *, respect_forecasts: bool = False) -> bool:
    return _attempt_send(mail_id, now, respect_forecasts=respect_forecasts) is True


def _attempt_send(mail_id: int, now: datetime, *, respect_forecasts: bool = False) -> bool | None:
    """None if unclaimed, otherwise whether delivery succeeded."""
    clock = Clock(now).now
    claimed = claim_unless_contended(
        "send_outbound_mail",
        mail_id,
        lambda: _claim(mail_id, now, respect_forecasts=respect_forecasts),
    )
    if claimed is None:
        return None
    mail, token = claimed
    message = EmailMultiAlternatives(to=[mail.recipient])
    transmitting = False

    with sender_at_work() as at_work:

        def before_send() -> bool:
            nonlocal transmitting
            with transaction.atomic():
                at_work.take()
                transmitting = _authorize(mail_id, token, clock, message)
            return transmitting

        try:
            send(message, before_send=before_send)
        except SendCancelledError:
            return False
        except NotSentError as error:
            final = error.refuses_message or (
                isinstance(error, PermanentlyNotSentError) and not _tried_until_expiry(mail)
            )
            outcome = OutboundMailStatus.FAILED if final else OutboundMailStatus.RETRY
            code = str(error.code)
        except DeliveryUncertainError:
            outcome, code = OutboundMailStatus.UNCERTAIN, str(MailFailure.OUTCOME_UNCERTAIN)
        except Exception as error:
            logger.warning(
                "outbound_mail_send_failed mail_id=%s kind=%s error_type=%s transmitting=%s",
                mail_id,
                mail.kind,
                type(error).__name__,
                transmitting,
            )
            outcome, code = (
                (OutboundMailStatus.UNCERTAIN, str(MailFailure.OUTCOME_UNCERTAIN))
                if transmitting
                else (OutboundMailStatus.RETRY, str(MailFailure.NOT_SENT))
            )
        else:
            outcome, code = OutboundMailStatus.SENT, ""
        return _record(token, clock(), outcome, code)


def notice_cancellation(now: datetime) -> dict[str, Expression]:
    pending = Q(status__in=OPEN_MAIL)
    unsent = pending & Q(transmit_started_at__isnull=True)
    return {
        "status": Case(
            When(unsent, then=Value(OutboundMailStatus.SKIPPED)),
            When(pending, then=Value(OutboundMailStatus.UNCERTAIN)),
            default=F("status"),
        ),
        "last_error": Case(
            When(pending, then=Value(OutboundMailError.SUBJECT_UNAVAILABLE)),
            default=F("last_error"),
        ),
        "finished_at": Case(When(pending, then=Value(now)), default=Coalesce("finished_at", now)),
        "lease_token": Case(When(unsent, then=None), default=F("lease_token")),
        "lease_expires_at": Case(When(unsent, then=None), default=F("lease_expires_at")),
    }


def cancel_plant_notices(notices: QuerySet[OutboundMail], now: datetime) -> None:
    ids = list(
        notices.filter(status__in=OPEN_MAIL, kind__in=PLANT_NOTICE_MAIL)
        .select_for_update(of=("self",))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if ids:
        OutboundMail.objects.filter(pk__in=ids).update(**notice_cancellation(now))


def end_expired_mail(now: datetime, limit: int = 100, *, eligible: Q | None = None) -> int:
    with transaction.atomic():
        ended = list(
            OutboundMail.objects.select_for_update(skip_locked=True)
            .filter(status__in=WAITING, expires_at__lte=now)
            .filter(eligible or Q())
            .order_by("pk")[:limit]
        )
        for mail in ended:
            _finish(mail, OutboundMailStatus.SKIPPED, OutboundMailError.EXPIRED, now)
    return len(ended)


def purge_finished_mail(cutoff: datetime, limit: int) -> int:
    with transaction.atomic():
        ids = list(
            OutboundMail.objects.select_for_update(skip_locked=True)
            .exclude(status__in=OPEN_MAIL)
            .exclude(pk__in=last_told().values("pk"))
            .filter(finished_at__lt=cutoff)
            .order_by("finished_at", "pk")
            .values_list("pk", flat=True)[:limit]
        )
        return OutboundMail.objects.filter(pk__in=ids).delete()[0]


def _settle_invitations(invitation_ids: list[int], status: str, error: str) -> None:
    delivery = invitation_delivery(status, error)
    ids = sorted({pk for pk in invitation_ids if pk is not None})
    if delivery is None or not ids:
        return
    locked = list(
        WorkspaceInvitation.objects.select_for_update()
        .filter(pk__in=ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    WorkspaceInvitation.objects.filter(pk__in=locked).update(delivery_status=delivery)


def settle_interrupted_mail(now: datetime) -> None:
    """A restored archive's in-flight mail, before any process starts: no process owns its
    leases. Past the transmit marker a mail may have left, so it stays unsent."""
    released = {"lease_token": None, "lease_expires_at": None}
    sending = OutboundMail.objects.filter(status=OutboundMailStatus.SENDING)
    marked = sending.filter(transmit_started_at__isnull=False)
    invitations = list(marked.values_list("invitation_id", flat=True))
    for notice in marked.filter(kind=OutboundMailKind.ADDRESS_UNREACHABLE):
        record_told(notice, now)
    marked.update(
        status=OutboundMailStatus.UNCERTAIN,
        last_error=OutboundMailError.INTERRUPTED_SEND,
        finished_at=now,
        sealed_code="",
        **released,
    )
    _settle_invitations(
        invitations, OutboundMailStatus.UNCERTAIN, OutboundMailError.INTERRUPTED_SEND
    )
    sending.filter(transmit_started_at__isnull=True).update(
        status=OutboundMailStatus.RETRY,
        last_error=OutboundMailError.INTERRUPTED_CONNECTION,
        available_at=now,
        **released,
    )
    OutboundMail.objects.filter(
        status=OutboundMailStatus.UNCERTAIN, lease_token__isnull=False
    ).update(**released)


def settle_archive_mail(archive_last_mail_id: int, now: datetime) -> int:
    """At a restore hold's lift, every archive mail still open may already have gone out before
    the restore; each ends unsent and its invitation shows that its delivery is not known. A row
    erased meanwhile matches nothing and stays erased."""
    open_mail = OutboundMail.objects.filter(status__in=OPEN_MAIL, pk__lte=archive_last_mail_id)
    locked = list(open_mail.select_for_update().order_by("pk").values_list("pk", "invitation_id"))
    ids = [pk for pk, _ in locked]
    ended = open_mail.filter(pk__in=ids).update(
        status=OutboundMailStatus.SKIPPED,
        last_error=OutboundMailError.RESTORED,
        finished_at=now,
        sealed_code="",
        lease_token=None,
        lease_expires_at=None,
    )
    _settle_invitations(
        [invitation for _, invitation in locked],
        OutboundMailStatus.SKIPPED,
        OutboundMailError.RESTORED,
    )
    return ended
