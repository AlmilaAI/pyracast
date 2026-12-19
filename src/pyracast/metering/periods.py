import hashlib
import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, cast

from django.db import transaction
from django.utils import timezone

from pyracast.accounts.authorization import lock_platform_operator
from pyracast.background.clock import Clock
from pyracast.background.failures import isolate
from pyracast.epias import (
    BASE_URL,
    READ_KEYS,
    RESPONSE_CHANGED_CODES,
    TIMEZONE,
    EpiasCall,
    EpiasCredentialsError,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    EpiasReading,
    SendEvent,
    SourceKind,
    canonical_decimal,
    response_changed,
)
from pyracast.metering.market_admission import finish_permit, refused_call
from pyracast.metering.models import (
    SHA256,
    EpiasCollectionJob,
    EpiasJobError,
    EpiasSnapshot,
    EpiasSourceKind,
    LookupOutcome,
    MarketAccount,
    MeterEdition,
    MeterEnergyUnit,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterSend,
    MeterWithdrawal,
    PlantCodeProposal,
    ProposalResolution,
)
from pyracast.metering.models import (
    MeterReceiptOutcome as Outcome,
)
from pyracast.metering.subscriptions import reconcile_withdrawn_edition_projections
from pyracast.plants.models import Plant
from pyracast.plants.preparation import request_preparation

logger = logging.getLogger(__name__)
HOUR = timedelta(hours=1)
INVALID_ANSWERS = (
    "invalid_epias_json",
    "unsafe_epias_response",
    "epias_response_identity_mismatch",
)
INTERRUPTIONS = ("market_request_cancelled", "epias_deadline_exceeded")
RECEIPT_CODES = frozenset(
    {
        *RESPONSE_CHANGED_CODES,
        *INVALID_ANSWERS,
        *INTERRUPTIONS,
        EpiasJobError.RETRY_WINDOW_EXPIRED,
        "epias_request_failed",
        "epias_response_too_large",
        "invalid_epias_ticket",
        "invalid_epias_period",
    }
)


def _directory_match(job: EpiasCollectionJob) -> datetime | None:
    link = job.connection
    matches = PlantCodeProposal.objects.filter(
        plant_id=job.plant_id,
        resolution=ProposalResolution.CONNECTED,
        connected_revision=job.connection_revision,
        outcome=LookupOutcome.MATCHED,
        eic=link.eic,
        provider_plant_id=link.provider_plant_id,
        looked_up_at__isnull=False,
    )
    if job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION:
        # A failed lookup also writes settlement_checked_at to schedule the next check.
        matches = matches.filter(settlement_plant_id=link.settlement_plant_id)
    return matches.order_by("-looked_up_at").values_list("looked_up_at", flat=True).first()


def bind_request(job: EpiasCollectionJob, now: datetime) -> MeterRequest:
    match = _directory_match(job)
    endpoint = (
        "injection-quantity"
        if job.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else "realtime-generation"
    )
    last = job.period_end_day or job.target_date
    return MeterRequest.objects.create(
        request_uuid=uuid.uuid4(),
        product=job.source_kind,
        market_zone=TIMEZONE.key,
        endpoint=f"{BASE_URL}/{endpoint}",
        provider_identifier=job.provider_plant["id"],
        wire_start_day=job.target_date,
        wire_end_day=last,
        period_start=datetime.combine(job.target_date, time.min, TIMEZONE).astimezone(UTC),
        period_end=datetime.combine(last + timedelta(days=1), time.min, TIMEZONE).astimezone(UTC),
        normalization_contract="hour-start-istanbul-v1",
        eic=job.connection.eic if match else "",
        directory_matched_at=match,
        requested_at=now,
    )


def record_send(request_id: int, sequence: int, event: SendEvent, now: datetime) -> None:
    with transaction.atomic(durable=True):
        MeterSend.objects.create(
            request_id=request_id,
            sequence=sequence,
            call_kind=event.call,
            page_number=event.page_number,
            page_size=event.page_size,
            started_at=now,
        )


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _reading(row: EpiasReading) -> dict[str, object]:
    return {
        "period_start": row.period_start.astimezone(TIMEZONE).isoformat(),
        "period_end": row.period_end.astimezone(TIMEZONE).isoformat(),
        "hour": row.hour,
        "total_mwh": canonical_decimal(row.total) if row.total is not None else None,
        "sun_mwh": canonical_decimal(row.sun) if row.sun is not None else None,
        "total_present": row.total_present,
        "sun_present": row.sun_present,
        "echoed_identifier": row.echoed_identifier,
    }


