import logging
from collections.abc import Sequence
from datetime import datetime
from functools import partial
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, isolate
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import IncidentRevision, OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import unchanged_loss_state_revisions
from pyracast.incidents.operations import end_stop_from_production
from pyracast.incidents.stop_readings import StopReading, measured_daylight_hours, read_stop
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.models import Plant, active_plant

STOPS_PER_CYCLE = 10

logger = logging.getLogger(__name__)


def check_open_stops(now: datetime) -> None:
    """Compare each open full stop whose plant holds new readings with those readings."""
    due = list(
        PlantIncident.objects.filter(
            active_plant("plant__"),
            plant__current_configuration__isnull=False,
            production_check_due_at__lte=now,
        )
        .order_by("production_check_due_at", "pk")
        .values_list("pk", flat=True)[:STOPS_PER_CYCLE]
    )
    isolate(
        due,
        lambda pk: claim_unless_contended("open_stop_check", pk, partial(_check, pk)),
        logger=logger,
        event="open_stop_check_failed",
        name=lambda pk: f"incident:{pk}",
        back_off=lambda pk: PlantIncident.objects.filter(
            pk=pk, production_check_due_at__isnull=False
        ).update(production_check_due_at=now + BACK_OFF),
    )


@transaction.atomic
def _check(incident_id: int) -> None:
    plant_id, region_id, tenant_id = PlantIncident.objects.values_list(
        "plant_id", "plant__region_id", "plant__region__tenant_id"
    ).get(pk=incident_id)
    # Waiting here would hold up the whole dispatch cycle, and with it the mail.
    plant = lock_plant_for_forecast(tenant_id, region_id, plant_id, nowait=True)
    row = PlantIncident.objects.select_for_update(nowait=True).get(pk=incident_id)
    if plant is None or row.production_check_due_at is None:
        return
    now = timezone.now()
    revisions = list(IncidentRevision.objects.filter(incident=row).order_by("-revision"))
    reading, answered = _read(plant, row, revisions, now)
    if reading.resumed_at is not None:
        end_stop_from_production(plant, row, reading.resumed_at)
        return
    PlantIncident.objects.filter(pk=row.pk).update(production_check_due_at=None)
    if reading.standing_at is None:
        return
    standing_on = reading.standing_at.astimezone(ZoneInfo(plant.region.timezone)).date()
    if answered is None or answered.answered_on < standing_on:
        OpenLossAnswer.objects.create(
            revision=revisions[0], actor=None, answered_at=now, answered_on=standing_on
        )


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
