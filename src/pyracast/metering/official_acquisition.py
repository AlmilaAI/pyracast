import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from itertools import takewhile
from typing import Any, overload
from uuid import UUID

from django.db import Error as DatabaseFault
from django.db import transaction
from django.db.models import Max

from pyracast.background.clock import Clock
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import claimable, expired, owns, release, take
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.epias import (
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    RESPONSE_CHANGED_CODES,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    OfficialKgupDay,
    publication_digest,
    response_changed,
)
from pyracast.metering.market_admission import (
    finish_permit,
    grant,
    job_retry_at,
    may_claim,
    owns_permit,
    probe_reserved,
    provider_cooldown,
    refused_call,
)
from pyracast.metering.market_priority import PUBLICATION
from pyracast.metering.official_evidence import Evidence, FinalUnit, UnitIdentity, unit_evidence
from pyracast.metering.official_publication_models import (
    CONTRACT,
    FINAL_CONTRACT,
    MARKET_ZONE,
    OPEN_REQUESTS,
    PROVIDER,
    OfficialAttempt,
    OfficialEdition,
    OfficialIncident,
    OfficialReceipt,
    OfficialRequest,
    OfficialResource,
)
from pyracast.metering.official_schedule_policy import (
    DAILY_RETRY,
    PUBLICATION_DEADLINE,
    RETURN_PAUSES,
    first_plan_day,
)

logger = logging.getLogger(__name__)
CATALOGUE_CONTRACT = "catalogue_complete_v2"
GAPS = ("epias_official_schedule_partial", "unpublished_data")
IDENTITY = "epias_schedule_identity_mismatch"
CONFLICT = "epias_revision_conflict"
COLLECTION_FAILED = "epias_request_failed"
PUBLIC_ERRORS = RESPONSE_CHANGED_CODES | {
    *GAPS,
    IDENTITY,
    CONFLICT,
    CREDENTIALS_MISSING,
    CREDENTIALS_REJECTED,
    "market_request_cancelled",
    "market_account_unavailable",
    "epias_deadline_exceeded",
    "epias_schedule_discovery_ambiguous",
    "epias_schedule_not_solar_only",
    "epias_response_too_large",
    "invalid_epias_json",
    "invalid_epias_ticket",
}


class UnforeseenReadError(EpiasError):
    """Reading or checking the answer broke on something none of the checks names."""

    def __init__(self, call: EpiasCall) -> None:
        super().__init__(COLLECTION_FAILED, call=call)


@dataclass(frozen=True, slots=True)
class Scope:
    product: str
    day: date
    params: dict[str, Any]
    resource_id: int | None = None
    contract: str = CONTRACT

    @property
    def key(self) -> str:
        return publication_digest(
            [PROVIDER, MARKET_ZONE, self.contract, self.product, self.day, self.params]
        )

    @classmethod
    def plan(cls, resource: OfficialResource, day: date) -> Scope:
        return cls(
            "plan", day, {"uevcb_eic": resource.uevcb_eic}, resource.pk, resource.contract_version
        )


def _locked_resource(resource_id: int | None) -> OfficialResource | None:
    if resource_id is None:
        return None
    return OfficialResource.objects.select_for_update().get(pk=resource_id)


def _cancelled() -> EpiasError:
    return EpiasError("market_request_cancelled", retryable=False)


def owns_permit_for_request(row: OfficialRequest, now: datetime) -> bool:
    permit = (
        OfficialAttempt.objects.filter(request=row, status="started")
        .values_list("permit_token", flat=True)
        .first()
    )
    return bool(permit and owns_permit(permit, now))


def _collection_stopped(row: OfficialRequest, resource: OfficialResource | None) -> bool:
    return resource is not None and resource.state == "stopped" and row.purpose != "recheck"


def _return_lost(row: OfficialRequest, now: datetime) -> None:
    """A lost worker is no verdict on the plan and is asked again at once; only several lost
    attempts in a row count as a failed collection. The caller holds the unit's lock."""
    attempts = OfficialAttempt.objects.filter(request=row)
    attempts.filter(status="started").update(status="uncertain", finished_at=now)
    release(row)
    row.dispatched_at = None
    row.status = "pending"
    row.available_at = now
    latest = list(attempts.order_by("-pk")[: PROVIDER_JOB.max_attempts])
    lost_in_a_row = sum(1 for _ in takewhile(lambda item: item.status == "uncertain", latest))
    if row.purpose == "console" or _collection_stopped(row, row.resource):
        row.status = "superseded"
    elif PROVIDER_JOB.exhausted(lost_in_a_row):
        row.last_error, row.last_call, row.last_call_status = COLLECTION_FAILED, "", ""
        latest[0].request = row
        _collection_failed(latest[0], now)
    row.finished_at = None if row.status == "pending" else now
    row.save()


