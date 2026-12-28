import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from functools import partial
from itertools import takewhile
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Max, Min, Q, QuerySet
from django.utils import timezone

from pyracast.background.claims import claim_unless_contended
from pyracast.background.failures import BACK_OFF, ItemsFailedError, isolate
from pyracast.incidents.evidence import incident_evidence
from pyracast.incidents.models import (
    EQUIPMENT_EFFECTS,
    ContradictionResolution,
    IncidentRevision,
    OpenLossAnswer,
    OutageEffect,
    PartialLossContradiction,
    PlantIncident,
)
from pyracast.incidents.open_losses import (
    END_WATCHED_FOR,
    meter_may_move,
    stated_as_estimate,
    stated_before_its_end,
    unchanged_loss_state_revisions,
)
from pyracast.incidents.operations import move_end_from_production, whole_plant_outages_from
from pyracast.incidents.partial_contradictions import (
    DetectedContradiction,
    detect_partial_contradictions,
)
from pyracast.incidents.stop_readings import (
    AfterEnd,
    DaylightHour,
    StopReading,
    daylight_hours,
    hours_after_end,
    read_after_end,
    read_stop,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.runtime import lock_plant_for_forecast
from pyracast.plants.models import Plant, PlantConfiguration, active_plant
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
class _RunningCheck:
    """A full stop that lasts until its readings or a person end it."""

    revision: IncidentRevision
    reading: StopReading
    answered_on: date | None

    @property
    def moves_end(self) -> bool:
        return self.reading.resumed_at is not None


@dataclass(frozen=True, slots=True)
class _EndCheck:
    """A stated end that has come; no reading of it means that the hours after it still lack."""

    revision: IncidentRevision
    reading: AfterEnd | None

    @property
    def moves_end(self) -> bool:
        return self.reading is not None and self.reading.stood


@dataclass(frozen=True, slots=True)
class _Finding:
    # By id, the full stops whose end the meter may move, with their revision.
    stops: Mapping[int, int]
    checks: tuple[_RunningCheck | _EndCheck, ...]
    # An end that moves decides about the later stops too, so they wait for the next check.
    all_checked: bool
    partials: tuple[_PartialCheck, ...]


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
    locked = {row.pk: row for row in _movable_stops(plant, now, lock=True)}
    if {pk: row.revision for pk, row in locked.items()} != finding.stops:
        return
    settled = [
        _record_running(plant, locked[check.revision.incident_id], check, now)
        if isinstance(check, _RunningCheck)
        else _record_end(plant, locked[check.revision.incident_id], check, now)
        for check in finding.checks
    ]
    next_check = None
    if not all(settled) or any(row.ends_at and row.ends_at > now for row in locked.values()):
        next_check = now + RECHECK_AFTER
    if _record_partials(plant, finding.partials, now) or _partials_ahead(plant, now):
        # At midnight today's readings become a completed day, in time for the morning email.
        midnight = local_day_bounds(plant_today(plant, now), plant.region.timezone)[1]
        next_check = min(midnight, now + RECHECK_AFTER)
    if not finding.all_checked:
        next_check = now
    Plant.objects.filter(pk=plant.pk).update(next_stop_check_at=next_check)


def _record_running(plant: Plant, row: PlantIncident, check: _RunningCheck, now: datetime) -> bool:
    """Whether the meter has nothing more to say about the stop."""
    if check.reading.resumed_at is not None:
        move_end_from_production(plant, row, check.reading.resumed_at)
        return True
    if row.ends_at is None:
        _rest_question(plant, check, now)
    return False


def _record_end(plant: Plant, row: PlantIncident, check: _EndCheck, now: datetime) -> bool:
    if check.reading is None:
        return False
    if check.reading.stood:
        move_end_from_production(plant, row, check.reading.resumed_at)
        return check.reading.resumed_at is not None
    OpenLossAnswer.objects.create(
        revision=check.revision, actor=None, answered_at=now, answered_on=plant_today(plant, now)
    )
    return True


def _record_partials(plant: Plant, checks: Sequence[_PartialCheck], now: datetime) -> bool:
    """Persist or retract contradictions on open partial losses; return whether to recheck."""
    locked = {row.pk: row for row in _open_partials(plant, now).select_for_update(nowait=True)}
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


def _rest_question(plant: Plant, check: _RunningCheck, now: datetime) -> None:
    """A measured standstill answers the question that a person would be asked."""
    if check.reading.standing_at is None:
        return
    standing_on = check.reading.standing_at.astimezone(ZoneInfo(plant.region.timezone)).date()
    if check.answered_on is None or check.answered_on < standing_on:
        OpenLossAnswer.objects.create(
            revision=check.revision, actor=None, answered_at=now, answered_on=standing_on
        )


def _movable_stops(plant: Plant, now: datetime, *, lock: bool = False) -> list[PlantIncident]:
    stops = PlantIncident.objects.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=now - END_WATCHED_FOR),
        plant=plant,
        effect=OutageEffect.PLANT_STOPPED,
        cancelled_at__isnull=True,
    ).order_by("starts_at", "pk")
    rows = stops.select_for_update(nowait=True) if lock else stops
    return [row for row in rows if meter_may_move(row, now)]


