from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Self

from django.db import transaction
from django.db.models import F, Max, Q, QuerySet

from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import PROVIDER_JOB
from pyracast.collection_window import NIGHT_RETRY_DELAY, next_attempt_start
from pyracast.epias import TIMEZONE
from pyracast.metering.collection_models import (
    ANSWERED,
    OPEN,
    CallKind,
    CheckReason,
    CollectionState,
    Coverage,
    EpiasSourceKind,
    Fault,
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterRequirement,
    MeterTransmission,
    Outcome,
    RequirementState,
)
from pyracast.metering.market_calendar import (
    REPAIR_NIGHTS,
    REPAIRS_PER_NIGHT,
    ROLLING_DAYS,
    ROLLING_MONTHS,
    horizon,
    istanbul_nightly_window,
)
from pyracast.metering.models import (
    MeterReceipt,
    MeterReceiptOutcome,
    MeterWithdrawal,
)


def open_meter_incidents() -> QuerySet[MeterIncident]:
    return MeterIncident.objects.filter(resolved_at__isnull=True)


def admitted_requirement(prefix: str = "") -> Q:
    return (
        Q(**{f"{prefix}status__in": ANSWERED})
        & (
            Q(**{f"{prefix}receipt__isnull": True})
            | Q(**{f"{prefix}receipt__outcome": MeterReceiptOutcome.ADMITTED})
        )
        & ~(
            Q(**{f"{prefix}receipt__isnull": True})
            & Q(**{f"{prefix}period__coverage_state": Coverage.CONFLICT})
            & ~Q(**{f"{prefix}status": RequirementState.COMPLETE})
        )
    )


def _covers_full_period(
    period_start: datetime,
    period_end: datetime,
    spans: Iterable[tuple[datetime, datetime]],
) -> bool:
    covered_until = period_start
    for start, end in sorted(spans):
        if start > covered_until:
            return False
        if end > covered_until:
            covered_until = end
        if covered_until >= period_end:
            return True
    return False


@dataclass(frozen=True, slots=True)
class FeedIdentity:
    provider: str
    product: str
    market_zone: str
    provider_identifier: int
    normalization_contract: str

    @classmethod
    def for_feed(cls, feed: MeterCollection) -> Self:
        return cls(
            provider=feed.provider,
            product=feed.source_kind,
            market_zone=feed.timezone_name,
            provider_identifier=feed.provider_plant_id,
            normalization_contract=feed.contract_version,
        )

    def collection_q(self, prefix: str = "") -> Q:
        return Q(
            **{
                f"{prefix}provider": self.provider,
                f"{prefix}source_kind": self.product,
                f"{prefix}timezone_name": self.market_zone,
                f"{prefix}provider_plant_id": self.provider_identifier,
                f"{prefix}contract_version": self.normalization_contract,
            }
        )


def effective_feed_withdrawals(
    now: datetime,
    feed: MeterCollection | None = None,
) -> QuerySet[MeterWithdrawal]:
    rows = MeterWithdrawal.objects.filter(effective_at__lte=now)
    if feed is None:
        return rows
    identity = FeedIdentity.for_feed(feed)
    return rows.filter(
        edition__provider=identity.provider,
        edition__product=identity.product,
        edition__market_zone=identity.market_zone,
        edition__provider_identifier=identity.provider_identifier,
        edition__normalization_contract=identity.normalization_contract,
    )


def fully_withdrawn_from_rows(
    rows: Iterable[tuple[int, datetime, datetime, datetime, datetime]],
) -> set[int]:
    bounds: dict[int, tuple[datetime, datetime]] = {}
    spans: dict[int, list[tuple[datetime, datetime]]] = defaultdict(list)
    for edition_id, period_start, period_end, starts_at, ends_at in rows:
        bounds[edition_id] = (period_start, period_end)
        spans[edition_id].append((starts_at, ends_at))
    return {
        edition_id
        for edition_id, (period_start, period_end) in bounds.items()
        if _covers_full_period(period_start, period_end, spans[edition_id])
    }


def withdrawn_periods_by_feed(
    rows: Iterable[tuple[FeedIdentity, date, date]],
) -> dict[FeedIdentity, frozenset[tuple[date, date]]]:
    grouped: dict[FeedIdentity, set[tuple[date, date]]] = defaultdict(set)
    for identity, start_day, end_day in rows:
        grouped[identity].add((start_day, end_day))
    return {identity: frozenset(periods) for identity, periods in grouped.items()}


def supersedes_generation(
    candidate_generation: int,
    current_generation: int,
    *,
    admitted: bool,
    fully_withdrawn: bool,
) -> bool:
    return admitted and not fully_withdrawn and candidate_generation > current_generation