@transaction.atomic
def abandon(row: OfficialRequest, now: datetime) -> None:
    locked = (
        OfficialRequest.objects.select_for_update()
        .filter(pk=row.pk, lease_token=row.lease_token, status="running")
        .first()
    )
    if locked is not None:
        _return_lost(locked, now)


def _reusable_result(row: OfficialRequest, repair: bool, observed_since: datetime | None) -> bool:
    if row.status != "succeeded":
        return not repair
    if row.resource_id is None and row.contract_version != CATALOGUE_CONTRACT:
        return False
    return (
        observed_since is None
        or OfficialAttempt.objects.filter(
            request=row, status="succeeded", started_at__gte=observed_since
        ).exists()
    )


@transaction.atomic
def demand(
    scope: Scope,
    now: datetime,
    purpose: str,
    *,
    refresh: bool = False,
    repair: bool = False,
    observed_since: datetime | None = None,
) -> OfficialRequest:
    resource = _locked_resource(scope.resource_id)
    previous = OfficialRequest.objects.filter(scope_key=scope.key).order_by("-pk").first()
    if (
        resource
        and resource.state == "stopped"
        and not (
            previous
            and previous.status == "pending"
            and previous.purpose == "recheck"
            and purpose == "recheck"
        )
    ):
        raise _cancelled()
    if (
        previous
        and previous.status == "running"
        and (expired(previous, now) or not owns_permit_for_request(previous, now))
    ):
        abandon(previous, now)
        previous.refresh_from_db()
    if previous and previous.status != "superseded":
        if previous.status in ("pending", "running"):
            return previous
        if not refresh and _reusable_result(previous, repair, observed_since):
            return previous
        if previous.status == "awaiting_publication":
            OfficialRequest.objects.filter(pk=previous.pk, status="awaiting_publication").update(
                status="superseded"
            )
    daily = purpose == "daily"
    request, _ = OfficialRequest.objects.filter(status__in=OPEN_REQUESTS).get_or_create(
        scope_key=scope.key,
        defaults={
            "resource": resource,
            "contract_version": scope.contract,
            "product": scope.product,
            "target_date": scope.day,
            "scope_params": scope.params,
            "purpose": purpose,
            "available_at": now,
            "retry_until": datetime.combine(scope.day, time.min, TIMEZONE) + DAILY_RETRY
            if daily
            else None,
        },
    )
    return request


def recover_expired(now: datetime) -> None:
    requests = OfficialRequest.objects.filter(claimable("running", now))
    for request_id, resource_id in requests.order_by("pk").values_list("pk", "resource_id")[:100]:
        with transaction.atomic():
            resource = OfficialResource.objects.select_for_update(skip_locked=True)
            if resource_id is not None and not resource.filter(pk=resource_id).exists():
                continue
            row = requests.select_for_update(skip_locked=True).filter(pk=request_id).first()
            if row is not None:
                _return_lost(row, now)


def _ready_at(row: OfficialRequest, purpose: str, now: datetime) -> datetime:
    # A console read can spend the scheduled catalogue's next try, never a provider pause.
    available = now if purpose == "console" and row.purpose == "catalogue" else row.available_at
    return max(available, row.provider_pause_until or available)


