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
    dismissed: bool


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
        next_check = now + RECHECK_AFTER
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=next_check)


def _record_partials(plant: Plant, checks: Sequence[_PartialCheck], now: datetime) -> bool:
    """Persist or retract contradictions on open partial losses; return whether to recheck."""
    locked = {
        item.pk: item
        for item in PlantIncident.objects.select_for_update(nowait=True)
        .filter(
            plant=plant,
            effect__in=PARTIAL_EFFECTS,
            ends_at__isnull=True,
            cancelled_at__isnull=True,
        )
        .order_by("pk")
    }
    if not locked:
        return False
    open_by_incident = {
        row.incident_id: row
        for row in PartialLossContradiction.objects.select_for_update(nowait=True).filter(
            incident_id__in=locked,
            resolved_at__isnull=True,
        )
    }
    checked_by_id = {item.incident_id: item for item in checks}
    keep_checking = False
    for incident_id, live in locked.items():
        check = checked_by_id.get(incident_id)
        if check is None or live.revision != check.revision.revision:
            keep_checking = True
            continue
        existing = open_by_incident.get(incident_id)
        if check.dismissed:
            if existing is not None:
                existing.resolved_at = now
                existing.resolution = ContradictionResolution.RETRACTED
                existing.save(update_fields=("resolved_at", "resolution"))
            continue
        keep_checking = True
        detected = check.detected
        if detected is not None:
            if existing is None:
                PartialLossContradiction.objects.create(
                    plant=plant,
                    incident=live,
                    revision=check.revision,
                    starts_at=detected.starts_at,
                    ends_at=detected.ends_at,
                    peak_mw=detected.peak_mw,
                    remaining_cap_mw=detected.remaining_cap_mw,
                    recorded_stations_out_count=detected.recorded_stations_out_count,
                    detected_at=now,
                )
            elif (
                existing.starts_at != detected.starts_at
                or existing.ends_at != detected.ends_at
                or existing.peak_mw != detected.peak_mw
                or existing.remaining_cap_mw != detected.remaining_cap_mw
                or existing.recorded_stations_out_count != detected.recorded_stations_out_count
            ):
                existing.starts_at = detected.starts_at
                existing.ends_at = detected.ends_at
                existing.peak_mw = detected.peak_mw
                existing.remaining_cap_mw = detected.remaining_cap_mw
                existing.recorded_stations_out_count = detected.recorded_stations_out_count
                existing.save(
                    update_fields=(
                        "starts_at",
                        "ends_at",
                        "peak_mw",
                        "remaining_cap_mw",
                        "recorded_stations_out_count",
                    )
                )
        elif existing is not None:
            existing.resolved_at = now
            existing.resolution = ContradictionResolution.RETRACTED
            existing.save(update_fields=("resolved_at", "resolution"))
    return keep_checking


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


def _find_partials(plant: Plant, now: datetime) -> tuple[_PartialCheck, ...]:
    open_partials = list(
        PlantIncident.objects.filter(
            plant=plant,
            effect__in=PARTIAL_EFFECTS,
            ends_at__isnull=True,
            cancelled_at__isnull=True,
        ).order_by("pk")
    )
    if not open_partials:
        return ()
    by_incident: dict[int, list[IncidentRevision]] = {row.pk: [] for row in open_partials}
    max_rev = {row.pk: row.revision for row in open_partials}
    for rev in IncidentRevision.objects.filter(incident_id__in=by_incident).order_by(
        "incident_id", "-revision"
    ):
        if rev.revision <= max_rev[rev.incident_id]:
            by_incident[rev.incident_id].append(rev)
    suffix_by_incident = {
        pk: unchanged_loss_state_revisions(revs) for pk, revs in by_incident.items() if revs
    }
    suffix_rev_ids = [rev.pk for suffix in suffix_by_incident.values() for rev in suffix]
    dismissed_revs = set(
        PartialLossContradiction.objects.filter(
            revision_id__in=suffix_rev_ids,
            resolution=ContradictionResolution.DISMISSED,
        ).values_list("revision_id", flat=True)
    )
    dismissed_incidents = {
        pk
        for pk, suffix in suffix_by_incident.items()
        if any(rev.pk in dismissed_revs for rev in suffix)
    }
    undismissed = [row for row in open_partials if row.pk not in dismissed_incidents]
    configuration = plant.current_configuration
    detected = (
        detect_partial_contradictions(plant, configuration, undismissed, now)
        if configuration is not None and undismissed
        else {}
    )
    return tuple(
        _PartialCheck(
            incident_id=row.pk,
            revision=by_incident[row.pk][0],
            detected=detected.get(row.pk),
            dismissed=row.pk in dismissed_incidents,
        )
        for row in open_partials
        if by_incident[row.pk]
    )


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
