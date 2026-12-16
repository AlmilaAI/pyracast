import logging
from datetime import datetime, timedelta
from functools import partial
from itertools import chain
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.collection_window import nightly_window
from pyracast.metering.collection_models import (
    CheckReason,
    MeterCollection,
    MeterSubscription,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSourceKind,
)
from pyracast.metering.requirements import schedule_night
from pyracast.metering.subscriptions import ensure_subscriptions, project_held
from pyracast.plants.models import PlantConfiguration, active_plant
from pyracast.plants.operations import configuration_is_current
from pyracast.regions.models import approved_at_current_revision

SETTLEMENT_RECHECK = timedelta(days=1)

logger = logging.getLogger(__name__)
_deferrals = Deferrals(BACK_OFF)


def _open_night(zone: str, now: datetime) -> tuple[datetime, datetime] | None:
    window = nightly_window(now.astimezone(ZoneInfo(zone)).date(), zone)
    return window if window is not None and window[0] <= now < window[1] else None


def _daily_window(connection: EpiasConnection, now: datetime) -> tuple[datetime, datetime] | None:
    window = _open_night(connection.plant.region.timezone, now)
    if window is None or window[0] < connection.updated_at:
        return None
    return window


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


def _queue_due(feed_id: int, now: datetime) -> list[int]:
    identifiers = schedule_night(feed_id, now)
    for sub_id in MeterSubscription.objects.filter(collection_id=feed_id, active=True).values_list(
        "pk", flat=True
    ):
        project_held(sub_id, now)
    return identifiers


@transaction.atomic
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
    for feed_id in MeterSubscription.objects.filter(connection=connection, active=True).values_list(
        "collection_id", flat=True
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


def enqueue_due_epias_jobs(*, now: datetime | None = None) -> list[int]:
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
        partial(_queue_due, now=now),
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


def settlement_check_due(connection: EpiasConnection, now: datetime) -> bool:
    configuration = connection.plant.current_configuration
    return (
        configuration is not None
        and _settlement_window_due(connection, now)
        and configuration_is_current(configuration)
    )


def _settlement_window_due(connection: EpiasConnection, now: datetime) -> bool:
    return (
        connection.enabled
        and connection.settlement_plant_id is None
        and (
            connection.settlement_checked_at is None
            or connection.settlement_checked_at <= now - SETTLEMENT_RECHECK
        )
        and _daily_window(connection, now) is not None
    )


def due_settlement_connections(now: datetime, limit: int) -> list[EpiasConnection]:
    rows = EpiasConnection.objects.filter(
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
        Q(settlement_checked_at__isnull=True)
        | Q(settlement_checked_at__lte=now - SETTLEMENT_RECHECK),
        enabled=True,
        settlement_plant_id__isnull=True,
        plant__current_configuration__region_revision=F("plant__region__approved_revision"),
        plant__current_configuration__region_id=F("plant__region_id"),
        plant__current_configuration__plant_id=F("plant_id"),
    )
    zones = rows.order_by().values_list("plant__region__timezone", flat=True).distinct()
    active_windows = Q()
    for zone in zones:
        window = _open_night(zone, now)
        if window is not None:
            active_windows |= Q(plant__region__timezone=zone, updated_at__lte=window[0])
    if not active_windows:
        return []
    return list(
        rows.filter(active_windows)
        .select_related("plant__region", "plant__current_configuration")
        .order_by(Coalesce(F("settlement_checked_at") + SETTLEMENT_RECHECK, "updated_at"), "pk")[
            :limit
        ]
    )


def settlement_candidate(now: datetime) -> tuple[datetime, int] | None:
    candidates = due_settlement_connections(now, 1)
    if not candidates:
        return None
    row = candidates[0]
    due_at = (
        row.settlement_checked_at + SETTLEMENT_RECHECK
        if row.settlement_checked_at
        else row.updated_at
    )
    return due_at, row.pk


def enqueue_settlement_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    if connection.settlement_plant_id is None:
        return []
    jobs = enqueue_connection(connection, now, initial=True)
    return list(
        EpiasCollectionJob.objects.filter(
            pk__in=jobs, source_kind=EpiasSourceKind.SETTLEMENT_INJECTION
        ).values_list("pk", flat=True)
    )


def enqueue_initial_backfill(connection: EpiasConnection, now: datetime) -> list[int]:
    return enqueue_connection(connection, now, initial=True)