def _begin(
    request: OfficialRequest,
    token: UUID | None,
    now: datetime,
    organization_id: int | None,
    uevcb_id: int | None,
    purpose: str,
) -> OfficialAttempt:
    skipped = probe_reserved(PUBLICATION, request.pk, now) if token is None else None
    error: EpiasError | None = None
    attempt: OfficialAttempt | None = None
    with transaction.atomic():
        if token is None:
            if not may_claim(PUBLICATION, request.pk, now, skipped=skipped):
                error = EpiasError("market_account_unavailable", retryable=False)
        elif not owns_permit(token, now, lock=True):
            error = _cancelled()
        if error is None:
            resource = _locked_resource(request.resource_id)
            locked = OfficialRequest.objects.select_for_update().get(pk=request.pk)
            if (
                locked.status != "pending"
                or _ready_at(locked, purpose, now) > now
                or _collection_stopped(locked, resource)
            ):
                error = _cancelled()
            else:
                lease = take(locked, "running", now, LEASE)
                locked.save()
                if token is None:
                    token = lease
                    grant(PUBLICATION, locked.pk, token, now + LEASE)
                attempt = OfficialAttempt.objects.create(
                    request=locked,
                    permit_token=token,
                    started_at=now,
                    organization_id=organization_id,
                    uevcb_id=uevcb_id,
                )
    if error is not None or attempt is None:
        raise error or _cancelled()
    return attempt


def _incident(attempt: OfficialAttempt, kind: str, now: datetime) -> None:
    row = attempt.request
    incident, created = OfficialIncident.objects.select_for_update().get_or_create(
        scope_key=row.scope_key,
        kind=kind,
        status="open",
        defaults={
            "resource_id": row.resource_id,
            "product": row.product,
            "target_date": row.target_date,
            "opened_at": now,
            "first_attempt": attempt,
            "last_seen_at": now,
            "last_attempt": attempt,
            "last_error": row.last_error,
            "last_call": row.last_call,
            "last_call_status": row.last_call_status,
        },
    )
    if not created:
        incident.last_attempt = attempt
        incident.last_seen_at = now
        incident.occurrence_count += 1
        incident.last_error = row.last_error
        incident.last_call, incident.last_call_status = row.last_call, row.last_call_status
        incident.save()


def _store(
    attempt: OfficialAttempt, evidence: Evidence, resource: OfficialResource | None, now: datetime
) -> OfficialEdition | None:
    row = attempt.request
    editions = OfficialEdition.objects.filter(scope_key=row.scope_key)
    latest = editions.order_by("-edition_number").first()
    digest = evidence.content_hash
    contract = resource.contract_version if resource is not None else CATALOGUE_CONTRACT
    if (
        evidence.revision
        and editions.filter(provider_revision_token=evidence.revision)
        .exclude(content_sha256=digest)
        .exists()
    ):
        attempt.quarantine_payload = {"content_sha256": digest, "items": evidence.payload}
        return None
    if latest and (
        latest.content_sha256,
        latest.provider_revision_token,
        latest.coherence_proof,
        latest.contract_version,
    ) == (digest, evidence.revision, evidence.proof, contract):
        edition = latest
    else:
        edition = OfficialEdition.objects.create(
            resource=resource,
            product=row.product,
            contract_version=contract,
            scope_key=row.scope_key,
            target_date=row.target_date,
            edition_number=latest.edition_number + 1 if latest else 1,
            content_sha256=digest,
            page_count=len(evidence.digests),
            page_digests=list(evidence.digests),
            provider_revision_token=evidence.revision,
            coherence_proof=evidence.proof,
            organization_id=attempt.organization_id,
            uevcb_id=attempt.uevcb_id,
            uevcb_eic=resource.uevcb_eic if resource else "",
            payload=evidence.payload,
            retrieved_at=evidence.retrieved_at,
            attempt=attempt,
        )
    row.contract_version = contract
    OfficialReceipt.objects.create(edition=edition, attempt=attempt, observed_at=now)
    OfficialIncident.objects.filter(scope_key=row.scope_key, status="open").update(
        status="resolved", resolved_at=now, resolved_by_attempt=attempt, resolved_by_edition=edition
    )
    if resource and (
        resource.last_identity_date is None or resource.last_identity_date <= row.target_date
    ):
        resource.last_org_id = attempt.organization_id
        resource.last_uevcb_id = attempt.uevcb_id
        resource.last_identity_date = row.target_date
        resource.save()
    return edition


