import hashlib
from datetime import date
from decimal import Decimal

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.accounts.models import Language
from pyracast.db import violated_constraint

from .models import OPEN_PROOF_STATUSES, ProofRequest, RequesterRole
from .proof_limits import charge_submission
from .refusals import address_digest
from .wording import name_key

FIRST_PROOF_NOTICE_DATE = date(2026, 12, 30)
_REQUEST_LOCK = 0x50595052


def submit_proof_request(
    *,
    client_ip: str | None,
    email: str,
    role: RequesterRole,
    company_name: str,
    plant_name: str,
    plant_eic: str,
    province: str,
    capacity_mw: Decimal | None,
    language: Language,
    notice_version: date,
    website: str,
) -> None:
    charge_submission(client_ip)
    email_digest = address_digest(email)
    identity = f"{email_digest}:{plant_eic or name_key(plant_name)}"
    key = hashlib.sha256(identity.encode()).hexdigest()
    now = timezone.now()
    row = ProofRequest(
        requested_plant_name=plant_name,
        requested_eic=plant_eic,
        requested_province=province,
        requested_capacity_mw=capacity_mw,
        requester_email=email,
        requester_email_digest=email_digest,
        requester_role=role,
        requester_company=company_name,
        language=language,
        kvkk_notice_version=notice_version.isoformat(),
        kvkk_acknowledged_at=now,
        dedup_key=key,
        submitted_at=now,
    )
    try:
        _store(row, client_ip, spam=bool(website))
    except IntegrityError as error:
        if violated_constraint(error) != "proofrequest_open_dedup_uniq":
            raise


@transaction.atomic
def _store(row: ProofRequest, client_ip: str | None, *, spam: bool) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))", [_REQUEST_LOCK, row.dedup_key]
        )
    duplicate = ProofRequest.objects.filter(
        dedup_key=row.dedup_key, status__in=OPEN_PROOF_STATUSES
    ).exists()
    if spam:
        record_security_event(
            SecurityEvent.PROOF_REQUEST_SPAM_DROPPED, client_ip=client_ip, reason="honeypot"
        )
        return
    if duplicate:
        return
    row.save(force_insert=True)
    record_security_event(
        SecurityEvent.PROOF_REQUEST_SUBMITTED,
        client_ip=client_ip,
        address=row.requester_email,
        target_id=row.pk,
    )