def _identity(request: MeterRequest) -> dict[str, Any]:
    return dict(
        provider=request.provider,
        product=request.product,
        market_zone=request.market_zone,
        provider_identifier=request.provider_identifier,
        period_start=request.period_start,
        period_end=request.period_end,
        normalization_contract=request.normalization_contract,
    )


def edition_content_sha256(request: MeterRequest, readings: list[dict[str, object]]) -> str:
    return _digest(
        {
            **_identity(request),
            "period_start": request.period_start.astimezone(UTC).isoformat(),
            "period_end": request.period_end.astimezone(UTC).isoformat(),
            "energy_unit": MeterEnergyUnit.MWH,
            "readings": readings,
        }
    )


def _coverage(request: MeterRequest, data: EpiasDay) -> dict[str, Any]:
    counts = Counter(
        row.timestamp.astimezone(TIMEZONE).date() for row in data.readings if row.total is not None
    )
    expected = (request.period_end - request.period_start) // HOUR
    reported = counts.total()
    days = {}
    for offset in range((request.wire_end_day - request.wire_start_day).days + 1):
        day = request.wire_start_day + timedelta(days=offset)
        start = datetime.combine(day, time.min, TIMEZONE).astimezone(UTC)
        end = datetime.combine(day + timedelta(days=1), time.min, TIMEZONE).astimezone(UTC)
        hours = (end - start) // HOUR
        days[str(day)] = dict(
            expected_hours=hours, reported_hours=counts[day], complete=counts[day] == hours
        )
    return dict(
        expected_hours=expected,
        reported_hours=reported,
        period_complete=reported == expected,
        day_completeness=days,
    )


def lost_coverage_edition_id(
    expected_hours: int,
    incoming_hours: Collection[datetime],
    prior_editions: Sequence[tuple[int, Sequence[datetime], Sequence[tuple[datetime, datetime]]]],
) -> int | None:
    incoming = {hour.astimezone(UTC) for hour in incoming_hours}
    if len(incoming) == expected_hours:
        return None
    for edition_id, supplied_hours, withdrawal_spans in prior_editions:
        for hour in supplied_hours:
            utc_hour = hour.astimezone(UTC)
            if utc_hour not in incoming and not any(
                start <= utc_hour < end for start, end in withdrawal_spans
            ):
                return edition_id
    return None


def _lost_hours(request: MeterRequest, data: EpiasDay, now: datetime) -> MeterEdition | None:
    expected = (request.period_end - request.period_start) // HOUR
    incoming = {row.period_start.astimezone(UTC) for row in data.readings if row.total is not None}
    if len(incoming) == expected:
        return None
    prior = list(
        MeterEdition.objects.filter(**_identity(request))
        .only("readings")
        .prefetch_related("withdrawals")
        .order_by("-pk")
    )
    prior_inputs = [
        (
            edition.pk,
            tuple(
                datetime.fromisoformat(row["period_start"]).astimezone(UTC)
                for row in edition.readings
                if row["total_mwh"] is not None
            ),
            tuple(
                (w.starts_at, w.ends_at) for w in edition.withdrawals.all() if w.effective_at <= now
            ),
        )
        for edition in prior
    ]
    lost_id = lost_coverage_edition_id(expected, incoming, prior_inputs)
    if lost_id is None:
        return None
    return next(edition for edition in prior if edition.pk == lost_id)