def _retry(row: OfficialRequest, now: datetime, gap: bool) -> bool:
    if row.contract_version == FINAL_CONTRACT:
        pause = RETURN_PAUSES[min(row.attempts - 1, len(RETURN_PAUSES) - 1)]
        row.available_at = job_retry_at(now, 0, row.provider_pause_until, minimum=pause)
        return True
    if row.purpose == "recheck":
        return False
    deadline = row.retry_until
    if deadline and now >= deadline:
        row.retry_until = None
        row.attempts = 1
    if row.retry_until or (not row.automatic_returns and not PROVIDER_JOB.exhausted(row.attempts)):
        at = job_retry_at(
            now, row.attempts, row.provider_pause_until, minimum=timedelta(minutes=30)
        )
        if row.retry_until:
            final = row.retry_until - timedelta(minutes=1)
            if now < final < at and (row.provider_pause_until or now) <= final:
                at = final
    elif row.automatic_returns < len(RETURN_PAUSES) and row.purpose != "repair":
        at = job_retry_at(
            now, 0, row.provider_pause_until, minimum=RETURN_PAUSES[row.automatic_returns]
        )
        if row.target_date < first_plan_day(at.astimezone(TIMEZONE).date()):
            return False
        if (
            gap
            and at >= datetime.combine(row.target_date, time.min, TIMEZONE) + PUBLICATION_DEADLINE
        ):
            return False
        row.automatic_returns += 1
    else:
        return False
    row.available_at = at
    return True


def _collection_failed(attempt: OfficialAttempt, now: datetime) -> None:
    _incident(attempt, "collection_failed", now)
    attempt.request.status = "pending" if _retry(attempt.request, now, False) else "failed"


def _failure(
    attempt: OfficialAttempt, error: EpiasError, now: datetime, batch_retry: datetime | None
) -> None:
    row = attempt.request
    row.last_call, row.last_call_status = refused_call(error)
    attempt.last_call, attempt.last_call_status = row.last_call, row.last_call_status
    row.provider_pause_until, limited = provider_cooldown(now, error)
    code = str(error)
    if code not in PUBLIC_ERRORS:
        code = COLLECTION_FAILED
    row.last_error = attempt.error_code = code
    row.status = "failed"
    attempt.status = "failed"
    final = row.contract_version == FINAL_CONTRACT
    if batch_retry is not None:
        row.available_at = batch_retry
        row.status = "pending"
    elif row.purpose == "console":
        # A console query has no scheduled consumer. Only its caller needs the refusal.
        row.status = "superseded"
    elif not final and (isinstance(error, EpiasCredentialsError) or limited):
        row.attempts -= 1
        row.available_at = row.provider_pause_until or now
        row.status = "pending"
    elif not final and code in (
        "market_request_cancelled",
        "market_account_unavailable",
        "epias_deadline_exceeded",
    ):
        row.attempts -= 1
        row.available_at = now
        row.status = "pending"
    elif code == CONFLICT:
        attempt.status = "contradiction"
        _incident(attempt, "revision_conflict", now)
    elif response_changed(error):
        attempt.quarantine_payload = {"error": code}
        _incident(attempt, "response_changed", now)
    elif code in (IDENTITY, "epias_schedule_discovery_ambiguous"):
        _incident(attempt, "identity_broken", now)
    elif final:
        _incident(attempt, "collection_failed", now)
    elif code in GAPS or (
        row.retry_until
        and now < row.retry_until
        and error.call == EpiasCall.PLAN
        and error.http_status == 400
    ):
        attempt.status = "partial" if code == GAPS[0] else "unpublished"
        row.status = "pending" if _retry(row, now, True) else "awaiting_publication"
    elif isinstance(error, UnforeseenReadError):
        _collection_failed(attempt, now)
    elif error.retryable and _retry(row, now, False):
        row.status = "pending"
    else:
        _incident(attempt, "collection_failed", now)
    if final and row.status == "failed":
        _retry(row, now, False)
        row.status = "pending"


