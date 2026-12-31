import logging
from datetime import datetime, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import Exists, F, OuterRef
from django.utils import timezone

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.collection_window import nightly_window
from pyracast.metering.collection_models import (
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
)
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSourceKind,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.requirements import planned_nights, schedule_night
from pyracast.metering.subscriptions import (
    begun_later,
    ensure_subscriptions,
    feeds_missing_projections,
    read_from,
    reconcile_projections,
)
from pyracast.plants.operations import configuration_is_current
from pyracast.plants.past_start import earliest_learning_start, learning_start

__all__ = [
    "enqueue_due_epias_jobs",
    "enqueue_initial_backfill",
    "enqueue_settlement_backfill",
    "ensure_region_metering",
    "follow_the_first_past_day",
    "provider_plant",
    "record_knowledge",
]

logger = logging.getLogger(__name__)
# Every event projects its own feed at once; the sweep only recovers a delivery that was missed.
# A feed answered just now is swept without waiting for its turn, so a worker that stopped before
# delivering yesterday's production does not cost the morning forecast that reading.
SWEEP_TURNS = 10
JUST_ANSWERED = timedelta(minutes=5)
_deferrals = Deferrals(BACK_OFF)
_extension_deferrals = Deferrals(BACK_OFF)


def _open_night(zone: str, now: datetime) -> tuple[datetime, datetime] | None:
    window = nightly_window(now.astimezone(ZoneInfo(zone)).date(), zone)
    return window if window is not None and window[0] <= now < window[1] else None


def provider_plant(connection: EpiasConnection, kind: str) -> dict[str, object]:
    return {
        "id": connection.settlement_plant_id
        if kind == EpiasSourceKind.SETTLEMENT_INJECTION
        else connection.provider_plant_id,
        "eic": connection.eic,
        "name": connection.name,
        "short_name": "",
    }


def ensure_region_metering(region_id: int, now: datetime, *, suspended: bool = False) -> None:
    links = list(
        EpiasConnection.objects.select_for_update(of=("self",))
        .select_related("plant__current_configuration")
        .filter(plant__region_id=region_id, enabled=True)
        .order_by("pk")
    )
    if suspended:
        for link in links:
            link.supersede_open_jobs()
        return
    ensure_subscriptions(links, now)


def _scheduled_now(requirements: list[int], now: datetime) -> bool:
    return bool(requirements) and (
        MeterRequirement.objects.filter(pk__in=requirements, available_at=now).exists()
    )


def enqueue_initial_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    config = connection.plant.current_configuration
    if (
        not connection.enabled
        or config is None
        or max(connection.updated_at, config.created_at) > now
    ):
        return []
    subs = ensure_subscriptions([connection], now)
    return list(
        EpiasCollectionJob.objects.filter(
            connection=connection,
            configuration=config,
            connection_revision=connection.revision,
            subscription__in=subs,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def follow_the_first_past_day(now: datetime) -> None:
    """Asks for the months that an earlier first past day adds to the meters already read."""
    if not begun_later(earliest_learning_start()).exists():
        return
    first = learning_start()
    feeds = (
        begun_later(first)
        .exclude(collection__in=_extension_deferrals.active(now))
        .order_by("collection_id")
        .values_list("collection_id", flat=True)
        .distinct()
    )

    def extend(feed_id: int) -> None:
        read_from(first, feed_id, now)
        reconcile_projections(feed_id, now)

    isolate(
        list(feeds),
        extend,
        logger=logger,
        event="metering_collection_failed",
        name=lambda feed_id: f"collection:{feed_id}",
        back_off=lambda feed_id: _extension_deferrals.defer(feed_id, now),
    )


def enqueue_due_epias_jobs(*, now: datetime | None = None, turn: int | None = None) -> list[int]:
    now = now or timezone.now()
    if now.utcoffset() is None:
        raise ValidationError("An aware timestamp is required.")
    just_answered = MeterPeriod.objects.filter(
        collection=OuterRef("pk"), latest_checked_at__gt=now - JUST_ANSWERED
    )
    feeds = list(
        MeterCollection.objects.filter(status="active")
        .exclude(pk__in=_deferrals.active(now))
        .annotate(answered=Exists(just_answered))
        .order_by("pk")
    )
    planned = planned_nights([feed.pk for feed in feeds], now)
    swept = {
        feed.pk for feed in feeds if turn is None or feed.answered or feed.pk % SWEEP_TURNS == turn
    }

    missing = feeds_missing_projections(swept, now) if swept else set()

    def queue_due(feed: MeterCollection) -> list[int]:
        identifiers = planned(feed)
        project = feed.pk in missing
        if identifiers is None:
            identifiers = schedule_night(feed.pk, now)
            project = feed.pk in swept or _scheduled_now(identifiers, now)
        if project:
            reconcile_projections(feed.pk, now)
        return identifiers

    batches = isolate(
        feeds,
        queue_due,
        logger=logger,
        event="metering_collection_failed",
        name=lambda feed: f"collection:{feed.pk}",
        back_off=lambda feed: _deferrals.defer(feed.pk, now),
    )
    requirements = list(chain.from_iterable(batches))
    return list(
        EpiasCollectionJob.objects.filter(
            requirement_id__in=requirements,
            subscription__active=True,
            connection_revision=F("connection__revision"),
            configuration_id=F("plant__current_configuration_id"),
        )
        .order_by("source_kind", "-target_date", "pk")
        .values_list("pk", flat=True)
    )


def enqueue_settlement_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    configuration = connection.plant.current_configuration
    if (
        configuration is None
        or not settlement_collection_eligible(connection)
        or not configuration_is_current(configuration)
    ):
        return []
    before = set(
        EpiasCollectionJob.objects.filter(
            connection=connection,
            configuration=configuration,
            connection_revision=connection.revision,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .values_list("pk", flat=True)
    )
    jobs = enqueue_initial_backfill(connection, now)
    return list(
        EpiasCollectionJob.objects.filter(
            pk__in=jobs, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .exclude(pk__in=before)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