def _admit(receipt: MeterReceipt, data: EpiasDay) -> None:
    request = receipt.request
    readings = [_reading(row) for row in sorted(data.readings, key=lambda r: r.period_start)]
    keys = READ_KEYS[EpiasCall(request.product)]
    raw = [
        {k: item[k] for k in keys if k in item} for item in json.loads(data.raw_payload)["items"]
    ]
    digest = edition_content_sha256(request, readings)
    revision = data.supplied_revision
    key = f"supplied:{revision}" if revision else f"content:{digest}"
    editions = MeterEdition.objects.filter(**_identity(request), edition_key=key)
    prior = editions.only("content_sha256").first()
    receipt.supplied_revision = revision
    if prior and prior.content_sha256 != digest:
        receipt.outcome = Outcome.CONFLICT
        receipt.conflicting_edition = prior
        receipt.candidate_content_sha256 = digest
        receipt.candidate_readings = readings
        receipt.candidate_raw_items = raw
        receipt.quarantine_reason = "conflicting_supplied_revision"
        return
    lost = _lost_hours(request, data, receipt.recorded_at)
    if lost is not None:
        receipt.outcome = Outcome.DESTRUCTIVE
        receipt.conflicting_edition = lost
        receipt.candidate_content_sha256 = digest
        receipt.candidate_readings = readings
        receipt.candidate_raw_items = raw
        receipt.quarantine_reason = "destructive_coverage_drop"
        return
    if prior:
        receipt.edition = prior
        return
    receipt.edition = MeterEdition.objects.create(
        **_identity(request),
        wire_start_day=request.wire_start_day,
        wire_end_day=request.wire_end_day,
        edition_key=key,
        supplied_revision=revision,
        content_sha256=digest,
        readings=readings,
        raw_items=raw,
        first_acquired_at=data.collected_at,
        **_coverage(request, data),
    )


def _refusal(receipt: MeterReceipt, error: Exception) -> None:
    receipt.call_name, receipt.call_status = refused_call(error)
    receipt.outcome = Outcome.TRANSPORT
    receipt.retryable = True
    if isinstance(error, EpiasError):
        code = error.args[0]
        receipt.error_code = code if code in RECEIPT_CODES else ""
        receipt.retryable = error.retryable
        receipt.http_status = error.http_status
        receipt.retry_after_seconds = error.retry_after_seconds
        if isinstance(error, EpiasCredentialsError):
            receipt.outcome = Outcome.CREDENTIALS
            receipt.error_code = (
                EpiasJobError.CREDENTIALS_MISSING
                if code == EpiasJobError.CREDENTIALS_MISSING
                else EpiasJobError.CREDENTIALS_REJECTED
            )
        elif error.http_status == 429:
            receipt.outcome = Outcome.RATE_LIMITED
        elif response_changed(error) or code in INVALID_ANSWERS:
            receipt.outcome = Outcome.INVALID
        elif error.pages or code in INTERRUPTIONS:
            receipt.outcome = Outcome.INTERRUPTED


def store_answer(
    request_id: int, token: uuid.UUID, now: datetime, answer: EpiasDay | Exception
) -> MeterReceipt:
    clock = Clock(now)
    with transaction.atomic(durable=True):
        # The same singleton serializes admissions even when the original permit has expired.
        MarketAccount.objects.select_for_update().get(pk=1)
        request = MeterRequest.objects.select_for_update().get(pk=request_id)
        existing = MeterReceipt.objects.filter(request=request).first()
        if existing:
            return existing
        pages = (
            [asdict(page) for page in answer.pages]
            if isinstance(answer, EpiasDay | EpiasError)
            else []
        )
        receipt = MeterReceipt(
            request=request,
            outcome=Outcome.ADMITTED,
            acquired_at=answer.collected_at if isinstance(answer, EpiasDay) else now,
            recorded_at=clock.now(),
            pages=pages,
            page_count=len(pages),
            pages_sha256=_digest(pages),
            total_bytes=sum(p["body_bytes"] for p in pages),
            received_item_count=sum(p["item_count"] for p in pages),
        )
        if isinstance(answer, EpiasDay):
            receipt.http_status = 200
            _admit(receipt, answer)
        else:
            _refusal(receipt, answer)
        receipt.save()
        finish_permit(token, receipt.recorded_at, answer if isinstance(answer, Exception) else None)
        if receipt.edition_id is not None:
            transaction.on_commit(
                partial(publish_meter_edition, receipt.edition_id, receipt.pk), robust=True
            )
        return receipt