@transaction.atomic
def _finish(
    attempt: OfficialAttempt,
    now: datetime,
    evidence: Evidence | None,
    error: EpiasError | None,
    *,
    standalone: bool,
    batch_retry: datetime | None = None,
) -> OfficialEdition | None:
    permit = attempt.permit_token
    lease = attempt.request.lease_token
    if not permit or not lease or not owns_permit(permit, now, lock=True):
        raise error or _cancelled()
    resource = _locked_resource(attempt.request.resource_id)
    row = OfficialRequest.objects.select_for_update().get(pk=attempt.request_id)
    if not owns(row, lease, "running", now):
        raise error or _cancelled()
    attempt.request = row
    if evidence is not None:
        if evidence.unit is not None:
            attempt.organization_id = evidence.unit.organization_id
            attempt.uevcb_id = evidence.unit.uevcb_id
        attempt.page_count = len(evidence.digests)
        attempt.page_digests = list(evidence.digests)
        attempt.provider_revision_token = evidence.revision
        row.result_edition = _store(attempt, evidence, resource, now)
        if row.result_edition is None:
            error = EpiasError(CONFLICT, retryable=False)
    if error is not None:
        _failure(attempt, error, now, batch_retry)
    else:
        row.status = attempt.status = "succeeded"
        row.last_error = row.last_call = row.last_call_status = ""
        if row.contract_version == FINAL_CONTRACT and evidence is not None and not evidence.payload:
            attempt.status = "unpublished"
            row.last_error = "unpublished_data"
    if row.status == "pending" and _collection_stopped(row, resource):
        row.status = "superseded"
    attempt.finished_at = now
    attempt.save()
    release(row)
    row.dispatched_at = None
    row.finished_at = None if row.status == "pending" else now
    row.save()
    if standalone:
        finish_permit(permit, now, error)
    return row.result_edition


@dataclass(slots=True)
class Acquisition:
    clock: Clock
    token: UUID | None = None
    refresh: bool = False
    repair: bool = False
    retry_at: datetime | None = None
    catalogue_since: datetime | None = None
    observed_since: datetime | None = None
    _catalogue_requests: set[int] = field(default_factory=set, init=False)

    def _remember_catalogue_request(self, request: OfficialRequest) -> None:
        if request.resource_id is None:
            self._catalogue_requests.add(request.pk)

    def catalogues_started_since(self, since: datetime) -> bool:
        requests = self._catalogue_requests
        return bool(requests) and (
            OfficialAttempt.objects.filter(
                request_id__in=requests, status="succeeded", started_at__gte=since
            )
            .values("request_id")
            .distinct()
            .count()
            == len(requests)
        )

    @overload
    def acquire(
        self,
        scope: Scope,
        purpose: str,
        read: Callable[[], Evidence],
        unit: None = None,
    ) -> OfficialEdition: ...

    @overload
    def acquire(
        self,
        scope: Scope,
        purpose: str,
        read: Callable[[], Evidence | None],
        unit: UnitIdentity | None = None,
    ) -> OfficialEdition | None: ...

    def acquire(
        self,
        scope: Scope,
        purpose: str,
        read: Callable[[], Evidence | None],
        unit: UnitIdentity | None = None,
    ) -> OfficialEdition | None:
        now = self.clock.now()
        since = self.observed_since
        if purpose == "catalogue" and self.catalogue_since is not None:
            since = max(since, self.catalogue_since) if since is not None else self.catalogue_since
        request = demand(
            scope,
            now,
            purpose,
            refresh=self.refresh,
            repair=self.repair,
            observed_since=since,
        )
        if request.status == "succeeded":
            self._remember_catalogue_request(request)
            return request.result_edition
        ready = _ready_at(request, purpose, now)
        if request.status != "pending" or ready > now:
            if request.status == "pending":
                self.retry_at = max(self.retry_at or ready, ready)
            if request.last_error == "unpublished_data":
                return None
            raise EpiasError(
                request.last_error or "market_account_unavailable",
                retryable=request.status != "failed",
                call=EpiasCall(request.last_call or scope.product),
                received=request.last_error in RESPONSE_CHANGED_CODES,
                http_status=int(request.last_call_status)
                if request.last_call_status.isdigit()
                else None,
            )
        attempt = _begin(
            request,
            self.token,
            now,
            unit.organization_id if unit else None,
            unit.uevcb_id if unit else None,
            purpose,
        )
        error = None
        evidence = None
        try:
            evidence = read()
            if evidence is None:
                error = EpiasError("unpublished_data")
        except EpiasError as failure:
            error = failure
        except DatabaseFault:
            raise
        except Exception as failure:
            log_failure(logger, "official_publication_failed", failure, request=request.pk)
            error = UnforeseenReadError(EpiasCall(scope.product))
        edition = _finish(attempt, self.clock.now(), evidence, error, standalone=self.token is None)
        if attempt.request.status == "pending":
            self.retry_at = max(self.retry_at or now, attempt.request.available_at)
        if error:
            if str(error) == "unpublished_data":
                return None
            raise error
        if edition is None:
            raise EpiasError(CONFLICT, retryable=False)
        self._remember_catalogue_request(request)
        return edition


