import hashlib
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.db import connection, transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.clock import Clock
from pyracast.background.deadlines import ACTORS, LAST_REQUEST_START
from pyracast.background.failures import log_failure, log_retry, log_yield
from pyracast.eic import is_eic
from pyracast.epias import (
    EpiasClient,
    EpiasCredentialsError,
    EpiasError,
    EpiasPlant,
    response_changed,
)
from pyracast.metering import market_admission
from pyracast.metering.client import get_epias_client
from pyracast.metering.directory_models import (
    OPEN_REFRESH,
    DirectoryContent,
    DirectoryEdition,
    DirectoryEntry,
    DirectoryHead,
    DirectoryNameNotice,
    DirectoryRefresh,
    DirectoryRefreshStatus,
    DirectoryScope,
)
from pyracast.metering.eic_directory import directory_match_key
from pyracast.metering.market_calls import EpiasJobError
from pyracast.metering.market_priority import DIRECTORY, ExtraLiveDue, due_directory_refreshes

POSITIVE_TTL = timedelta(hours=6)
NEGATIVE_RECHECK = timedelta(minutes=5)
FAILED_REFRESH_COOLDOWN = timedelta(hours=1)
RETRY_MINIMUM = timedelta(minutes=5)
MAX_ATTEMPTS = 5
# EPİAŞ lists thousands of plants; more than this many gone at once can be an incomplete answer.
ORDINARY_LOSS = 20
logger = logging.getLogger(__name__)
INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def edition_is_fresh_for_positive(edition: DirectoryEdition | None, now: datetime) -> bool:
    return edition is not None and now - edition.acquired_at < POSITIVE_TTL


def edition_proves_absence(
    edition: DirectoryEdition, now: datetime, requested_at: datetime
) -> bool:
    return edition.acquired_at >= requested_at and edition_is_fresh_for_positive(edition, now)


def negative_recheck_allowed(edition: DirectoryEdition | None, now: datetime) -> bool:
    return edition is None or now - edition.acquired_at >= NEGATIVE_RECHECK


def lock_directory_heads_for_share() -> dict[DirectoryScope, DirectoryEdition]:
    # The ORM offers only exclusive row locks. Readers can hold both shared locks together.
    sql = "SELECT scope, current_edition_id FROM metering_directoryhead ORDER BY scope FOR SHARE"
    with connection.cursor() as cursor:
        cursor.execute(sql)
        heads = cursor.fetchall()
        if len(heads) < len(DirectoryScope):
            DirectoryHead.objects.bulk_create(
                [DirectoryHead(scope=scope) for scope in DirectoryScope], ignore_conflicts=True
            )
            cursor.execute(sql)
            heads = cursor.fetchall()
    editions = DirectoryEdition.objects.in_bulk([pk for _, pk in heads if pk is not None])
    return {DirectoryScope(scope): editions[pk] for scope, pk in heads if pk is not None}


def entries(edition: DirectoryEdition, eic: str) -> tuple[EpiasPlant, ...]:
    rows = DirectoryEntry.objects.filter(content_id=edition.content_id, match_eic=eic).order_by(
        "provider_plant_id"
    )
    return tuple(
        EpiasPlant(row.provider_plant_id, row.eic, row.name, row.short_name) for row in rows
    )


@transaction.atomic
def request_directory_refresh(
    scopes: Iterable[DirectoryScope],
    now: datetime,
    *,
    observed: dict[DirectoryScope, DirectoryEdition] | None = None,
    available_at: datetime | None = None,
) -> None:
    ready_at = now if available_at is None else available_at
    current = lock_directory_heads_for_share() if observed is not None else {}
    for scope in sorted(set(scopes)):
        if observed is not None and current.get(scope) != observed.get(scope):
            continue
        refreshes = DirectoryRefresh.objects.filter(scope=scope)
        if refreshes.filter(
            status=DirectoryRefreshStatus.FAILED, finished_at__gt=now - FAILED_REFRESH_COOLDOWN
        ).exists():
            continue
        refresh, created = refreshes.filter(status__in=OPEN_REFRESH).get_or_create(
            scope=scope, defaults={"requested_at": now, "available_at": ready_at}
        )
        if (
            not created
            and refresh.status == DirectoryRefreshStatus.PENDING
            and refresh.attempts == 0
            and ready_at < refresh.available_at
        ):
            refresh.available_at = ready_at
            refresh.save(update_fields=("available_at",))


@dataclass(frozen=True)
class Download:
    acquired_at: datetime
    plants: tuple[EpiasPlant, ...]
    digest: str
    keyed_count: int


