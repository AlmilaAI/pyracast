from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import cast
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet

from pyracast.epias import TIMEZONE
from pyracast.metering.collection_models import (
    OPEN,
    CollectionState,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.market_calendar import entry_floor, istanbul_nightly_window
from pyracast.metering.meter_periods import (
    meter_period_start,
    settlement_collection_eligible,
    settlement_connections,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasMeterEvidence,
    EpiasSourceKind,
    MeterEdition,
    MeterEvidenceKind,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterWithdrawal,
)
from pyracast.metering.operations import locked_metering_plant
from pyracast.metering.plausibility import unread_negative_hours
from pyracast.metering.requirements import (
    FeedIdentity,
    admitted_requirement,
    effective_feed_withdrawals,
    fully_withdrawn_editions_for_feed,
    reopen_collection,
    seed_collection,
)
from pyracast.metering.withdrawal_fallbacks import (
    CandidateReceipt,
    PrivateDaySnapshot,
    WithdrawalSpan,
    day_expected_hours,
    missing_replacement_days,
    withdrawal_fallbacks,
)
from pyracast.plants.measurements import meter_days, published_meter_snapshots
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.operations import configuration_is_current
from pyracast.provider_readings import decode_provider_hour

SETTLEMENT = EpiasSourceKind.SETTLEMENT_INJECTION
REALTIME = EpiasSourceKind.REALTIME_GENERATION
DAY = timedelta(days=1)
_UNSET = object()


def replacement_floors(subscriptions: Iterable[MeterSubscription]) -> dict[int, datetime]:
    items = list(subscriptions)
    if not items:
        return {}
    keys = {(sub.connection_id, sub.meter_period_start) for sub in items}
    rev_filter = Q()
    for conn_id, period_start in keys:
        rev_filter |= Q(connection_id=conn_id, revision=period_start)
    code_runs = {
        (conn_id, rev): run_start
        for conn_id, rev, run_start in EpiasConnectionRevision.objects.filter(
            rev_filter
        ).values_list("connection_id", "revision", "code_run_start")
    }
    if not code_runs:
        return {}
    ev_filter = Q()
    for (conn_id, _rev), run_start in code_runs.items():
        ev_filter |= Q(connection_id=conn_id, connection_revision__revision=run_start)
    by_run = {
        (conn_id, rev): effective_at
        for conn_id, rev, effective_at in EpiasMeterEvidence.objects.filter(
            ev_filter,
            entry_kind=MeterEvidenceKind.OPENING,
            connection_revision__code_run_start=F("connection_revision__revision"),
        )
        .exclude(local_replacement_reason="")
        .order_by(
            "connection_id",
            "connection_revision__revision",
            "-effective_at",
            "-known_at",
            "-pk",
        )
        .distinct("connection_id", "connection_revision__revision")
        .values_list("connection_id", "connection_revision__revision", "effective_at")
    }
    floors: dict[int, datetime] = {}
    for sub in items:
        start_rev = code_runs.get((sub.connection_id, sub.meter_period_start))
        if start_rev is not None and (effective := by_run.get((sub.connection_id, start_rev))):
            floors[sub.pk] = effective
    return floors


def replacement_floor(subscription: MeterSubscription) -> datetime | None:
    return replacement_floors((subscription,)).get(subscription.pk)


def _products(
    link: EpiasConnection, *, eligible_settlements: set[int] | None = None
) -> dict[str, int]:
    products: dict[str, int] = {REALTIME: link.provider_plant_id}
    if link.settlement_plant_id is not None and (
        link.pk in eligible_settlements
        if eligible_settlements is not None
        else settlement_collection_eligible(link)
    ):
        products[SETTLEMENT] = link.settlement_plant_id
    return products


def private_start(
    subscription: MeterSubscription,
    configuration: PlantConfiguration,
    *,
    replacement_at: datetime | object | None = _UNSET,
) -> datetime:
    local_start = datetime.combine(
        configuration.production_start, time.min, ZoneInfo(configuration.timezone)
    )
    bounds = [
        local_start.astimezone(TIMEZONE),
        datetime.combine(subscription.entry_floor_day, time.min, TIMEZONE),
    ]
    replaced = (
        replacement_floor(subscription)
        if replacement_at is _UNSET
        else cast(datetime | None, replacement_at)
    )
    if replaced is not None:
        bounds.append(replaced.astimezone(TIMEZONE))
    start = max(bounds)
    # A reading belongs to its hour start, even at a fractional local offset.
    hour = start.replace(minute=0, second=0, microsecond=0)
    return (hour if hour == start else hour + timedelta(hours=1)).astimezone(UTC)


def matches(subscription: MeterSubscription, link: EpiasConnection) -> bool:
    feed = subscription.collection
    return (
        subscription.active
        and link.enabled
        and subscription.connection_id == link.pk
        and subscription.plant_id == link.plant_id
        and feed.eic == link.eic
        and feed.source_kind == subscription.source_kind
        and feed.provider_plant_id == _products(link).get(feed.source_kind)
        and subscription.meter_period_start == meter_period_start(link)
    )


def _open_feed(kind: str, eic: str, provider_id: int, now: datetime) -> MeterCollection:
    feed, created = MeterCollection.objects.select_for_update().get_or_create(
        source_kind=kind,
        eic=eic,
        provider_plant_id=provider_id,
        provider="epias",
        public_scope_key="",
        timezone_name=TIMEZONE.key,
        contract_version="hour-start-istanbul-v1",
        defaults={"opened_at": now},
    )
    if created:
        seed_collection(feed, now)
    elif feed.status == CollectionState.STOPPED:
        reopen_collection(feed, now)
    return feed


@transaction.atomic
def ensure_subscriptions(
    links: Iterable[EpiasConnection], now: datetime
) -> list[MeterSubscription]:
    eligible = [
        (link, config)
        for link in links
        if link.enabled
        and (config := link.plant.current_configuration) is not None
        and configuration_is_current(config)
    ]
    eligible_settlements = (
        set(
            settlement_connections()
            .filter(pk__in=[link.pk for link, _ in eligible])
            .values_list("pk", flat=True)
        )
        if eligible
        else set()
    )
    identities = {
        (kind, link.eic, number)
        for link, _ in eligible
        for kind, number in _products(link, eligible_settlements=eligible_settlements).items()
    }
    feeds = {key: _open_feed(*key, now) for key in sorted(identities)}
    day = now.astimezone(TIMEZONE).date()
    result = []
    for link, config in eligible:
        products = _products(link, eligible_settlements=eligible_settlements)
        start = meter_period_start(link)
        subscriptions = MeterSubscription.objects.filter(connection=link)
        subscriptions.exclude(meter_period_start=start, source_kind__in=products).update(
            active=False
        )
        for kind, number in products.items():
            feed = feeds[kind, link.eic, number]
            settlement = kind == SETTLEMENT
            sub, created = MeterSubscription.objects.get_or_create(
                connection=link,
                meter_period_start=start,
                source_kind=kind,
                defaults={
                    "collection": feed,
                    "plant_id": link.plant_id,
                    "entered_at": now,
                    "entry_market_day": day,
                    "entry_floor_day": entry_floor(day, settlement=settlement),
                    "settlement_enriched_at": now
                    if settlement
                    and subscriptions.filter(
                        meter_period_start=start, source_kind=REALTIME, entered_at__lt=now
                    ).exists()
                    else None,
                },
            )
            if sub.collection_id != feed.pk:
                raise ValueError("A replacement meter needs a new meter period.")
            if not created and not sub.active:
                sub.active = True
                sub.save(update_fields=("active",))
            sub.collection = feed
            _queue(sub, link, config, now)
            result.append(sub)
    return result


def _needed(
    sub: MeterSubscription, link: EpiasConnection, config: PlantConfiguration, now: datetime
) -> QuerySet[MeterRequirement]:
    if config.measurement_basis != MeasurementBasis.NET_EXPORT:
        return MeterRequirement.objects.none()
    start = private_start(sub, config).astimezone(TIMEZONE).date()
    feed = sub.collection
    existing = EpiasCollectionJob.objects.filter(
        subscription=sub, configuration=config, connection_revision=link.revision
    )
    candidates = MeterRequirement.objects.filter(
        Q(status__in=OPEN) | admitted_requirement(),
        period__collection=feed,
        period__period_end__gte=start,
    )
    if excluded := fully_withdrawn_editions_for_feed(feed, now):
        candidates = candidates.exclude(receipt__edition_id__in=excluded)
    latest = candidates.filter(
        admitted_requirement(),
        period_id=OuterRef("period_id"),
        generation__gt=OuterRef("generation"),
    )
    candidates = candidates.filter(Q(status__in=OPEN) | ~Exists(latest))
    delivered = EpiasCollectionJob.objects.filter(
        target_date=OuterRef("period__period_start"),
        provider_plant__id=feed.provider_plant_id,
        provider_plant__eic=feed.eic,
        period_end_day=OuterRef("period__period_end") if sub.source_kind == SETTLEMENT else None,
        subscription=sub,
        configuration=config,
        requirement_id=OuterRef("pk"),
        status="succeeded",
    )
    covered = existing.filter(requirement_id=OuterRef("pk")).exclude(status="superseded")
    return candidates.exclude(Exists(covered)).exclude(Exists(delivered))


def _needed_held_periods(
    sub: MeterSubscription, link: EpiasConnection, config: PlantConfiguration, now: datetime
) -> QuerySet[MeterPeriod]:
    if config.measurement_basis != MeasurementBasis.NET_EXPORT:
        return MeterPeriod.objects.none()
    start = private_start(sub, config).astimezone(TIMEZONE).date()
    feed = sub.collection
    excluded = fully_withdrawn_editions_for_feed(feed, now)
    answered = MeterRequirement.objects.filter(admitted_requirement(), period_id=OuterRef("pk"))
    if excluded:
        answered = answered.exclude(receipt__edition_id__in=excluded)
    existing = EpiasCollectionJob.objects.filter(
        subscription=sub,
        configuration=config,
        connection_revision=link.revision,
        requirement__isnull=True,
        receipt_id=OuterRef("latest_receipt_id"),
    ).exclude(status="superseded")
    delivered = EpiasCollectionJob.objects.filter(
        target_date=OuterRef("period_start"),
        provider_plant__id=feed.provider_plant_id,
        provider_plant__eic=feed.eic,
        period_end_day=OuterRef("period_end") if sub.source_kind == SETTLEMENT else None,
        subscription=sub,
        configuration=config,
        requirement__isnull=True,
        receipt_id=OuterRef("latest_receipt_id"),
        status="succeeded",
    )
    rows = (
        MeterPeriod.objects.filter(
            collection=feed,
            period_end__gte=start,
            latest_receipt__outcome=MeterReceiptOutcome.ADMITTED,
            latest_receipt__edition__publication__isnull=False,
        )
        .exclude(Exists(answered))
        .exclude(Exists(existing))
        .exclude(Exists(delivered))
    )
    if excluded:
        rows = rows.exclude(latest_receipt__edition_id__in=excluded)
    return rows


def readings_are_returning(
    plant: Plant, config: PlantConfiguration, since: date, now: datetime
) -> bool:
    """Whether days that an earlier configuration held are still to be copied to this one.

    A day that the feed tried in vain is not waited for: it may never return.
    """
    former = list(plant.configurations.exclude(pk=config.pk))
    if not former:
        return False
    subscriptions = MeterSubscription.objects.filter(
        plant=plant, active=True, connection__enabled=True
    ).select_related("connection", "collection")
    coming = [
        (sub.source_kind, start, end)
        for sub in subscriptions
        for start, end in _periods_to_copy(sub, config, now)
    ]
    if not coming:
        return False
    missing = meter_days(former, since, now) - meter_days([config], since, now)
    return any(
        kind == source_kind and start <= day <= end
        for kind, day in missing
        for source_kind, start, end in coming
    )


def _periods_to_copy(
    sub: MeterSubscription, config: PlantConfiguration, now: datetime
) -> set[tuple[date, date]]:
    """Periods whose answer the feed holds and is still to copy to the configuration."""
    link = sub.connection
    jobs = EpiasCollectionJob.objects.filter(
        subscription=sub, configuration=config, connection_revision=link.revision
    )
    queued = jobs.filter(
        admitted_requirement("requirement__") | Q(requirement__isnull=True, receipt__isnull=False),
        status__in=OPEN,
    )
    periods = {
        (start, end or start) for start, end in queued.values_list("target_date", "period_end_day")
    }
    if sub.collection.status == CollectionState.ACTIVE:
        # It queues a limited number at a time; a paused feed queues no more.
        periods |= set(
            _needed(sub, link, config, now)
            .filter(admitted_requirement())
            .values_list("period__period_start", "period__period_end")
        )
        periods |= set(
            _needed_held_periods(sub, link, config, now).values_list("period_start", "period_end")
        )
    tried = set(
        jobs.filter(attempts__gt=0)
        .exclude(status=EpiasJobStatus.RUNNING)
        .values_list("target_date", flat=True)
    )
    return {(start, end) for start, end in periods if start not in tried}


def feed_has_effective_withdrawal(feed: MeterCollection, now: datetime) -> bool:
    return effective_feed_withdrawals(now, feed).exists()


def edition_hours_by_day(
    readings: Sequence[Mapping[str, object]],
) -> dict[date, frozenset[datetime]]:
    grouped: dict[date, set[datetime]] = defaultdict(set)
    for row in readings:
        if row.get("total_mwh") is None or row.get("reported", True) is False:
            continue
        start = datetime.fromisoformat(str(row["period_start"]))
        grouped[start.astimezone(TIMEZONE).date()].add(start.astimezone(UTC))
    return {day: frozenset(hours) for day, hours in grouped.items()}


def candidate_receipts_from_rows(
    rows: Iterable[
        tuple[int, int | None, int | None, datetime, datetime, Sequence[Mapping[str, object]]]
    ],
    start_utc: datetime,
) -> tuple[list[CandidateReceipt], dict[int, CandidateReceipt]]:
    by_edition: dict[int, CandidateReceipt] = {}
    candidates: list[CandidateReceipt] = []
    for receipt_id, edition_id, publication_id, acquired_at, recorded_at, readings in rows:
        if edition_id is None or publication_id is None or edition_id in by_edition:
            continue
        hours_by_day = edition_hours_by_day(readings)
        complete_days = frozenset(
            day
            for day, hours in hours_by_day.items()
            if (expected := day_expected_hours(day, start_utc, TIMEZONE)) and expected <= hours
        )
        cand = CandidateReceipt(
            receipt_id=receipt_id,
            publication_id=publication_id,
            acquired_at=acquired_at,
            recorded_at=recorded_at,
            complete_days=complete_days,
            hours_by_day=hours_by_day,
        )
        by_edition[edition_id] = cand
        candidates.append(cand)
    return candidates, by_edition


def snapshot_hours_from_readings(
    readings: Sequence[Mapping[str, object]] | None,
    target_date: date,
) -> frozenset[datetime]:
    hours: set[datetime] = set()
    for value in readings or ():
        decoded = decode_provider_hour(value, target_date, TIMEZONE)
        if decoded is not None:
            hours.add(decoded.start.astimezone(UTC))
    return frozenset(hours)


def _hours_read(
    config: PlantConfiguration, readings: Sequence[Mapping[str, object]]
) -> Sequence[Mapping[str, object]]:
    """The stored hours this plant reads; its projection leaves the others missing."""
    unread = unread_negative_hours(
        config,
        (
            (datetime.fromisoformat(str(row["period_start"])), Decimal(str(row["total_mwh"])))
            for row in readings
            if row.get("total_mwh") is not None
        ),
    )
    if not unread:
        return readings
    return [
        row for row in readings if datetime.fromisoformat(str(row["period_start"])) not in unread
    ]


def _period_candidates(
    feed: MeterCollection,
    config: PlantConfiguration,
    period: MeterPeriod,
    start_utc: datetime,
    now: datetime,
) -> tuple[list[CandidateReceipt], dict[int, CandidateReceipt]]:
    local_ids = set(
        MeterRequirement.objects.filter(
            admitted_requirement(),
            period=period,
            receipt_id__isnull=False,
            receipt__edition__publication__available_at__lte=now,
            receipt__recorded_at__lte=now,
        )
        .filter(Q(receipt__request__eic="") | Q(receipt__request__eic=feed.eic))
        .values_list("receipt_id", flat=True)
    )
    attested_ids = set(
        MeterReceipt.objects.filter(
            outcome=MeterReceiptOutcome.ADMITTED,
            edition_id__isnull=False,
            edition__provider=feed.provider,
            edition__product=feed.source_kind,
            edition__market_zone=feed.timezone_name,
            edition__provider_identifier=feed.provider_plant_id,
            edition__normalization_contract=feed.contract_version,
            edition__wire_start_day=period.period_start,
            edition__wire_end_day=period.period_end,
            edition__publication__available_at__lte=now,
            recorded_at__lte=now,
            request__eic=feed.eic,
        ).values_list("pk", flat=True)
    )
    all_ids = local_ids | attested_ids
    if not all_ids:
        return [], {}
    rows = (
        MeterReceipt.objects.filter(pk__in=all_ids, edition__publication__isnull=False)
        .order_by("-acquired_at", "-recorded_at", "-pk")
        .values_list(
            "pk",
            "edition_id",
            "edition__publication__pk",
            "acquired_at",
            "recorded_at",
            "edition__readings",
        )
    )
    return candidate_receipts_from_rows(
        (
            (receipt, edition, publication, acquired_at, recorded_at, _hours_read(config, readings))
            for receipt, edition, publication, acquired_at, recorded_at, readings in rows
        ),
        start_utc,
    )


def _period_primary_candidate(
    feed: MeterCollection,
    period: MeterPeriod,
    by_edition: Mapping[int, CandidateReceipt],
    withdrawn_editions: Collection[int],
    now: datetime,
) -> CandidateReceipt | None:
    reqs = MeterRequirement.objects.filter(
        admitted_requirement(),
        period=period,
        receipt_id__isnull=False,
        receipt__edition__publication__available_at__lte=now,
        receipt__recorded_at__lte=now,
    )
    if withdrawn_editions:
        reqs = reqs.exclude(receipt__edition_id__in=withdrawn_editions)
    primary_edition_id = (
        reqs.order_by("-generation", "-pk").values_list("receipt__edition_id", flat=True).first()
    )
    if primary_edition_id is not None and primary_edition_id in by_edition:
        return by_edition[primary_edition_id]
    if period.latest_receipt_id is None:
        return None
    latest_edition_id = (
        MeterReceipt.objects.filter(
            pk=period.latest_receipt_id,
            outcome=MeterReceiptOutcome.ADMITTED,
            edition_id__isnull=False,
            edition__publication__available_at__lte=now,
            recorded_at__lte=now,
        )
        .filter(Q(request__eic="") | Q(request__eic=feed.eic))
        .values_list("edition_id", flat=True)
        .first()
    )
    if (
        latest_edition_id is None
        or latest_edition_id in withdrawn_editions
        or latest_edition_id not in by_edition
    ):
        return None
    return by_edition[latest_edition_id]


def _private_period_snapshots(
    sub: MeterSubscription,
    link: EpiasConnection,
    config: PlantConfiguration,
    period: MeterPeriod,
    now: datetime,
) -> list[PrivateDaySnapshot]:
    feed = sub.collection
    rows = published_meter_snapshots(now).filter(
        connection_id=sub.connection_id,
        configuration_id=config.pk,
        source_kind=sub.source_kind,
        target_date__gte=period.period_start,
        target_date__lte=period.period_end,
        provider_plant__id=feed.provider_plant_id,
        provider_plant__eic=feed.eic,
        job__provider_plant__id=feed.provider_plant_id,
        job__provider_plant__eic=feed.eic,
        job__connection_revision__gte=sub.meter_period_start,
        job__connection_revision__lte=link.revision,
    )
    snapshots: list[PrivateDaySnapshot] = []
    for (
        snap_id,
        target_date,
        pub_id,
        complete,
        collected_at,
        available_at,
        readings,
    ) in rows.values_list(
        "pk",
        "target_date",
        "meter_publication_id",
        "complete",
        "collected_at",
        "available_at",
        "readings",
    ):
        snapshots.append(
            PrivateDaySnapshot(
                snapshot_id=snap_id,
                target_date=target_date,
                publication_id=pub_id,
                complete=complete,
                collected_at=collected_at,
                available_at=available_at,
                hours=snapshot_hours_from_readings(readings, target_date),
            )
        )
    return snapshots


def period_fallback_days(
    sub: MeterSubscription,
    link: EpiasConnection,
    config: PlantConfiguration,
    period: MeterPeriod,
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None = None,
    replacement_at: datetime | object | None = _UNSET,
) -> dict[int, frozenset[date]]:
    start_utc = private_start(sub, config, replacement_at=replacement_at)
    feed = sub.collection
    candidates, by_edition = _period_candidates(feed, config, period, start_utc, now)
    if not candidates:
        return {}
    private_snaps = _private_period_snapshots(sub, link, config, period, now)
    pub_ids = {cand.publication_id for cand in candidates} | {
        snap.publication_id for snap in private_snaps if snap.publication_id is not None
    }
    raw_notices = MeterWithdrawal.by_publication(pub_ids, now) if pub_ids else {}
    if not raw_notices:
        return {}
    withdrawals = {
        pub_id: [WithdrawalSpan(w.starts_at, w.ends_at, w.effective_at) for w in items]
        for pub_id, items in raw_notices.items()
    }
    excluded = (
        fully_withdrawn_editions_for_feed(feed, now)
        if withdrawn_editions is None
        else set(withdrawn_editions)
    )
    primary = _period_primary_candidate(feed, period, by_edition, excluded, now)
    from_primary = (
        withdrawal_fallbacks(
            primary, candidates, withdrawals, private_snaps, start_utc, now, zone=TIMEZONE
        )
        if primary is not None
        else {}
    )
    from_private = missing_replacement_days(
        candidates, withdrawals, private_snaps, start_utc, now, zone=TIMEZONE
    )
    if not from_private:
        return from_primary
    if not from_primary:
        return from_private
    return {
        rid: from_primary.get(rid, frozenset()) | from_private.get(rid, frozenset())
        for rid in from_primary.keys() | from_private.keys()
    }


def needed_fallback_days(
    sub: MeterSubscription,
    link: EpiasConnection,
    config: PlantConfiguration,
    now: datetime,
) -> dict[tuple[MeterPeriod, int], frozenset[date]]:
    if config.measurement_basis != MeasurementBasis.NET_EXPORT:
        return {}
    feed = sub.collection
    spans = list(
        effective_feed_withdrawals(now, feed)
        .values_list("edition__wire_start_day", "edition__wire_end_day")
        .distinct()
    )
    if not spans:
        return {}
    start_utc = private_start(sub, config)
    start_day = start_utc.astimezone(TIMEZONE).date()
    period_q = Q()
    for period_start, period_end in spans:
        if period_end >= start_day:
            period_q |= Q(period_start=period_start, period_end=period_end)
    if not period_q:
        return {}
    withdrawn = fully_withdrawn_editions_for_feed(feed, now)
    replacement_at = replacement_floor(sub)
    periods = list(
        MeterPeriod.objects.filter(period_q, collection=feed).select_related("collection")
    )
    result: dict[tuple[MeterPeriod, int], frozenset[date]] = {}
    for period in periods:
        for receipt_id, days in period_fallback_days(
            sub,
            link,
            config,
            period,
            now,
            withdrawn_editions=withdrawn,
            replacement_at=replacement_at,
        ).items():
            result[(period, receipt_id)] = days
    return result


def fallback_days_for_job(
    job: EpiasCollectionJob,
    sub: MeterSubscription,
    receipt_id: int,
    now: datetime,
) -> frozenset[date]:
    if not feed_has_effective_withdrawal(sub.collection, now):
        return frozenset()
    period = MeterPeriod.objects.select_related("collection").get(
        collection_id=sub.collection_id,
        period_start=job.target_date,
        period_end=job.period_end_day or job.target_date,
    )
    return period_fallback_days(sub, job.connection, job.configuration, period, now).get(
        receipt_id, frozenset()
    )


def _period_match_q(start_day: date, end_day: date) -> Q:
    if start_day == end_day:
        return Q(target_date=start_day) & (
            Q(period_end_day__isnull=True) | Q(period_end_day=end_day)
        )
    return Q(target_date=start_day, period_end_day=end_day)


def eligible_fallback_job_ids(
    now: datetime,
    withdrawn_periods: Mapping[FeedIdentity, Collection[tuple[date, date]]],
) -> set[int]:
    period_q = Q()
    for identity, periods in withdrawn_periods.items():
        day_q = Q()
        for start_day, end_day in periods:
            day_q |= _period_match_q(start_day, end_day)
        period_q |= identity.collection_q("subscription__collection__") & day_q
    if not period_q:
        return set()
    open_jobs = list(
        EpiasCollectionJob.objects.filter(
            period_q,
            Q(
                source_kind=REALTIME,
                subscription__collection__provider_plant_id=F("connection__provider_plant_id"),
            )
            | Q(
                source_kind=SETTLEMENT,
                subscription__collection__provider_plant_id=F("connection__settlement_plant_id"),
            ),
            status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
            requirement__isnull=True,
            receipt__isnull=False,
            subscription__isnull=False,
            subscription__active=True,
            subscription__connection_id=F("connection_id"),
            subscription__plant_id=F("connection__plant_id"),
            subscription__collection__eic=F("connection__eic"),
            subscription__collection__source_kind=F("subscription__source_kind"),
            source_kind=F("subscription__source_kind"),
            plant_id=F("subscription__plant_id"),
            connection__enabled=True,
            connection_revision=F("connection__revision"),
            configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
            receipt__outcome=MeterReceiptOutcome.ADMITTED,
            receipt__edition_id__isnull=False,
        ).select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "receipt",
        )
    )
    if not open_jobs:
        return set()
    subs = [cast(MeterSubscription, job.subscription) for job in open_jobs]
    floors = replacement_floors(subs)
    by_group: dict[
        tuple[int, int, int, date, date],
        list[EpiasCollectionJob],
    ] = defaultdict(list)
    for job in open_jobs:
        sub = cast(MeterSubscription, job.subscription)
        end_day = job.period_end_day or job.target_date
        by_group[
            (sub.pk, job.connection_revision, job.configuration_id, job.target_date, end_day)
        ].append(job)
    eligible_ids: set[int] = set()
    withdrawn_by_feed: dict[int, set[int]] = {}
    for group_jobs in by_group.values():
        sample = group_jobs[0]
        sub = cast(MeterSubscription, sample.subscription)
        feed = sub.collection
        period = MeterPeriod.objects.select_related("collection").get(
            collection_id=feed.pk,
            period_start=sample.target_date,
            period_end=sample.period_end_day or sample.target_date,
        )
        if feed.pk not in withdrawn_by_feed:
            withdrawn_by_feed[feed.pk] = fully_withdrawn_editions_for_feed(feed, now)
        needed = period_fallback_days(
            sub,
            sample.connection,
            sample.configuration,
            period,
            now,
            withdrawn_editions=withdrawn_by_feed[feed.pk],
            replacement_at=floors.get(sub.pk),
        )
        for job in group_jobs:
            if job.receipt_id is not None and needed.get(job.receipt_id):
                eligible_ids.add(job.pk)
    return eligible_ids


