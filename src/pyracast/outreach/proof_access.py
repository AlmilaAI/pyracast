import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from pyracast.accounts.audit import SecurityEvent, record_security_event
from pyracast.errors import DomainError, ErrorCode

from .customer_proof_payload import CustomerProofReadyPayload
from .models import ProofRequest, ProofRequestStatus
from .proof_limits import charge_failure, charge_read, check_failure_limit

PROOF_TOKEN_PREFIX = "pyr_proof_"  # noqa: S105


@dataclass(frozen=True, slots=True)
class ReleasedProof:
    expires_at: datetime
    payload: CustomerProofReadyPayload


def issue_proof_token() -> str:
    return f"{PROOF_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"


@sensitive_variables("raw_token")
def proof_token_digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode()).hexdigest()


@sensitive_variables("raw_token")
def load_proof_by_token(
    raw_token: object, *, client_ip: str | None, record_view: bool
) -> ReleasedProof:
    check_failure_limit(client_ip)
    if isinstance(raw_token, str) and re.fullmatch(
        PROOF_TOKEN_PREFIX + r"[\w-]{43}", raw_token, re.ASCII
    ):
        proof = _read(proof_token_digest(raw_token), client_ip, record_view=record_view)
        if proof is not None:
            return proof
    charge_failure(client_ip)
    record_security_event(SecurityEvent.PROOF_VIEW_FAILED, client_ip=client_ip, reason="invalid")
    raise DomainError(ErrorCode.PROOF_UNAVAILABLE, status=404)


@transaction.atomic
def _read(digest: str, client_ip: str | None, *, record_view: bool) -> ReleasedProof | None:
    # The same lock protects downloads and first views against concurrent revocation.
    row = (
        ProofRequest.objects.select_for_update()
        .filter(token_hash=digest, status=ProofRequestStatus.RELEASED)
        .first()
    )
    now = timezone.now()
    if row is None or row.expires_at is None or row.expires_at <= now:
        return None
    charge_read(client_ip, row.pk)
    if record_view:
        row.first_viewed_at = row.first_viewed_at or now
        row.last_viewed_at = max(now, row.last_viewed_at or now)
        row.view_count += 1
        row.save(update_fields=("first_viewed_at", "last_viewed_at", "view_count"))
    return ReleasedProof(row.expires_at, cast(CustomerProofReadyPayload, row.released_payload))