def fully_withdrawn_editions(now: datetime, edition_ids: Collection[int]) -> set[int]:
    if not edition_ids:
        return set()
    rows = (
        effective_feed_withdrawals(now)
        .filter(edition_id__in=edition_ids)
        .values_list(
            "edition_id",
            "edition__period_start",
            "edition__period_end",
            "starts_at",
            "ends_at",
        )
    )
    return fully_withdrawn_from_rows(rows)


def fully_withdrawn_editions_for_feed(feed: MeterCollection, now: datetime) -> set[int]:
    rows = effective_feed_withdrawals(now, feed).values_list(
        "edition_id",
        "edition__period_start",
        "edition__period_end",
        "starts_at",
        "ends_at",
    )
    return fully_withdrawn_from_rows(rows)


def record_fault(
    period: MeterPeriod, fault: Fault, now: datetime, cause: MeterTransmission
) -> None:
    open_meter_incidents().get_or_create(
        collection_id=period.collection_id,
        period=period,
        fault_kind=fault,
        required_edition=period.collection.public_scope_key,
        defaults={"opened_at": now, "causal_transmission": cause},
    )


def account_repair(req: MeterRequirement, now: datetime) -> None:
    period = req.period
    night = req.scheduled_for.astimezone(TIMEZONE).date()
    if (
        req.reason != CheckReason.REPAIR
        or period.coverage_state == Coverage.COMPLETE
        or period.last_repair_night == night
        or period.repair_exhausted_at is not None
        or period.repair_nights_used >= REPAIR_NIGHTS
    ):
        return
    qualifying = MeterTransmission.objects.filter(
        requirement=req,
        call_kind=CallKind.PAGE,
        armed_at__isnull=False,
    ).exclude(outcome_code__in=(Outcome.RATE_LIMITED, Outcome.MISSING, Outcome.REJECTED))
    cause = qualifying.order_by("-pk").first()
    if cause is None:
        return
    period.last_repair_night = night
    period.repair_nights_used += 1
    if period.repair_nights_used == REPAIR_NIGHTS:
        period.repair_exhausted_at = now
        if period.coverage_state in (Coverage.UNKNOWN, Coverage.WITHDRAWN):
            record_fault(period, Fault.EXHAUSTED, now, cause)
    period.save(update_fields=("last_repair_night", "repair_nights_used", "repair_exhausted_at"))


def checks_yesterday(req: MeterRequirement) -> bool:
    return (
        req.period.collection.source_kind == EpiasSourceKind.REALTIME_GENERATION
        and req.period.period_start
        == req.scheduled_for.astimezone(TIMEZONE).date() - timedelta(days=1)
    )


def publication_check(req: MeterRequirement, now: datetime) -> None:
    if req.period.collection.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION or req.reason in (
        CheckReason.INCIDENT,
        CheckReason.REPAIR,
    ):
        return
    end = req.retry_until
    seq = req.publication_checks + 1
    if end is not None:
        if not checks_yesterday(req) and PROVIDER_JOB.exhausted(seq):
            return
        at = next_attempt_start(now, now + NIGHT_RETRY_DELAY, end, LEASE)
        if at >= end:
            return
    elif seq <= 3:
        at = now + NIGHT_RETRY_DELAY * 2 ** (seq - 1)
    else:
        return
    key = req.check_key.split(":recheck:")[0]
    MeterRequirement.objects.create(
        period=req.period,
        check_key=f"{key}:recheck:{seq}",
        reason=CheckReason.PUBLICATION,
        scheduled_for=req.scheduled_for,
        available_at=at,
        retry_until=end,
        background=req.background,
        publication_checks=seq,
    )


def _periods(feed: MeterCollection, today: date) -> list[MeterPeriod]:
    slots = horizon(today, settlement=feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION)
    rows = MeterPeriod.objects.filter(
        collection=feed, period_start__range=(slots[-1][0], slots[0][0])
    )
    known = {(p.period_start, p.period_end): p for p in rows.select_for_update().order_by("pk")}
    missing = [
        MeterPeriod(collection=feed, period_start=start, period_end=end)
        for start, end in slots
        if (start, end) not in known
    ]
    for period in MeterPeriod.objects.bulk_create(missing):
        known[period.period_start, period.period_end] = period
    return [known[slot] for slot in slots]


