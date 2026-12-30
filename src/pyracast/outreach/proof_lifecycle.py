from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, TypedDict

from django.db import transaction
from django.db.models import F, Q, QuerySet, Value
from django.db.models.functions import Coalesce

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.epias import TIMEZONE
from pyracast.outreach.models import OPEN_PROOF_STATUSES, ProofRequest
from pyracast.outreach.models import ProofRequestStatus as Status
from pyracast.outreach.pack_guardrails import default_settled_month, settlement_calendar
from pyracast.outreach.pack_types import PackRefusal

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

OPEN_RETENTION = timedelta(days=180)


class QueueFields(TypedDict):
    needs_reply: bool
    settled_month: str


type QueuedRequest = WithAnnotations[ProofRequest, QueueFields]


def proof_queue(today: date) -> QuerySet[QueuedRequest]:
    month = default_settled_month(today)
    calendar = month if isinstance(month, PackRefusal) else settlement_calendar(month[1])
    waiting = Q(status=Status.INSUFFICIENT_HISTORY)
    label = "unknown"
    if not isinstance(month, PackRefusal) and not isinstance(calendar, PackRefusal):
        label = month[0].strftime("%Y-%m")
        settled_at = datetime.combine(calendar.review_on, time(), TIMEZONE)
        waiting &= Q(period_last_day__lte=month[1], verified_at__lt=settled_at)
    return ProofRequest.objects.annotate(
        needs_reply=Q(status__in=(Status.SUBMITTED, Status.VERIFIED)) | waiting,
        settled_month=Value(label),
    )


def requests_needing_reply(today: date) -> QuerySet[QueuedRequest]:
    return proof_queue(today).filter(needs_reply=True)


def erase_proof(
    row: ProofRequest, now: datetime, *, reason: str, actor_id: int | None = None
) -> None:
    if row.status != Status.DECLINED:
        row.status = Status.EXPIRED
    row.erased_at = now
    row.token_hash = row.released_payload = None
    row.requester_email = row.requester_email_digest = row.requester_company = ""
    row.requested_plant_name = row.requested_eic = row.requested_province = ""
    row.requested_capacity_mw = None
    row.plant = None
    row.period_first_day = row.period_last_day = None
    row.verification_note = row.display_plant_name = row.dedup_key = ""
    row.revision += 1
    row.save()
    record_security_event(
        SecurityEvent.PROOF_REQUEST_ERASED, target_id=row.pk, reason=reason, user_id=actor_id
    )


def _update_due(due: QuerySet[ProofRequest], limit: int, **changes: object) -> int:
    if not due.exists():
        return 0
    with transaction.atomic():
        ids = list(
            due.select_for_update(skip_locked=True)
            .order_by("pk")
            .values_list("pk", flat=True)[:limit]
        )
        if not ids:
            return 0
        return ProofRequest.objects.filter(pk__in=ids).update(revision=F("revision") + 1, **changes)


def expire_elapsed_proof_links(cutoff: datetime, limit: int) -> int:
    due = ProofRequest.objects.filter(token_hash__isnull=False, expires_at__lte=cutoff)
    return _update_due(due, limit, token_hash=None, status=Status.EXPIRED)


def trim_expired_proof_payloads(cutoff: datetime, limit: int) -> int:
    due = ProofRequest.objects.alias(closed=Coalesce("revoked_at", "expires_at")).filter(
        erased_at=None, status=Status.EXPIRED, released_payload__isnull=False, closed__lte=cutoff
    )
    return _update_due(due, limit, released_payload=None)


def erase_closed_proof_requests(cutoff: datetime, limit: int, *, closed_period: timedelta) -> int:
    now = cutoff + closed_period
    pending_cutoff = now - OPEN_RETENTION
    due = ProofRequest.objects.alias(
        closed=Coalesce("declined_at", "revoked_at", "expires_at")
    ).filter(
        Q(status__in=(Status.DECLINED, Status.EXPIRED), closed__lte=cutoff)
        | Q(status__in=OPEN_PROOF_STATUSES, submitted_at__lte=pending_cutoff),
        erased_at=None,
    )
    if not due.exists():
        return 0
    with transaction.atomic():
        rows = due.select_for_update(skip_locked=True).order_by("submitted_at", "pk")[:limit]
        for row in rows:
            erase_proof(row, now, reason="retention")
        return len(rows)