def _queue(
    sub: MeterSubscription,
    link: EpiasConnection,
    config: PlantConfiguration,
    now: datetime,
    requirement_id: int | None = None,
) -> list[int]:
    feed = sub.collection
    existing = EpiasCollectionJob.objects.filter(
        subscription=sub, configuration=config, connection_revision=link.revision
    )
    candidates = _needed(sub, link, config, now)
    if requirement_id is not None:
        candidates = candidates.filter(pk=requirement_id)
        existing.filter(
            requirement_id=requirement_id, status="pending", attempts=0, available_at__lt=now
        ).update(available_at=now, dispatched_at=None)
    existing.filter(status="superseded", requirement__in=candidates).update(
        status="pending", available_at=now, dispatched_at=None
    )
    provider = {
        "id": feed.provider_plant_id,
        "eic": feed.eic,
        "name": link.name,
        "short_name": "",
    }
    jobs = []
    for req in candidates.select_related("period").order_by("-period__period_start")[:128]:
        jobs.append(
            EpiasCollectionJob(
                subscription=sub,
                requirement=req,
                receipt_id=req.receipt_id,
                plant_id=link.plant_id,
                connection=link,
                connection_revision=link.revision,
                configuration=config,
                source_kind=feed.source_kind,
                target_date=req.period.period_start,
                period_end_day=req.period.period_end if feed.source_kind == SETTLEMENT else None,
                scheduled_for=max(
                    req.available_at if req.publication_checks else req.scheduled_for,
                    config.created_at,
                    link.updated_at,
                ),
                available_at=now,
                background=req.background,
                retry_until=req.retry_until,
                provider_plant=provider,
            )
        )
    if requirement_id is None and len(jobs) < 128:
        held = _needed_held_periods(sub, link, config, now)
        existing.filter(
            requirement__isnull=True,
            status="superseded",
            receipt_id__in=held.values("latest_receipt_id"),
        ).update(status="pending", available_at=now, dispatched_at=None)
        window = istanbul_nightly_window(now)
        yesterday = now.astimezone(TIMEZONE).date() - DAY
        remaining = 128 - len(jobs)
        for period in held.select_related("latest_receipt").order_by("-period_start")[:remaining]:
            receipt = cast(MeterReceipt, period.latest_receipt)
            urgent_held = (
                window is not None
                and feed.source_kind == REALTIME
                and period.period_start == yesterday
            )
            jobs.append(
                EpiasCollectionJob(
                    subscription=sub,
                    requirement=None,
                    receipt_id=receipt.pk,
                    plant_id=link.plant_id,
                    connection=link,
                    connection_revision=link.revision,
                    configuration=config,
                    source_kind=feed.source_kind,
                    target_date=period.period_start,
                    period_end_day=period.period_end if feed.source_kind == SETTLEMENT else None,
                    scheduled_for=max(receipt.recorded_at, config.created_at, link.updated_at),
                    available_at=now,
                    background=not urgent_held,
                    retry_until=window[1] if urgent_held and window is not None else None,
                    provider_plant=provider,
                )
            )
    rearmed_ids: list[int] = []
    if requirement_id is None and len(jobs) < 128:
        fallback_map = needed_fallback_days(sub, link, config, now)
        if fallback_map:
            cand_receipt_ids = {rid for _, rid in fallback_map}
            receipt_meta = {
                rid: (edition_id, recorded_at)
                for rid, edition_id, recorded_at in MeterReceipt.objects.filter(
                    pk__in=cand_receipt_ids
                ).values_list("pk", "edition_id", "recorded_at")
            }
            open_req_receipt_ids: set[int] = set()
            open_req_edition_ids: set[int] = set()
            for r_id, req_r_id, ed_id, req_ed_id in existing.filter(
                requirement__isnull=False,
                status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING),
            ).values_list(
                "receipt_id",
                "requirement__receipt_id",
                "receipt__edition_id",
                "requirement__receipt__edition_id",
            ):
                if r_id is not None:
                    open_req_receipt_ids.add(r_id)
                if req_r_id is not None:
                    open_req_receipt_ids.add(req_r_id)
                if ed_id is not None:
                    open_req_edition_ids.add(ed_id)
                if req_ed_id is not None:
                    open_req_edition_ids.add(req_ed_id)
            batch_req_receipt_ids = {
                j.receipt_id
                for j in jobs
                if j.requirement_id is not None and j.receipt_id is not None
            }
            open_req_receipt_ids.update(batch_req_receipt_ids)
            if batch_req_receipt_ids:
                open_req_edition_ids.update(
                    ed_id
                    for ed_id in MeterReceipt.objects.filter(
                        pk__in=batch_req_receipt_ids, edition_id__isnull=False
                    ).values_list("edition_id", flat=True)
                )
            queued_receipt_ids = {
                j.receipt_id for j in jobs if j.requirement_id is None and j.receipt_id is not None
            }
            existing_receipt_jobs = {
                j.receipt_id: j
                for j in existing.filter(requirement__isnull=True, receipt_id__in=cand_receipt_ids)
                if j.receipt_id is not None
            }
            window = istanbul_nightly_window(now)
            yesterday = now.astimezone(TIMEZONE).date() - DAY
            remaining_slots = 128 - len(jobs)
            for (period, cand_receipt_id), _days in sorted(
                fallback_map.items(),
                key=lambda item: (-item[0][0].period_start.toordinal(), -item[0][1]),
            )[:remaining_slots]:
                cand_edition_id, recorded_at = receipt_meta[cand_receipt_id]
                if (
                    cand_receipt_id in open_req_receipt_ids
                    or (cand_edition_id is not None and cand_edition_id in open_req_edition_ids)
                    or cand_receipt_id in queued_receipt_ids
                ):
                    continue
                prior_job = existing_receipt_jobs.get(cand_receipt_id)
                if prior_job is not None:
                    if prior_job.status in (
                        EpiasJobStatus.SUCCEEDED,
                        EpiasJobStatus.SUPERSEDED,
                        EpiasJobStatus.AWAITING_PUBLICATION,
                    ):
                        EpiasCollectionJob.objects.filter(pk=prior_job.pk).update(
                            status=EpiasJobStatus.PENDING,
                            available_at=now,
                            dispatched_at=None,
                            last_error="",
                        )
                        rearmed_ids.append(prior_job.pk)
                    continue
                urgent_held = (
                    window is not None
                    and feed.source_kind == REALTIME
                    and period.period_start == yesterday
                )
                jobs.append(
                    EpiasCollectionJob(
                        subscription=sub,
                        requirement=None,
                        receipt_id=cand_receipt_id,
                        plant_id=link.plant_id,
                        connection=link,
                        connection_revision=link.revision,
                        configuration=config,
                        source_kind=feed.source_kind,
                        target_date=period.period_start,
                        period_end_day=period.period_end
                        if feed.source_kind == SETTLEMENT
                        else None,
                        scheduled_for=max(recorded_at, config.created_at, link.updated_at),
                        available_at=now,
                        background=not urgent_held,
                        retry_until=window[1] if urgent_held and window is not None else None,
                        provider_plant=provider,
                    )
                )
                queued_receipt_ids.add(cand_receipt_id)
    return rearmed_ids + [job.pk for job in EpiasCollectionJob.objects.bulk_create(jobs)]