def _hydrate_held_publications(feed: MeterCollection, now: datetime) -> None:
    settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
    excluded = fully_withdrawn_editions_for_feed(feed, now)
    query = MeterReceipt.objects.filter(
        outcome=MeterReceiptOutcome.ADMITTED,
        edition_id__isnull=False,
        edition__provider=feed.provider,
        edition__product=feed.source_kind,
        edition__market_zone=feed.timezone_name,
        edition__provider_identifier=feed.provider_plant_id,
        edition__normalization_contract=feed.contract_version,
        edition__publication__available_at__lte=now,
        recorded_at__lte=now,
        request__eic=feed.eic,
    )
    if excluded:
        query = query.exclude(edition_id__in=excluded)
    if not settlement:
        query = query.filter(edition__wire_end_day=F("edition__wire_start_day"))
    query = query.order_by(
        "edition__wire_start_day",
        "edition__wire_end_day",
        "-acquired_at",
        "-recorded_at",
        "-pk",
    ).distinct("edition__wire_start_day", "edition__wire_end_day")
    held: dict[tuple[date, date], tuple[int, bool, int, int, datetime]] = {}
    for (
        receipt_id,
        start_day,
        end_day,
        complete,
        expected_hours,
        reported_hours,
        recorded_at,
        published_at,
    ) in query.values_list(
        "pk",
        "edition__wire_start_day",
        "edition__wire_end_day",
        "edition__period_complete",
        "edition__expected_hours",
        "edition__reported_hours",
        "recorded_at",
        "edition__publication__available_at",
    ).iterator(chunk_size=500):
        checked_at = max(recorded_at, published_at)
        held[(start_day, end_day)] = (
            receipt_id,
            complete,
            expected_hours,
            reported_hours,
            checked_at,
        )
    if not held:
        return
    MeterPeriod.objects.bulk_create(
        [
            MeterPeriod(
                collection=feed,
                period_start=slot[0],
                period_end=slot[1],
                coverage_state=(
                    Coverage.COMPLETE
                    if complete
                    else (Coverage.EMPTY if reported_hours == 0 else Coverage.PARTIAL)
                ),
                missing_hours=max(0, expected_hours - reported_hours),
                latest_receipt_id=receipt_id,
                latest_complete_at=checked_at if complete else None,
                latest_checked_at=checked_at,
            )
            for slot in sorted(held, reverse=True)
            for receipt_id, complete, expected_hours, reported_hours, checked_at in (held[slot],)
        ],
        batch_size=500,
        ignore_conflicts=True,
    )


@transaction.atomic
def seed_collection(feed: MeterCollection, now: datetime, *, reopen: bool = False) -> None:
    if not reopen:
        _hydrate_held_publications(feed, now)
    today = now.astimezone(TIMEZONE).date()
    periods = _periods(feed, today)
    window = istanbul_nightly_window(now)
    busy = set(
        MeterRequirement.objects.filter(period__in=periods, status__in=OPEN).values_list(
            "period_id", flat=True
        )
    )
    pending = []
    for period in periods:
        if (
            period.pk in busy
            or period.coverage_state != Coverage.UNKNOWN
            or period.repair_nights_used
        ):
            continue
        urgent = (
            window is not None
            and feed.source_kind == EpiasSourceKind.REALTIME_GENERATION
            and period == periods[0]
        )
        pending.append(
            MeterRequirement(
                period=period,
                check_key=f"reopen:{feed.state_version}" if reopen else "initial",
                reason=CheckReason.REOPEN if reopen else CheckReason.INITIAL,
                background=not urgent,
                scheduled_for=now,
                available_at=now,
                retry_until=window[1] if window and urgent else None,
            )
        )
    MeterRequirement.objects.bulk_create(pending)
    if reopen and window:
        _resume_publication_checks(feed, now, window[1])
        schedule_night(feed.pk, now)


def _resume_publication_checks(feed: MeterCollection, now: datetime, end: datetime) -> None:
    # Only the latest check can still be owed. Preserve its wait and both retry budgets.
    latest = (
        MeterRequirement.objects.filter(
            period__collection=feed, reason=CheckReason.PUBLICATION, retry_until=end
        )
        .exclude(period__coverage_state=Coverage.COMPLETE)
        .order_by("period_id", "-pk")
        .distinct("period_id")
    )
    MeterRequirement.objects.bulk_create(
        [
            MeterRequirement(
                period_id=prior.period_id,
                reason=CheckReason.PUBLICATION,
                check_key=f"reopen:{feed.state_version}:recheck:{prior.publication_checks}",
                scheduled_for=prior.scheduled_for,
                available_at=max(prior.available_at, now),
                retry_until=end,
                provider_pause_until=prior.provider_pause_until,
                publication_checks=prior.publication_checks,
                attempts=prior.attempts,
            )
            for prior in latest
            if prior.status == RequirementState.SUPERSEDED
        ]
    )


def reopen_collection(feed: MeterCollection, now: datetime) -> None:
    feed.status = CollectionState.ACTIVE
    feed.stopped_at = None
    feed.stopped_reason = ""
    feed.state_version += 1
    feed.save()
    seed_collection(feed, now, reopen=True)


