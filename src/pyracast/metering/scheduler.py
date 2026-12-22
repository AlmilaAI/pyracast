import logging
from datetime import datetime
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import F
from django.utils import timezone

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.collection_window import nightly_window
from pyracast.metering.collection_models import (
    CheckReason,
    MeterCollection,
    MeterSubscription,
)
from pyracast.metering.meter_periods import settlement_collection_eligible
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSourceKind,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge
from pyracast.metering.requirements import schedule_night
from pyracast.metering.subscriptions import ensure_subscriptions, reconcile_projections
from pyracast.plants.models import PlantConfiguration
from pyracast.plants.operations import configuration_is_current

__all__ = [
    "enqueue_connection",
    "enqueue_due_epias_jobs",
    "enqueue_initial_backfill",
    "enqueue_settlement_backfill",
    "ensure_region_metering",
    "provider_plant",
    "record_knowledge",
    "repair_connection",
]

logger = logging.getLogger(__name__)
# Every event projects its own feed at once; the sweep only recovers a delivery that was missed.
SWEEP_TURNS = 10
_deferrals = Deferrals(BACK_OFF)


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


def _queue_due(feed_id: int, now: datetime, *, turn: int | None = None) -> list[int]:
    identifiers = schedule_night(feed_id, now)
    if turn is None or feed_id % SWEEP_TURNS == turn:
        reconcile_projections(feed_id, now)
    return identifiers


def enqueue_connection(
    connection: EpiasConnection, now: datetime, *, initial: bool = False
) -> list[int]:
    config = connection.plant.current_configuration
    if (
        not connection.enabled
        or config is None
        or max(connection.updated_at, config.created_at) > now
    ):
        return []
    if initial:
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
    return _night_jobs(connection, now, repair=False)


def _night_jobs(connection: EpiasConnection, now: datetime, *, repair: bool) -> list[int]:
    requirements = []
    for feed_id in (
        MeterSubscription.objects.filter(connection=connection, active=True)
        .order_by("collection_id")
        .values_list("collection_id", flat=True)
    ):
        requirements.extend(_queue_due(feed_id, now))
    return list(
        EpiasCollectionJob.objects.filter(
            connection=connection,
            connection_revision=connection.revision,
            requirement_id__in=requirements,
            requirement__reason__in=(CheckReason.REPAIR,)
            if repair
            else (CheckReason.INITIAL, CheckReason.REOPEN, CheckReason.NIGHTLY),
        )
        .order_by("source_kind", "-target_date")
        .values_list("pk", flat=True)
    )


def repair_connection(
    connection: EpiasConnection, configuration: PlantConfiguration, now: datetime
) -> list[int]:
    if not configuration_is_current(configuration):
        return []
    return _night_jobs(connection, now, repair=True)


def enqueue_due_epias_jobs(*, now: datetime | None = None, turn: int | None = None) -> list[int]:
    now = now or timezone.now()
    if now.utcoffset() is None:
        raise ValidationError("An aware timestamp is required.")
    feeds = list(
        MeterCollection.objects.filter(status="active")
        .exclude(pk__in=_deferrals.active(now))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    batches = isolate(
        feeds,
        partial(_queue_due, now=now, turn=turn),
        logger=logger,
        event="metering_collection_failed",
        name=lambda pk: f"collection:{pk}",
        back_off=lambda pk: _deferrals.defer(pk, now),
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
    jobs = enqueue_connection(connection, now, initial=True)
    return list(
        EpiasCollectionJob.objects.filter(
            pk__in=jobs, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
        )
        .exclude(status=EpiasJobStatus.SUPERSEDED)
        .exclude(pk__in=before)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def enqueue_initial_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    return enqueue_connection(connection, now, initial=True)
