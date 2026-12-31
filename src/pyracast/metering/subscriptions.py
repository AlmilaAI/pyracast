from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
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
from pyracast.metering.market_priority import covered_by_settlement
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
)
from pyracast.metering.operations import locked_metering_plant
from pyracast.metering.requirements import (
    admitted_requirement,
    fully_withdrawn_editions,
    fully_withdrawn_editions_for_feed,
    reopen_collection,
    seed_collection,
)
from pyracast.plants.measurements import meter_days
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.past_start import learning_start

SETTLEMENT = EpiasSourceKind.SETTLEMENT_INJECTION
REALTIME = EpiasSourceKind.REALTIME_GENERATION
DAY = timedelta(days=1)
_UNSET = object()
NOTHING = Q(pk__in=())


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
        and feed.provider_plant_id
        == (
            link.provider_plant_id
            if feed.source_kind == REALTIME
            else _products(link).get(feed.source_kind)
        )
        and subscription.meter_period_start == meter_period_start(link)
    )


def _open_feed(
    kind: str, eic: str, provider_id: int, now: datetime, first: date
) -> MeterCollection:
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
        seed_collection(feed, now, first=first)
    elif feed.status == CollectionState.STOPPED:
        reopen_collection(feed, now, first=first)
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
    # Read once: the months asked for and the first day a plant enters with belong together.
    first = learning_start()
    feeds = {key: _open_feed(*key, now, first) for key in sorted(identities)}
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
                    "entry_floor_day": entry_floor(day, settlement=settlement, first=first),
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


def begun_later(first: date) -> QuerySet[MeterSubscription]:
    """Whose settled production is not asked for from `first` on, as it now is."""
    return MeterSubscription.objects.filter(
        active=True,
        source_kind=SETTLEMENT,
        entry_floor_day__gt=first,
        collection__status=CollectionState.ACTIVE,
    )


@transaction.atomic
def read_from(first: date, collection_id: int, now: datetime) -> None:
    feed = MeterCollection.objects.select_for_update().get(pk=collection_id)
    if begun_later(first).filter(collection=feed).update(entry_floor_day=first):
        # The setting may have moved since the sweep read it.
        seed_collection(feed, now, first=first)