def _mark_withdrawn_periods(periods: list[MeterPeriod], now: datetime) -> None:
    receipt_ids = [p.latest_receipt_id for p in periods if p.latest_receipt_id is not None]
    if not receipt_ids:
        return
    edition_by_receipt = dict(
        MeterReceipt.objects.filter(pk__in=receipt_ids, edition_id__isnull=False).values_list(
            "pk", "edition_id"
        )
    )
    withdrawn_at = dict(
        MeterWithdrawal.objects.filter(
            edition_id__in=edition_by_receipt.values(), effective_at__lte=now
        )
        .values("edition_id")
        .annotate(latest=Max("effective_at"))
        .values_list("edition_id", "latest")
    )
    for period in periods:
        edition_id = edition_by_receipt.get(period.latest_receipt_id or 0)
        effective = withdrawn_at.get(edition_id) if edition_id else None
        if (
            effective is not None
            and period.coverage_state == Coverage.COMPLETE
            and (period.latest_checked_at is None or period.latest_checked_at < effective)
        ):
            period.coverage_state = Coverage.WITHDRAWN
            period.repair_exhausted_at = None
            if period.repair_nights_used >= REPAIR_NIGHTS:
                period.repair_nights_used = 0
            period.save(
                update_fields=("coverage_state", "repair_exhausted_at", "repair_nights_used")
            )


@transaction.atomic
def schedule_night(collection_id: int, now: datetime) -> list[int]:
    window = istanbul_nightly_window(now)
    if not window:
        return []
    feed = MeterCollection.objects.select_for_update().get(pk=collection_id)
    if feed.status != CollectionState.ACTIVE:
        return []
    start, end = window
    today = now.astimezone(TIMEZONE).date()
    periods = _periods(feed, today)
    _mark_withdrawn_periods(periods, now)
    settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
    rolling = (3 if today.weekday() == 0 else 2) if settlement else ROLLING_DAYS
    jobs = MeterRequirement.objects.filter(period__in=periods)
    # A cold urgent check already has the nightly deadline, and a compatible acquisition
    # made during this nightly window that answered completely satisfies the same night.
    tonight = jobs.filter(
        Q(reason__in=(CheckReason.NIGHTLY, CheckReason.REPAIR))
        | Q(reason__in=(CheckReason.INITIAL, CheckReason.REOPEN), retry_until=end),
        scheduled_for__gte=start,
        scheduled_for__lt=end,
    ).exclude(status=RequirementState.SUPERSEDED)
    answered_tonight = set(
        jobs.filter(
            status=RequirementState.COMPLETE,
            period__coverage_state=Coverage.COMPLETE,
            receipt__outcome=MeterReceiptOutcome.ADMITTED,
            receipt__request__requested_at__gte=start,
            receipt__request__requested_at__lt=end,
            receipt__recorded_at__gte=start,
            receipt__request__product=feed.source_kind,
            receipt__request__provider_identifier=feed.provider_plant_id,
            receipt__request__wire_start_day=F("period__period_start"),
            receipt__request__wire_end_day=F("period__period_end"),
        )
        .filter(Q(receipt__request__eic="") | Q(receipt__request__eic=feed.eic))
        .values_list("period_id", flat=True)
    )
    scheduled = set(tonight.values_list("period_id", flat=True)) | answered_tonight
    active = {
        r.period_id: r for r in jobs.select_for_update().filter(status__in=OPEN).order_by("pk")
    }
    repaired = set(tonight.filter(reason=CheckReason.REPAIR).values_list("period_id", flat=True))
    repaired.update(p.pk for p in periods if p.last_repair_night == today)
    remaining = REPAIRS_PER_NIGHT - len(repaired)
    pending = []
    for index, period in enumerate(periods):
        repair = index >= rolling
        existing = active.get(period.pk)
        if period.pk in scheduled:
            continue
        if repair:
            if (
                remaining <= 0
                or period.pk in repaired
                or existing
                or (settlement and index < ROLLING_MONTHS)
                or period.coverage_state == Coverage.COMPLETE
                or period.repair_exhausted_at is not None
                or period.repair_nights_used >= REPAIR_NIGHTS
            ):
                continue
            remaining -= 1
        elif existing:
            if (
                existing.status == RequirementState.RUNNING
                or existing.reason == CheckReason.INCIDENT
            ):
                continue
            existing.status = RequirementState.SUPERSEDED
            existing.dispatched_at = None
            existing.save(update_fields=("status", "dispatched_at"))
        reason = CheckReason.REPAIR if repair else CheckReason.NIGHTLY
        pending.append(
            MeterRequirement(
                period=period,
                reason=reason,
                check_key=f"{reason}:{today}:v{feed.state_version}",
                scheduled_for=start,
                available_at=now,
                retry_until=end,
            )
        )
    MeterRequirement.objects.bulk_create(pending)
    return list(tonight.order_by("-period__period_start").values_list("pk", flat=True))
