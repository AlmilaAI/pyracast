import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import partial
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Max, QuerySet
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, ItemsFailedError, isolate
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import (
    PARTIAL_EFFECTS,
    ContradictionResolution,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PartialLossContradiction,
    PlantIncident,
)
from pyracast.incidents.open_losses import unchanged_loss_state_revisions
from pyracast.incidents.operations import end_stop_from_production
from pyracast.incidents.partial_contradictions import (
    DetectedContradiction,
    detect_partial_contradictions,
)
from pyracast.incidents.stop_readings import StopReading, daylight_hours, read_stop
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.models import Plant, active_plant
from pyracast.plants.production import plant_today

PLANTS_PER_CYCLE = 10
RECHECK_AFTER = timedelta(days=1)

logger = logging.getLogger(__name__)


def check_open_stops(now: datetime) -> None:
    """Repeat the checks of open losses that a write or the daily round left due."""
    due = Plant.objects.filter(active_plant(), next_stop_check_at__lte=now).order_by(
        "next_stop_check_at", "pk"
    )
    _check_each(list(due.values_list("pk", flat=True)[:PLANTS_PER_CYCLE]), now)


def check_changed_plant(plant_id: int) -> None:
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
class _PartialCheck:
    incident_id: int
    revision: IncidentRevision
    detected: DetectedContradiction | None


@dataclass(frozen=True, slots=True)
class _Finding:
    reading: StopReading
    revision: IncidentRevision | None
    answered_on: date | None = None
    partials: tuple[_PartialCheck, ...] = ()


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
    if _record_partials(plant, finding.partials, now):
        # At midnight today's readings become a completed day, in time for the morning email.
        midnight = local_day_bounds(plant_today(plant, now), plant.region.timezone)[1]
        next_check = min(midnight, now + RECHECK_AFTER)
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=next_check)


def _record_partials(plant: Plant, checks: Sequence[_PartialCheck], now: datetime) -> bool:
    """Persist or retract contradictions on open partial losses; return whether to recheck."""
    locked = {row.pk: row for row in _open_partials(plant).select_for_update(nowait=True)}
    if not locked:
        return False
    # Read under the lock: a person may have answered while the readings were compared.
    asked = locked.keys() - _dismissed(_revisions(locked))
    for check in checks:
        if check.incident_id in asked and (
            locked[check.incident_id].revision == check.revision.revision
        ):
            _record_contradiction(plant, check, now)
    return bool(asked)


def _record_contradiction(plant: Plant, check: _PartialCheck, now: datetime) -> None:
    if check.detected is None:
        PartialLossContradiction.objects.filter(
            incident_id=check.incident_id, resolved_at__isnull=True
        ).update(resolved_at=now, resolution=ContradictionResolution.RETRACTED)
        return
    evidence = asdict(check.detected)
    PartialLossContradiction.objects.update_or_create(
        incident_id=check.incident_id,
        resolved_at=None,
        defaults=evidence,
        create_defaults={
            **evidence,
            "plant": plant,
            "revision": check.revision,
            "detected_at": now,
        },
    )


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


def _open_partials(plant: Plant) -> QuerySet[PlantIncident]:
    return PlantIncident.objects.filter(
        plant=plant,
        effect__in=PARTIAL_EFFECTS,
        ends_at__isnull=True,
        cancelled_at__isnull=True,
    ).order_by("pk")


def _revisions(incident_ids: Iterable[int]) -> dict[int, list[IncidentRevision]]:
    """Each outage's revisions since a person stated its present loss, from the newest."""
    by_incident: defaultdict[int, list[IncidentRevision]] = defaultdict(list)
    for revision in IncidentRevision.objects.filter(incident_id__in=incident_ids).order_by(
        "incident_id", "-revision"
    ):
        by_incident[revision.incident_id].append(revision)
    return {
        pk: list(unchanged_loss_state_revisions(revisions)) for pk, revisions in by_incident.items()
    }


def _dismissed(revisions: Mapping[int, Sequence[IncidentRevision]]) -> set[int]:
    """The losses whose contradiction a person has answered with "none is back"."""
    return set(
        PartialLossContradiction.objects.filter(
            revision__in=[row for suffix in revisions.values() for row in suffix],
            resolution=ContradictionResolution.DISMISSED,
        ).values_list("incident_id", flat=True)
    )


def _find_partials(plant: Plant, now: datetime) -> tuple[_PartialCheck, ...]:
    configuration = plant.current_configuration
    open_partials = list(_open_partials(plant))
    if configuration is None or not open_partials:
        return ()
    revisions = _revisions(row.pk for row in open_partials)
    detected = detect_partial_contradictions(
        plant,
        configuration,
        open_partials,
        {pk: suffix[-1].created_at for pk, suffix in revisions.items()},
        now,
    )
    return tuple(_PartialCheck(pk, suffix[0], detected.get(pk)) for pk, suffix in revisions.items())


def _find(plant: Plant, now: datetime) -> _Finding:
    partials = _find_partials(plant, now)
    row = _open_stop(plant)
    if row is None:
        return _Finding(StopReading(), None, partials=partials)
    revisions = list(IncidentRevision.objects.filter(incident=row).order_by("-revision"))
    configuration = plant.current_configuration
    if configuration is None:
        return _Finding(StopReading(), revisions[0], partials=partials)
    since, stated_at = _statement(row, revisions)
    return _Finding(
        read_stop(daylight_hours(plant, configuration, since, now), stated_at),
        revisions[0],
        OpenLossAnswer.objects.filter(
            revision__in=unchanged_loss_state_revisions(revisions)
        ).aggregate(latest=Max("answered_on"))["latest"],
        partials=partials,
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