def _missing_deliveries(
    sub: MeterSubscription, link: EpiasConnection, config: PlantConfiguration, now: datetime
) -> tuple[QuerySet[MeterRequirement], QuerySet[MeterPeriod]]:
    if config.measurement_basis != MeasurementBasis.NET_EXPORT:
        return MeterRequirement.objects.none(), MeterPeriod.objects.none()
    start = private_start(sub, config).astimezone(TIMEZONE).date()
    feed = sub.collection
    jobs = EpiasCollectionJob.objects.filter(subscription=sub, configuration=config)
    existing = jobs.filter(connection_revision=link.revision).exclude(status="superseded")
    delivered = jobs.filter(
        provider_plant__id=feed.provider_plant_id, provider_plant__eic=feed.eic, status="succeeded"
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
    checked = delivered.filter(
        target_date=OuterRef("period__period_start"),
        period_end_day=OuterRef("period__period_end") if sub.source_kind == SETTLEMENT else None,
        requirement_id=OuterRef("pk"),
    )
    checks = candidates.exclude(Exists(existing.filter(requirement_id=OuterRef("pk")))).exclude(
        Exists(checked)
    )

    answered = MeterRequirement.objects.filter(admitted_requirement(), period_id=OuterRef("pk"))
    if excluded:
        answered = answered.exclude(receipt__edition_id__in=excluded)
    held = Q(requirement__isnull=True, receipt_id=OuterRef("latest_receipt_id"))
    copied = delivered.filter(
        held,
        target_date=OuterRef("period_start"),
        period_end_day=OuterRef("period_end") if sub.source_kind == SETTLEMENT else None,
    )
    rows = (
        MeterPeriod.objects.filter(
            collection=feed,
            period_end__gte=start,
            latest_receipt__outcome=MeterReceiptOutcome.ADMITTED,
            latest_receipt__edition__publication__isnull=False,
        )
        .exclude(Exists(answered))
        .exclude(Exists(existing.filter(held)))
        .exclude(Exists(copied))
    )
    if excluded:
        rows = rows.exclude(latest_receipt__edition_id__in=excluded)
    return checks, rows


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
        checks, held = _missing_deliveries(sub, link, config, now)
        periods |= set(
            checks.filter(admitted_requirement()).values_list(
                "period__period_start", "period__period_end"
            )
        )
        periods |= set(held.values_list("period_start", "period_end"))
    tried = set(
        jobs.filter(attempts__gt=0)
        .exclude(status=EpiasJobStatus.RUNNING)
        .values_list("target_date", flat=True)
    )
    return {(start, end) for start, end in periods if start not in tried}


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
    candidates, held = _missing_deliveries(sub, link, config, now)
    if requirement_id is not None:
        candidates = candidates.filter(pk=requirement_id)
        existing.filter(
            requirement_id=requirement_id, status="pending", attempts=0, available_at__lt=now
        ).update(available_at=now, dispatched_at=None)
    superseded = existing.filter(status=EpiasJobStatus.SUPERSEDED)
    if superseded.filter(requirement__isnull=False).exists():
        superseded.filter(requirement__in=candidates).update(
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
        window = istanbul_nightly_window(now)
        yesterday = now.astimezone(TIMEZONE).date() - DAY
        remaining = 128 - len(jobs)
        to_copy = held.select_related("latest_receipt").order_by("-period_start")[:remaining]
        # Old superseded receipts are common but a missing held period is rare.
        # Reactivation fills its own jobs, leaving all the insertion slots free.
        if to_copy and superseded.filter(
            requirement__isnull=True,
            receipt_id__in=held.values("latest_receipt_id"),
        ).update(status="pending", available_at=now, dispatched_at=None):
            to_copy = to_copy.all()
        for period in to_copy:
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
    return [job.pk for job in EpiasCollectionJob.objects.bulk_create(jobs)]


@transaction.atomic
def project_held(
    subscription: int | MeterSubscription, now: datetime, requirement_id: int | None = None
) -> list[int]:
    if isinstance(subscription, int):
        hint = (
            MeterSubscription.objects.select_related("plant")
            .filter(pk=subscription, active=True)
            .first()
        )
        if not hint:
            return []
    else:
        hint = subscription
    plant = locked_metering_plant(hint.plant_id, region_id=hint.plant.region_id)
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
        .filter(pk=hint.pk)
        .first()
    )
    if not link or not sub or not matches(sub, link):
        return []
    return _queue(sub, link, config, now, requirement_id)


def feeds_missing_projections(feed_ids: set[int], now: datetime) -> set[int]:
    """Only rule out subscriptions whose entire delivery is already queued."""
    subscriptions = MeterSubscription.objects.filter(
        collection_id__in=feed_ids,
        active=True,
        connection__enabled=True,
        plant__current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    queued = EpiasCollectionJob.objects.filter(
        subscription_id=OuterRef(OuterRef("pk")),
        configuration_id=OuterRef(OuterRef("plant__current_configuration_id")),
        connection_revision=OuterRef(OuterRef("connection__revision")),
    ).exclude(status=EpiasJobStatus.SUPERSEDED)
    withdrawn = fully_withdrawn_editions(now)
    checks = (
        MeterRequirement.objects.filter(
            Q(status__in=OPEN) | admitted_requirement(),
            period__collection_id=OuterRef("collection_id"),
            period__period_end__gte=OuterRef("entry_floor_day"),
        )
        .exclude(receipt__edition_id__in=withdrawn)
        .exclude(Exists(queued.filter(requirement_id=OuterRef("pk"))))
    )
    # A withdrawal can uncover a held receipt or an earlier generation.
    admitted = MeterRequirement.objects.filter(admitted_requirement()).exclude(
        receipt__edition_id__in=withdrawn
    )
    answered = admitted.filter(period_id=OuterRef("pk"))
    held = (
        MeterPeriod.objects.filter(
            collection_id=OuterRef("collection_id"),
            period_end__gte=OuterRef("entry_floor_day"),
            latest_receipt__outcome=MeterReceiptOutcome.ADMITTED,
            latest_receipt__edition__publication__isnull=False,
        )
        .exclude(latest_receipt__edition_id__in=withdrawn)
        .exclude(
            Exists(
                queued.filter(requirement__isnull=True, receipt_id=OuterRef("latest_receipt_id"))
            )
        )
    )
    newer = admitted.filter(period_id=OuterRef("period_id"), generation__gt=OuterRef("generation"))
    checks = checks.filter(Q(status__in=OPEN) | ~Exists(newer))
    missing = subscriptions.filter(Exists(checks) | Exists(held.exclude(Exists(answered))))
    return set(missing.values_list("collection_id", flat=True))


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
        for sub in subs.iterator(chunk_size=100):
            config = cast(PlantConfiguration, sub.plant.current_configuration)
            if (
                private_start(sub, config).astimezone(TIMEZONE).date()
                <= requirement.period.period_end
            ):
                project_held(sub, now, requirement.pk)
        return

    # A new night normally has work for every subscriber. Go straight to the
    # locked decision, which also recovers gaps outside tonight's checks.
    due = MeterRequirement.objects.filter(
        period__collection_id=feed_id,
        period__period_end__gte=OuterRef("entry_floor_day"),
        status__in=OPEN,
        available_at=now,
    )
    for candidate in subs.annotate(due_now=Exists(due)).iterator(chunk_size=100):
        config = cast(PlantConfiguration, candidate.plant.current_configuration)
        if candidate.due_now or any(
            rows.exists()
            for rows in _missing_deliveries(candidate, candidate.connection, config, now)
        ):
            project_held(candidate, now)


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
    *,
    besides: Q = NOTHING,
) -> dict[int, set[date]]:
    """The days with a reading on its way, besides the requirements that a rule leaves out."""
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

    left_out = MeterRequirement.objects.filter(besides)
    # A shared reading that ends between the two reads becomes a private delivery, so it is read
    # first; the other order would miss it in both.
    public = MeterRequirement.objects.filter(
        ~Q(pk__in=left_out),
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
        ~Q(requirement__in=left_out),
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
    """The days whose reading is on its way and still changes what the plant holds."""
    by_link = batched_expected_meter_delivery_days(
        {configuration.plant_id: DeliveryWindow(configuration.pk, first, last)},
        {connection.plant_id: (connection, meter_period_start(connection))},
        now,
        besides=covered_by_settlement(now),
    )
    return frozenset(by_link.get(connection.pk, ()))