@transaction.atomic
def project_held(
    subscription_id: int, now: datetime, requirement_id: int | None = None
) -> list[int]:
    hint = MeterSubscription.objects.filter(pk=subscription_id, active=True).first()
    if not hint:
        return []
    plant = locked_metering_plant(hint.plant_id)
    if (
        not plant
        or not (config := plant.current_configuration)
        or not configuration_is_current(config)
    ):
        return []
    link = (
        EpiasConnection.objects.select_for_update()
        .filter(pk=hint.connection_id, plant=plant)
        .first()
    )
    sub = (
        MeterSubscription.objects.select_for_update(of=("self",))
        .select_related("collection")
        .filter(pk=subscription_id)
        .first()
    )
    if not link or not sub or not matches(sub, link):
        return []
    return _queue(sub, link, config, now, requirement_id)


def reconcile_projections(
    feed_id: int, now: datetime, requirement: MeterRequirement | None = None
) -> None:
    subs = (
        MeterSubscription.objects.filter(
            collection_id=feed_id,
            active=True,
            connection__enabled=True,
            plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
        )
        .select_related("plant__current_configuration", "collection", "connection")
        .order_by("pk")
    )
    if requirement:
        queued = EpiasCollectionJob.objects.filter(
            subscription=OuterRef("pk"),
            configuration=OuterRef("plant__current_configuration_id"),
            connection_revision=OuterRef("connection__revision"),
            requirement=requirement,
        ).exclude(Q(status="superseded") | Q(status="pending", attempts=0, available_at__lt=now))
        subs = subs.filter(entry_floor_day__lte=requirement.period.period_end).exclude(
            Exists(queued)
        )
    feed = MeterCollection.objects.filter(pk=feed_id).first()
    has_withdrawal = feed is not None and feed_has_effective_withdrawal(feed, now)
    for sub in subs.iterator(chunk_size=100):
        config = cast(PlantConfiguration, sub.plant.current_configuration)
        if requirement:
            if (
                private_start(sub, config).astimezone(TIMEZONE).date()
                <= requirement.period.period_end
            ):
                project_held(sub.pk, now, requirement.pk)
        elif (
            _needed(sub, sub.connection, config, now).exists()
            or _needed_held_periods(sub, sub.connection, config, now).exists()
            or (has_withdrawal and bool(needed_fallback_days(sub, sub.connection, config, now)))
        ):
            project_held(sub.pk, now)