def _validated(plants: tuple[EpiasPlant, ...], acquired_at: datetime) -> Download:
    if not plants:
        raise EpiasError(EpiasJobError.PARTIAL_DATA)
    ordered = tuple(sorted(plants, key=lambda plant: plant.id))
    keyed = 0
    for plant in ordered:
        eic = plant.eic or ""
        if (
            len(eic) > 100
            or len(plant.name) > 300
            or len(plant.short_name) > 300
            or any(INVALID_TEXT.search(value) for value in (eic, plant.name, plant.short_name))
        ):
            raise EpiasError("invalid_epias_schema", received=True)
        keyed += is_eic(directory_match_key(eic))
    if not keyed:
        raise EpiasError("invalid_epias_schema", received=True)
    canonical = json.dumps(
        [(row.id, row.eic or "", row.name, row.short_name) for row in ordered],
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return Download(acquired_at, ordered, hashlib.sha256(canonical.encode()).hexdigest(), keyed)


def _named(row: EpiasPlant, *names: str) -> str:
    """The first name that is not blank; the table takes no row without one."""
    return next((name for name in names if name.strip()), str(row.id))


def _store_content(scope: str, download: Download) -> DirectoryContent:
    content, created = DirectoryContent.objects.get_or_create(
        scope=scope,
        content_sha256=download.digest,
        defaults={
            "entry_count": len(download.plants),
            "keyed_entry_count": download.keyed_count,
        },
    )
    if created:
        DirectoryEntry.objects.bulk_create(
            [
                DirectoryEntry(
                    scope=scope,
                    content=content,
                    provider_plant_id=row.id,
                    eic=row.eic or "",
                    match_eic=directory_match_key(row.eic),
                    name=row.name
                    if scope == DirectoryScope.REALTIME
                    else _named(row, row.name, row.short_name),
                    short_name=_named(row, row.short_name, row.name),
                )
                for row in download.plants
            ],
            batch_size=2000,
        )
    return content


def _publish(head: DirectoryHead, download: Download) -> DirectoryEdition:
    previous = head.current_edition
    content = _store_content(head.scope, download)
    now = max(timezone.now(), download.acquired_at)
    edition = DirectoryEdition.objects.create(
        scope=head.scope,
        content=content,
        previous_edition=previous,
        acquired_at=download.acquired_at,
        published_at=now,
        content_changed=previous is None or previous.content_id != content.pk,
    )
    if previous and edition.content_changed:
        names = dict(
            DirectoryEntry.objects.filter(content_id=previous.content_id).values_list(
                "provider_plant_id", "name"
            )
        )
        DirectoryNameNotice.objects.bulk_create(
            [
                DirectoryNameNotice(
                    scope=head.scope,
                    edition=edition,
                    previous_edition=previous,
                    provider_plant_id=row.id,
                    eic=row.eic or "",
                    previous_name=names[row.id],
                    new_name=row.name,
                    recorded_at=now,
                )
                for row in download.plants
                if (
                    row.id in names
                    and names[row.id] != row.name
                    # A settlement plant without a name was stored under one of these.
                    and names[row.id] not in (row.short_name, str(row.id))
                    and names[row.id].strip()
                    and row.name.strip()
                )
            ],
            batch_size=2000,
        )
    head.current_edition = edition
    head.updated_at = now
    head.save(update_fields=("current_edition", "updated_at"))
    return edition


@dataclass(frozen=True)
class Claim:
    refresh_id: int
    scope: DirectoryScope
    token: UUID


@dataclass(frozen=True, slots=True)
class _FinishResult:
    succeeded: bool
    deferred: bool = False
    error: Exception | None = None


def _claim(
    refresh_id: int,
    clock: Clock,
    *,
    require_reservation: bool,
    extra_live_due: ExtraLiveDue | None = None,
) -> Claim | None:
    now = clock.entered
    skipped = market_admission.probe_reserved(
        DIRECTORY, refresh_id, now, extra_live_due=extra_live_due
    )
    with transaction.atomic():
        if not market_admission.may_claim(
            DIRECTORY,
            refresh_id,
            now,
            require_reservation=require_reservation,
            extra_live_due=extra_live_due,
            skipped=skipped,
        ):
            return None
        refresh = due_directory_refreshes(now).select_for_update().filter(pk=refresh_id).first()
        if refresh is None:
            return None
        if refresh.attempts >= MAX_ATTEMPTS:
            refresh.status = DirectoryRefreshStatus.FAILED
            refresh.last_error = EpiasJobError.ATTEMPTS_EXHAUSTED
            refresh.lease_token = refresh.lease_expires_at = None
            refresh.finished_at = now
            refresh.save()
            return None
        token = uuid4()
        refresh.attempts += 1
        refresh.lease_token = token
        refresh.lease_expires_at = now + ACTORS[DIRECTORY].lease
        refresh.status = DirectoryRefreshStatus.RUNNING
        refresh.save()
        market_admission.grant(DIRECTORY, refresh_id, token, refresh.lease_expires_at)
        return Claim(refresh_id, DirectoryScope(refresh.scope), token)


def _refused(refresh: DirectoryRefresh, error: Exception, now: datetime) -> None:
    refresh.last_call, refresh.last_call_status = market_admission.refused_call(error)
    if isinstance(error, EpiasCredentialsError):
        refresh.last_error = EpiasJobError(str(error))
    elif response_changed(error):
        refresh.last_error = EpiasJobError.RESPONSE_CHANGED
    elif isinstance(error, EpiasError) and str(error) == EpiasJobError.PARTIAL_DATA:
        refresh.last_error = EpiasJobError.PARTIAL_DATA
    else:
        refresh.last_error = EpiasJobError.PROVIDER_FAILURE
    if (
        isinstance(error, EpiasError)
        and error.retryable
        and not response_changed(error)
        and refresh.attempts < MAX_ATTEMPTS
    ):
        pause, _ = market_admission.provider_cooldown(now, error)
        refresh.status = DirectoryRefreshStatus.PENDING
        refresh.available_at = market_admission.job_retry_at(
            now, refresh.attempts, pause, minimum=RETRY_MINIMUM
        )
    else:
        refresh.status = DirectoryRefreshStatus.FAILED
        refresh.finished_at = now


def _log_directory_failure(scope: DirectoryScope, error: Exception, *, deferred: bool) -> None:
    if deferred:
        if isinstance(error, EpiasError) and str(error) == "market_account_unavailable":
            log_yield(logger, "market_directory_refresh_failed", error, scope=scope)
        else:
            log_retry(logger, "market_directory_refresh_failed", error, scope=scope)
    else:
        log_failure(logger, "market_directory_refresh_failed", error, scope=scope)


@transaction.atomic
def _finish(claim: Claim, clock: Clock, result: Download | Exception) -> _FinishResult:
    if not market_admission.owns_permit(claim.token, clock.now(), lock=True):
        return _FinishResult(False, error=result if isinstance(result, Exception) else None)
    if isinstance(result, Download):
        head, _ = DirectoryHead.objects.select_for_update().get_or_create(scope=claim.scope)
        previous = head.current_edition
        if previous is not None:
            lost = previous.content.keyed_entry_count - result.keyed_count
            if lost > max(ORDINARY_LOSS, result.keyed_count):
                result = EpiasError(EpiasJobError.PARTIAL_DATA)
    refresh = (
        DirectoryRefresh.objects.select_for_update()
        .filter(
            pk=claim.refresh_id,
            scope=claim.scope,
            status=DirectoryRefreshStatus.RUNNING,
            lease_token=claim.token,
        )
        .first()
    )
    now = timezone.now()
    if (
        refresh is None
        or refresh.lease_expires_at is None
        or refresh.lease_expires_at <= max(now, clock.now())
    ):
        transaction.set_rollback(True)
        return _FinishResult(False, error=result if isinstance(result, Exception) else None)
    if isinstance(result, Download):
        refresh.published_edition = _publish(head, result)
        refresh.finished_at = refresh.published_edition.published_at
        refresh.status = DirectoryRefreshStatus.SUCCEEDED
        refresh.last_error = refresh.last_call = refresh.last_call_status = ""
    else:
        _refused(refresh, result, now)
    refresh.lease_token = refresh.lease_expires_at = None
    refresh.save()
    persisted = market_admission.finish_permit(
        claim.token,
        max(clock.now(), timezone.now()),
        result if isinstance(result, Exception) else None,
    )
    if not persisted:
        transaction.set_rollback(True)
    return _FinishResult(
        succeeded=persisted and isinstance(result, Download),
        deferred=persisted
        and isinstance(result, Exception)
        and refresh.status == DirectoryRefreshStatus.PENDING,
        error=result if isinstance(result, Exception) else None,
    )


def run_market_directory_refresh(
    refresh_id: int,
    *,
    now: datetime | None = None,
    client: EpiasClient | None = None,
    require_reservation: bool = False,
    extra_live_due: ExtraLiveDue | None = None,
) -> bool:
    clock = Clock(now or timezone.now())
    claim = claim_unless_contended(
        DIRECTORY,
        refresh_id,
        lambda: _claim(
            refresh_id,
            clock,
            require_reservation=require_reservation,
            extra_live_due=extra_live_due,
        ),
    )
    if claim is None:
        return False

    def current() -> bool:
        return DirectoryRefresh.objects.filter(
            pk=refresh_id, lease_token=claim.token, lease_expires_at__gt=clock.now()
        ).exists()

    try:
        with market_admission.request_scope(claim.token, clock, current):
            provider = client or get_epias_client()
            read = (
                provider.list_plants
                if claim.scope == DirectoryScope.REALTIME
                else provider.list_settlement_plants
            )
            acquired_at = timezone.now()
            download = _validated(
                read(deadline=clock.started + LAST_REQUEST_START.total_seconds()),
                acquired_at,
            )
    except Exception as error:
        outcome = _finish(claim, clock, error)
        _log_directory_failure(claim.scope, error, deferred=outcome.deferred)
        if not isinstance(error, EpiasError):
            raise
        return False
    outcome = _finish(claim, clock, download)
    if outcome.error is not None:
        _log_directory_failure(claim.scope, outcome.error, deferred=outcome.deferred)
    return outcome.succeeded


def deliver_market_directory(
    refresh_id: int, *, extra_live_due: ExtraLiveDue | None = None
) -> None:
    run_market_directory_refresh(
        refresh_id, require_reservation=True, extra_live_due=extra_live_due
    )