def publish_meter_edition(
    edition_id: int, receipt_id: int, now: datetime | None = None
) -> MeterPublication:
    with transaction.atomic(durable=True):
        return MeterPublication.objects.get_or_create(
            edition_id=edition_id,
            defaults={"receipt_id": receipt_id, "available_at": now or timezone.now()},
        )[0]


def reconcile_pending_meter_publications(now: datetime) -> int:
    pending = (
        MeterReceipt.objects.filter(edition__isnull=False, edition__publication__isnull=True)
        .order_by("edition_id", "pk")
        .distinct("edition_id")
    )
    published = 0

    def publish(row: tuple[int, int]) -> None:
        nonlocal published
        publish_meter_edition(row[0], row[1], now)
        published += 1

    isolate(
        pending.values_list("edition_id", "pk"),
        publish,
        logger=logger,
        event="meter_publication_failed",
        name=lambda row: str(row[0]),
        back_off=lambda _: None,
    )
    return published


def period_data(receipt: MeterReceipt, plant: EpiasPlant) -> EpiasDay:
    request = receipt.request
    edition = receipt.edition
    rows = edition.readings if edition else receipt.candidate_readings
    if rows is None:
        raise ValueError("Receipt has no period data")
    items = edition.raw_items if edition else receipt.candidate_raw_items
    readings = tuple(
        EpiasReading(
            datetime.fromisoformat(row["period_start"]).astimezone(TIMEZONE),
            row["hour"],
            Decimal(row["total_mwh"]) if row["total_mwh"] is not None else None,
            Decimal(row["sun_mwh"]) if row["sun_mwh"] is not None else None,
            row["total_present"],
            row["sun_present"],
            row["echoed_identifier"],
        )
        for row in rows
    )
    return EpiasDay(
        plant,
        request.wire_start_day,
        readings,
        receipt.acquired_at,
        json.dumps({"items": items}),
        request.endpoint,
        cast(SourceKind, request.product),
        request.wire_end_day if request.product == EpiasSourceKind.SETTLEMENT_INJECTION else None,
        supplied_revision=receipt.supplied_revision,
    )


def withdraw_meter_edition(
    operator_id: int,
    *,
    edition_id: int,
    expected_content_sha256: str,
    starts_at: datetime,
    ends_at: datetime,
    notice_reference: str,
    notice_sha256: str,
    reason: str,
    now: datetime | None = None,
) -> MeterWithdrawal:
    if (
        any(
            timezone.is_naive(t) or t.astimezone(UTC).minute or t.second or t.microsecond
            for t in (starts_at, ends_at)
        )
        or starts_at >= ends_at
        or not re.fullmatch(SHA256, notice_sha256)
        or not re.fullmatch(SHA256, expected_content_sha256)
        or not 0 < len(notice_reference.strip()) <= 256
        or not 0 < len(reason.strip()) <= 512
    ):
        raise ValueError(
            "Provide a notice, reason, digests and a whole-hour interval with offsets."
        )
    with transaction.atomic(durable=True):
        actor = lock_platform_operator(operator_id)
        if actor is None:
            raise PermissionError("An active platform administrator is required.")
        edition = (
            MeterEdition.objects.select_for_update()
            .filter(pk=edition_id, content_sha256=expected_content_sha256)
            .first()
        )
        if not edition or starts_at < edition.period_start or ends_at > edition.period_end:
            raise ValueError("Edition, digest or interval does not match.")
        moment = now or timezone.now()
        notice, created = MeterWithdrawal.objects.get_or_create(
            edition=edition,
            starts_at=starts_at,
            ends_at=ends_at,
            notice_reference=notice_reference.strip(),
            notice_sha256=notice_sha256,
            defaults={"reason": reason.strip(), "effective_at": moment, "recorded_by": actor},
        )
        if created:
            affected = EpiasSnapshot.objects.filter(meter_publication__edition=edition).values(
                "connection__plant_id"
            )
            plants = (
                Plant.objects.active()
                .select_for_update(of=("self",))
                .filter(pk__in=affected, current_configuration__isnull=False)
                .order_by("pk")
            )
            request_preparation(list(plants.values_list("pk", flat=True)), moment)
            transaction.on_commit(
                partial(reconcile_withdrawn_edition_projections, edition.pk, moment),
                robust=True,
            )
        return notice