def reconcile_collection_projections(requirement_id: int, now: datetime) -> None:
    req = MeterRequirement.objects.select_related("period").get(pk=requirement_id)
    reconcile_projections(req.period.collection_id, now, req)


def reconcile_withdrawn_edition_projections(edition_id: int, now: datetime) -> None:
    edition = MeterEdition.objects.only(
        "provider",
        "product",
        "market_zone",
        "provider_identifier",
        "normalization_contract",
    ).get(pk=edition_id)
    feed_ids = list(
        MeterCollection.objects.filter(
            provider=edition.provider,
            source_kind=edition.product,
            timezone_name=edition.market_zone,
            provider_plant_id=edition.provider_identifier,
            contract_version=edition.normalization_contract,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for feed_id in feed_ids:
        reconcile_projections(feed_id, now)


@dataclass(frozen=True, slots=True)
class DeliveryWindow:
    configuration_id: int
    first: date
    last: date


def batched_expected_meter_delivery_days(
    windows: Mapping[int, DeliveryWindow],
    links: Mapping[int, tuple[EpiasConnection, int]],
    now: datetime,
) -> dict[int, set[date]]:
    days: dict[int, set[date]] = {}
    wanted = Q()
    for plant_id, window in windows.items():
        if plant_id in links:
            link, period_start = links[plant_id]
            days[link.pk] = set()
            wanted |= Q(
                connection=link,
                connection__revision=link.revision,
                meter_period_start=period_start,
                plant_id=plant_id,
                plant__current_configuration_id=window.configuration_id,
            )
    if not days:
        return days
    subs = MeterSubscription.objects.filter(
        wanted,
        active=True,
        entered_at__lte=now,
        connection__enabled=True,
        plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
        collection__eic=F("connection__eic"),
        plant_id=F("connection__plant_id"),
    ).select_related("plant__current_configuration", "collection")
    subs_list = list(subs)
    floors = replacement_floors(subs_list)
    eligible_settlements = set(
        settlement_connections().filter(pk__in=days).values_list("pk", flat=True)
    )
    bounds: dict[int, tuple[int, date, date]] = {}
    feeds: dict[int, list[int]] = {}
    for sub in subs_list:
        window = windows[sub.plant_id]
        link = links[sub.plant_id][0]
        config = sub.plant.current_configuration
        if (
            config is None
            or sub.collection.source_kind != sub.source_kind
            or _products(link, eligible_settlements=eligible_settlements).get(sub.source_kind)
            != sub.collection.provider_plant_id
        ):
            continue
        first = max(
            window.first,
            private_start(sub, config, replacement_at=floors.get(sub.pk))
            .astimezone(TIMEZONE)
            .date(),
        )
        if first <= window.last:
            bounds[sub.pk] = link.pk, first, window.last
            feeds.setdefault(sub.collection_id, []).append(sub.pk)
    if not bounds:
        return days

    def include(sub_id: int, start: date, end: date) -> None:
        connection_id, first_day, last_day = bounds[sub_id]
        current = max(first_day, start)
        while current <= min(last_day, end):
            days[connection_id].add(current)
            current += DAY

    # A shared reading that ends between the two reads becomes a private delivery, so it is read
    # first; the other order would miss it in both.
    public = MeterRequirement.objects.filter(
        period__collection_id__in=feeds,
        period__collection__status=CollectionState.ACTIVE,
        status__in=OPEN,
        period__period_start__lte=max(row[2] for row in bounds.values()),
        period__period_end__gte=min(row[1] for row in bounds.values()),
    ).values_list("period__collection_id", "period__period_start", "period__period_end")
    for feed_id, start, finish in public:
        for identifier in feeds[feed_id]:
            include(identifier, start, finish)
    private = EpiasCollectionJob.objects.filter(
        admitted_requirement("requirement__") | Q(requirement__isnull=True, receipt__isnull=False),
        subscription_id__in=bounds,
        configuration_id=F("plant__current_configuration_id"),
        connection_id=F("subscription__connection_id"),
        connection_revision=F("connection__revision"),
        status__in=OPEN,
    ).values_list("subscription__pk", "target_date", "period_end_day")
    for sub_id, target, end in private:
        include(sub_id, target, end or target)
    return days


def expected_meter_delivery_days(
    connection: EpiasConnection,
    configuration: PlantConfiguration,
    first: date,
    last: date,
    now: datetime,
) -> frozenset[date]:
    by_link = batched_expected_meter_delivery_days(
        {configuration.plant_id: DeliveryWindow(configuration.pk, first, last)},
        {connection.plant_id: (connection, meter_period_start(connection))},
        now,
    )
    return frozenset(by_link.get(connection.pk, ()))
