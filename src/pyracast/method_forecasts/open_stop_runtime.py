import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import (
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PlantIncident,
)
from pyracast.incidents.open_losses import unchanged_loss_state_revisions
from pyracast.incidents.operations import end_stop_from_production
from pyracast.incidents.stop_readings import StopReading, measured_daylight_hours, read_stop
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.models import Plant, active_plant

PLANTS_PER_CYCLE = 10
RECHECK_AFTER = timedelta(days=1)

logger = logging.getLogger(__name__)


def check_open_stops(now: datetime) -> None:
    """Compare the open full stop of each plant that is due with the plant's readings."""
    due = list(
        Plant.objects.filter(active_plant(), next_stop_check_at__lte=now)
        .order_by("next_stop_check_at", "pk")
        .values_list("pk", flat=True)[:PLANTS_PER_CYCLE]
    )
    isolate(
        due,
        lambda pk: claim_unless_contended("open_stop_check", pk, partial(_check, pk)),
        logger=logger,
        event="open_stop_check_failed",
        name=lambda pk: f"plant:{pk}",
        back_off=lambda pk: Plant.objects.filter(pk=pk).update(next_stop_check_at=now + BACK_OFF),
    )


@transaction.atomic
def _check(plant_id: int) -> None:
    region_id, tenant_id = Plant.objects.values_list("region_id", "region__tenant_id").get(
        pk=plant_id
    )
    # Waiting here would hold up the whole dispatch cycle, and with it the mail.
    plant = lock_plant_for_forecast(tenant_id, region_id, plant_id, nowait=True)
    if plant is None:
        return
    now = timezone.now()
    row = (
        PlantIncident.objects.select_for_update(nowait=True)
        .filter(
            plant=plant,
            effect=OutageEffect.PLANT_STOPPED,
            ends_at__isnull=True,
            cancelled_at__isnull=True,
        )
        .first()
    )
    still_open = row is not None and not _ended(plant, row, now)
    # Every write of a stop and every new reading brings the next check forward.
    Plant.objects.filter(pk=plant.pk).update(
        next_stop_check_at=now + RECHECK_AFTER if still_open else None
    )


def _ended(plant: Plant, row: PlantIncident, now: datetime) -> bool:
    """Whether the readings ended the stop; a measured standstill answers its question instead."""
    revisions = list(IncidentRevision.objects.filter(incident=row).order_by("-revision"))
    reading, answered = _read(plant, row, revisions, now)
    if reading.resumed_at is not None:
        end_stop_from_production(plant, row, reading.resumed_at)
        return True
    if reading.standing_at is not None:
        standing_on = reading.standing_at.astimezone(ZoneInfo(plant.region.timezone)).date()
        if answered is None or answered.answered_on < standing_on:
            OpenLossAnswer.objects.create(
                revision=revisions[0], actor=None, answered_at=now, answered_on=standing_on
            )
    return False


def _read(
    plant: Plant, row: PlantIncident, revisions: Sequence[IncidentRevision], now: datetime
) -> tuple[StopReading, OpenLossAnswer | None]:
    configuration = plant.current_configuration
    if configuration is None:
        return StopReading(), None
    answers = OpenLossAnswer.objects.filter(
        revision__in=unchanged_loss_state_revisions(revisions)
    ).order_by("-answered_on", "-pk")
    stated_at, reopened = _statement(revisions)
    since = max(stated_at, row.starts_at) if reopened else row.starts_at
    hours = measured_daylight_hours(plant, configuration, since, now)
    return read_stop(hours, max(stated_at, row.starts_at)), answers.first()


def _statement(revisions: Sequence[IncidentRevision]) -> tuple[datetime, bool]:
    """When people last began to say the plant stands still, and whether that reopened an
    ended stop; `revisions` run from the newest."""
    stated_at = revisions[0].created_at
    for revision in revisions[1:]:
        earlier = incident_evidence(revision)
        if earlier.ends_at is not None or not earlier.stops_plant:
            return stated_at, earlier.ends_at is not None
        stated_at = revision.created_at
    return stated_at, False
