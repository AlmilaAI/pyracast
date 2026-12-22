import logging
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, ItemsFailedError, isolate
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import (
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PlantIncident,
)
from pyracast.incidents.open_losses import unchanged_loss_state_revisions
from pyracast.incidents.operations import end_stop_from_production
from pyracast.incidents.stop_readings import StopReading, daylight_hours, read_stop
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.models import Plant, active_plant

PLANTS_PER_CYCLE = 10
RECHECK_AFTER = timedelta(days=1)

logger = logging.getLogger(__name__)


def check_open_stops(now: datetime) -> None:
    """Repeat the checks of open full stops that a write or the daily round left due."""
    due = Plant.objects.filter(active_plant(), next_stop_check_at__lte=now).order_by(
        "next_stop_check_at", "pk"
    )
    _check_each(list(due.values_list("pk", flat=True)[:PLANTS_PER_CYCLE]), now)


def check_changed_plant(*, plant_id: int, **_signal: object) -> None:
    """Settle the stop right after the write that may end it, before the next mail is composed."""
    with suppress(ItemsFailedError):
        _check_each([plant_id], timezone.now())


def _check_each(plant_ids: Sequence[int], now: datetime) -> None:
    isolate(
        plant_ids,
        lambda pk: claim_unless_contended("open_stop_check", pk, partial(_check, pk)),
        logger=logger,
        event="open_stop_check_failed",
        name=lambda pk: f"plant:{pk}",
        back_off=lambda pk: Plant.objects.filter(pk=pk).update(next_stop_check_at=now + BACK_OFF),
    )


@dataclass(frozen=True, slots=True)
class _Finding:
    reading: StopReading
    revision: IncidentRevision | None
    answered_on: date | None = None


def _check(plant_id: int) -> None:
    now = timezone.now()
    plant = (
        Plant.objects.filter(active_plant(), pk=plant_id)
        .select_related("region", "current_configuration")
        .first()
    )
    if plant is None:
        return
    # The readings are compared without a lock, so that neither a person nor the mail waits.
    finding = _find(plant, now)
    with transaction.atomic():
        _record(plant, finding, now)


def _record(read: Plant, finding: _Finding, now: datetime) -> None:
    plant = lock_plant_for_forecast(read.region.tenant_id, read.region_id, read.pk, nowait=True)
    # Whatever changed the stop or the readings meanwhile moved the due time and checks again.
    if plant is None or plant.next_stop_check_at != read.next_stop_check_at:
        return
    row = _open_stop(plant, lock=True)
    revision = finding.revision
    if (row and row.revision) != (revision and revision.revision):
        return
    next_check = None
    if row is not None and revision is not None:
        if finding.reading.resumed_at is not None:
            end_stop_from_production(plant, row, finding.reading.resumed_at)
        else:
            next_check = now + RECHECK_AFTER
            _rest_question(plant, revision, finding, now)
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=next_check)


def _rest_question(
    plant: Plant, revision: IncidentRevision, finding: _Finding, now: datetime
) -> None:
    """A measured standstill answers the question that a person would be asked."""
    if finding.reading.standing_at is None:
        return
    standing_on = finding.reading.standing_at.astimezone(ZoneInfo(plant.region.timezone)).date()
    if finding.answered_on is None or finding.answered_on < standing_on:
        OpenLossAnswer.objects.create(
            revision=revision, actor=None, answered_at=now, answered_on=standing_on
        )


def _open_stop(plant: Plant, *, lock: bool = False) -> PlantIncident | None:
    stops = PlantIncident.objects.filter(
        plant=plant,
        effect=OutageEffect.PLANT_STOPPED,
        ends_at__isnull=True,
        cancelled_at__isnull=True,
    )
    return (stops.select_for_update(nowait=True) if lock else stops).first()


def _find(plant: Plant, now: datetime) -> _Finding:
    row = _open_stop(plant)
    if row is None:
        return _Finding(StopReading(), None)
    revisions = list(IncidentRevision.objects.filter(incident=row).order_by("-revision"))
    configuration = plant.current_configuration
    if configuration is None:
        return _Finding(StopReading(), revisions[0])
    since, stated_at = _statement(row, revisions)
    return _Finding(
        read_stop(daylight_hours(plant, configuration, since, now), stated_at),
        revisions[0],
        OpenLossAnswer.objects.filter(
            revision__in=unchanged_loss_state_revisions(revisions)
        ).aggregate(latest=Max("answered_on"))["latest"],
    )


def _statement(
    row: PlantIncident, revisions: Sequence[IncidentRevision]
) -> tuple[datetime, datetime]:
    """From when readings speak about the stop, and when people last began to state it.

    A record that was reopened or became a full stop later counts from that statement: earlier
    production was known then. `revisions` run from the newest.
    """
    stated_at = revisions[0].created_at
    for revision in revisions[1:]:
        earlier = incident_evidence(revision)
        if earlier.ends_at is not None or not earlier.stops_plant:
            return max(row.starts_at, stated_at), stated_at
        stated_at = revision.created_at
    return row.starts_at, stated_at