def final_resume_at(now: datetime) -> datetime:
    pause = OfficialRequest.objects.filter(
        contract_version=FINAL_CONTRACT, automatic_returns__gt=0
    ).aggregate(until=Max("provider_pause_until"))["until"]
    return max(pause or now, now)


@transaction.atomic
def _pause_final_calls(
    attempts: list[tuple[OfficialAttempt, FinalUnit]], failure: EpiasError, now: datetime
) -> None:
    # The account serializes calls. One request carries the stream's consecutive
    # refusals, even if a different delivery day gets the next turn.
    requests = OfficialRequest.objects.filter(contract_version=FINAL_CONTRACT)
    previous = requests.filter(automatic_returns__gt=0)
    step = min(previous.aggregate(n=Max("automatic_returns"))["n"] or 0, len(RETURN_PAUSES) - 1)
    pause, _ = provider_cooldown(now, failure)
    retry = job_retry_at(now, 0, pause, minimum=RETURN_PAUSES[step])
    for attempt, _ in attempts:
        _finish(attempt, now, None, failure, standalone=False, batch_retry=retry)
    probe = attempts[0][0]
    _incident(probe, "response_changed" if response_changed(failure) else "collection_failed", now)
    previous.update(automatic_returns=0)
    requests.filter(pk=probe.request_id).update(
        automatic_returns=step + 1, provider_pause_until=retry
    )
    requests.filter(status="pending", available_at__lt=retry).update(available_at=retry)


def _final_evidence(
    answer: OfficialKgupDay | EpiasError | None,
    target: FinalUnit,
    day: date,
    published: set[str],
) -> Evidence:
    if answer is None:
        raise EpiasError(IDENTITY, retryable=False)
    if isinstance(answer, EpiasError):
        raise answer
    unit = target.unit
    if not target.dated_organization:
        if answer.organization_id is not None:
            unit = replace(unit, organization_id=answer.organization_id)
        elif not answer.hours:
            answer = replace(answer, organization_id=unit.organization_id)
    evidence = unit_evidence(answer, unit, day)
    if evidence is not None:
        return evidence
    if unit.uevcb_eic in published:
        raise EpiasError("unpublished_data")
    # An empty receipt can resolve a previous provider fault without inventing hours.
    return Evidence([], answer.retrieved_at, answer.page_digests, unit=unit)


def acquire_final_batch(
    rows: list[tuple[OfficialRequest, FinalUnit]],
    provider: EpiasClient,
    token: UUID,
    clock: Clock,
    deadline: float,
    current: Callable[[], dict[str, FinalUnit]],
) -> set[int]:
    day = rows[0][0].target_date
    with transaction.atomic():
        attempts = [
            (
                _begin(
                    row,
                    token,
                    clock.now(),
                    target.unit.organization_id if target.dated_organization else None,
                    target.unit.uevcb_id,
                    row.purpose,
                ),
                target,
            )
            for row, target in rows
        ]
    counts = Counter(target.unit.uevcb_id for _, target in attempts)
    owners: dict[int, int | None] = {
        target.unit.uevcb_id: (target.unit.organization_id if target.dated_organization else None)
        for _, target in attempts
        if counts[target.unit.uevcb_id] == 1
    }
    try:
        answers = provider.final_kgup(owners, day, deadline=deadline) if owners else {}
    except EpiasError as failure:
        _pause_final_calls(attempts, failure, clock.now())
        raise
    accepted = set()
    with transaction.atomic():
        valid = current()
        published = set(
            OfficialEdition.objects.filter(
                contract_version=CONTRACT, target_date=day, uevcb_eic__in=valid
            ).values_list("uevcb_eic", flat=True)
        )
        for attempt, target in attempts:
            try:
                if valid.get(target.unit.uevcb_eic) != target:
                    raise _cancelled()
                evidence = _final_evidence(
                    answers.get(target.unit.uevcb_id), target, day, published
                )
            except EpiasError as invalid:
                _finish(attempt, clock.now(), None, invalid, standalone=False)
            else:
                if _finish(attempt, clock.now(), evidence, None, standalone=False):
                    accepted.add(attempt.request_id)
        if owners:
            OfficialRequest.objects.filter(
                contract_version=FINAL_CONTRACT, automatic_returns__gt=0
            ).update(automatic_returns=0)
    return accepted