def _unended_partials(plant: Plant, now: datetime) -> QuerySet[PlantIncident]:
    return PlantIncident.objects.filter(
        Q(ends_at__isnull=True) | Q(ends_at__gt=now),
        plant=plant,
        effect__in=EQUIPMENT_EFFECTS,
        cancelled_at__isnull=True,
    )


def _open_partials(plant: Plant, now: datetime) -> QuerySet[PlantIncident]:
    return _unended_partials(plant, now).filter(starts_at__lte=now).order_by("pk")


def _partials_ahead(plant: Plant, now: datetime) -> bool:
    return _unended_partials(plant, now).filter(starts_at__gt=now).exists()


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
    open_partials = list(_open_partials(plant, now))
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
    stops = _movable_stops(plant, now)
    checks, all_checked = _check_stops(plant, stops, now)
    return _Finding(
        {row.pk: row.revision for row in stops}, checks, all_checked, _find_partials(plant, now)
    )


def _check_stops(
    plant: Plant, stops: Sequence[PlantIncident], now: datetime
) -> tuple[tuple[_RunningCheck | _EndCheck, ...], bool]:
    """The checks up to the first that moves an end, and whether no stop is left after it."""
    configuration = plant.current_configuration
    if configuration is None:
        return (), True
    checks: list[_RunningCheck | _EndCheck] = []
    for count, row in enumerate(stops, start=1):
        check = _check_stop(plant, configuration, row, now)
        if check is not None:
            checks.append(check)
            if check.moves_end:
                return tuple(checks), count == len(stops)
    return tuple(checks), True


def _check_stop(
    plant: Plant, configuration: PlantConfiguration, row: PlantIncident, now: datetime
) -> _RunningCheck | _EndCheck | None:
    estimated = stated_as_estimate(row.starts_at, row.created_at)
    if row.ends_at is None or row.ends_at > now:
        if row.ends_at is None or estimated:
            return _check_running(plant, configuration, row, now)
        return None
    if _is_settled(row):
        return None
    if estimated:
        # Read first as it would have been before the end came, however late the readings arrive.
        running = _check_running(plant, configuration, row, now, until=row.ends_at)
        if running.moves_end:
            return running
    return _check_end(plant, configuration, row, row.ends_at, now)


def _check_running(
    plant: Plant,
    configuration: PlantConfiguration,
    row: PlantIncident,
    now: datetime,
    until: datetime | None = None,
) -> _RunningCheck:
    revisions = _all_revisions(row)
    since, stated_at = _statement(row, revisions)
    answers = OpenLossAnswer.objects.filter(revision__in=unchanged_loss_state_revisions(revisions))
    return _RunningCheck(
        revisions[0],
        read_stop(
            _begun_before(until or now, daylight_hours(plant, configuration, since, now)),
            stated_at,
        ),
        answers.aggregate(latest=Max("answered_on"))["latest"],
    )


def _begun_before(moment: datetime, hours: Iterable[DaylightHour]) -> Iterator[DaylightHour]:
    return takewhile(lambda hour: hour.starts_at < moment, hours)


def _is_settled(row: PlantIncident) -> bool:
    """Whether somebody has already told how the stop ended."""
    suffix = unchanged_loss_state_revisions(_all_revisions(row))
    return (
        not stated_before_its_end(row, suffix)
        or OpenLossAnswer.objects.filter(revision__in=suffix).exists()
    )


def _check_end(
    plant: Plant,
    configuration: PlantConfiguration,
    row: PlantIncident,
    ends_at: datetime,
    now: datetime,
) -> _EndCheck | None:
    """None where another record of the whole plant tells what followed."""
    others = whole_plant_outages_from(row)
    if configuration.measurement_basis == "net_export":
        others |= PlantIncident.objects.filter(
            Q(ends_at__isnull=True) | Q(ends_at__gt=ends_at),
            plant_id=plant.pk,
            starts_at__lt=now,
            cancelled_at__isnull=True,
            grid_limit_mw=0,
        )
    # Opened again, this one would run into every stop that was recorded as seen.
    if others.filter(planned=False, grid_limit_mw__isnull=True).exists():
        return None
    next_plan = others.filter(Q(ends_at__gt=ends_at) | Q(grid_limit_mw=0)).aggregate(
        first=Min("starts_at")
    )["first"]
    until = min(now, next_plan or now)
    if until <= ends_at:
        return None
    hours = hours_after_end(plant, configuration, ends_at, now)
    return _EndCheck(_all_revisions(row)[0], read_after_end(_begun_before(until, hours)))


def _all_revisions(row: PlantIncident) -> list[IncidentRevision]:
    return list(IncidentRevision.objects.filter(incident=row).order_by("-revision"))


def _statement(
    row: PlantIncident, revisions: Sequence[IncidentRevision]
) -> tuple[datetime, datetime]:
    """From when readings speak about the stop, and when people last began to state it.

    A record that became a full stop later, or whose end somebody changed, counts from that
    statement: earlier production was known then. One that the meter reopened counts from the end
    it had. `revisions` run from the newest.
    """
    newer = revisions[0]
    for revision in revisions[1:]:
        earlier = incident_evidence(revision)
        if earlier.ends_at != row.ends_at or not earlier.stops_plant:
            ended_at = earlier.ends_at if newer.actor_id is None else None
            since = ended_at or newer.created_at
            return max(row.starts_at, since), newer.created_at
        newer = revision
    return row.starts_at, newer.created_at
