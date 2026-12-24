from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from django.db.models import Q

from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.incidents.models import PARTIAL_EFFECTS, WHOLE_PLANT_EFFECTS, IncidentRevision
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.forecast_update_scope import (
    FORECAST_UPDATE_MAX_ATTEMPTS,
    assess_plant_calls,
    call_key_for_issue,
    change_introducing_time,
)
from pyracast.method_forecasts.inputs import pinned_ids
from pyracast.method_forecasts.issued_days import (
    ForwardIdentity,
    PinnedDay,
    forward_identity,
    pinned_days,
)
from pyracast.plants.display_units import DisplayUnits, plant_display_units, round_energy_decimal
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.method_outlook import overlay_method_figure
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueVersion,
    Plant,
)
from pyracast.plants.plan_source import GateWindow

from .delivery_ends import MAY_HAVE_ARRIVED
from .models import (
    ForecastUpdateMailReason as Reason,
)
from .models import (
    ForecastUpdates,
    ReminderSchedule,
)
from .models import (
    NotificationDelivery as Delivery,
)
from .models import (
    PreparedMessageKind as Kind,
)
from .preparation import overlay_record_signature
from .presentation import (
    OUTAGES_UNCHECKED_SINCE,
    ReportDay,
    day_from_payloads,
    figure,
    hourly_decimal_values,
)

DAY = timedelta(days=1)
_LEFT_WITHOUT_OUTAGES = Q(
    **{f"prepared_message__report_context__{OUTAGES_UNCHECKED_SINCE}__isnull": False}
)


@dataclass(frozen=True, slots=True)
class UpdateAssessmentKey:
    gate: str
    updates: str
    region_revision: int
    anchor_id: int
    anchor_marker: datetime | None
    kind: str
    complete: bool | None
    issue_id: int | None
    version_id: int | None
    overlay_ids: tuple[int, ...]
    open_due_since: datetime | None
    dirty_since: datetime | None
    measurement_basis: str
    interval: int
    units: DisplayUnits
    zone: str


@dataclass(frozen=True, slots=True)
class Evidence:
    key: UpdateAssessmentKey
    plant: Plant
    anchor: Delivery
    at: datetime

    def unchanged(self) -> bool:
        anchor, key = self.anchor, self.key
        return (
            key.kind != Kind.UNAVAILABLE
            and key.complete is True
            and anchor.tomorrow_served_minutes is not None
            and anchor.tomorrow_overlay_revision_ids is not None
            and (
                anchor.method_issue_id,
                anchor.method_issue_version_id,
                tuple(anchor.tomorrow_overlay_revision_ids),
            )
            == (key.issue_id, key.version_id, key.overlay_ids)
            and key.open_due_since is None
            and key.dirty_since is None
        )


@dataclass(frozen=True, slots=True)
class Assessment:
    key: UpdateAssessmentKey
    changed_at: datetime | None = None
    reason: str = ""


def day_deliveries(schedule: ReminderSchedule, day: date) -> Q:
    start, end = local_day_bounds(day - DAY, schedule.region.timezone)
    return Q(schedule=schedule) & (
        Q(target_date=day)
        | Q(gate="", scheduled_for__gte=start, scheduled_for__lt=end)
        | Q(gate="", method_issue__target_date=day)
    )


def last_email(schedule: ReminderSchedule, day: date, at: datetime) -> Delivery | None:
    """The last email about the day that left or may have left."""
    start, end = local_day_bounds(day - DAY, schedule.region.timezone)
    if schedule.region.approved_revision is None:
        return None
    return (
        Delivery.objects.filter(
            MAY_HAVE_ARRIVED,
            schedule=schedule,
            region_revision=schedule.region.approved_revision,
            snapshot_id__isnull=True,
            transmit_started_at__lte=at,
        )
        .defer("prepared_message")
        .filter(
            Q(gate="", method_issue__target_date=day)
            | Q(target_date=day)
            | Q(
                gate="",
                method_issue__isnull=True,
                forecast_kind=Kind.UNAVAILABLE,
                scheduled_for__gte=start,
                scheduled_for__lt=end,
            )
        )
        .order_by("-transmit_started_at", "-pk")
        .first()
    )


def _awaits_outages(anchor: Delivery) -> bool:
    """It left while the outages could not be read: `settle_unchecked_outages` comes first."""
    return (
        anchor.tomorrow_served_minutes is not None and anchor.tomorrow_overlay_revision_ids is None
    )


def _overlay_key(plant_id: int, day: date, zone: str, at: datetime) -> tuple[int, ...]:
    start, end = local_day_bounds(day, zone)
    active = Q(
        incident__cancelled_at=None,
        incident__starts_at__lt=end,
        incident__effect__in=WHOLE_PLANT_EFFECTS,
    ) & (Q(incident__ends_at=None) | Q(incident__ends_at__gt=start))
    # After downtime the current record may be newer than the cutoff. Keep the
    # earlier revision in the key and project its snapshot only outside locks.
    ids = (
        IncidentRevision.objects.filter(
            active | Q(incident__updated_at__gt=at), incident__plant_id=plant_id, created_at__lte=at
        )
        .order_by("incident_id", "-revision")
        .distinct("incident_id")
        .values_list("pk", flat=True)
    )
    return tuple(sorted(ids))


def _open_due(identity: ForwardIdentity, zone: str, at: datetime) -> datetime | None:
    issue = identity.issue
    key = call_key_for_issue(issue, zone)
    return (
        ForecastUpdateState.objects.filter(
            Q(attempts__lt=FORECAST_UPDATE_MAX_ATTEMPTS)
            | Q(status=ForecastUpdateStatus.RUNNING, lease_expires_at__gt=at),
            plant_id=issue.plant_id,
            slot_at=key.slot_at,
            reference_at=key.reference_at,
            call_scope=key.call_scope,
            status__in=(
                ForecastUpdateStatus.PENDING,
                ForecastUpdateStatus.RETRY,
                ForecastUpdateStatus.RUNNING,
            ),
            due_since__lte=at,
        )
        .values_list("due_since", flat=True)
        .first()
    )


def current_assessment_key(
    schedule: ReminderSchedule, window: GateWindow, now: datetime
) -> Evidence | None:
    day, at = window.target_date, min(window.cutoff_at, now)
    anchor = last_email(schedule, day, at)
    if anchor is None or _awaits_outages(anchor):
        return None
    plant = (
        Plant.objects.active()
        .select_related("region", "current_configuration")
        .filter(region_id=schedule.region_id)
        .first()
    )
    if plant is None or plant.current_configuration is None:
        return None
    zone = plant.current_configuration.timezone
    identity = forward_identity(plant.pk, day, at)
    key = UpdateAssessmentKey(
        window.gate,
        schedule.updates,
        anchor.region_revision,
        anchor.pk,
        anchor.transmit_started_at,
        anchor.forecast_kind,
        anchor.forecast_complete,
        identity.issue.pk if identity else None,
        identity.version_id if identity else None,
        _overlay_key(plant.pk, day, zone, at),
        _open_due(identity, zone, at) if identity else None,
        plant.forecast_updates_dirty_since,
        plant.current_configuration.measurement_basis,
        plant.forecast_interval_minutes,
        plant_display_units(plant, today=day - DAY),
        zone,
    )
    return Evidence(key, plant, anchor, at)


def _report_day(
    evidence: Evidence,
    source: PinnedDay,
    overlays: tuple[IncidentEvidence, ...],
    minutes: int,
) -> ReportDay:
    normal, _, scenario = overlay_method_figure(
        evidence.plant, source.issue, minutes, evidence.at, overlays, version=source.version
    )
    return day_from_payloads(
        source.issue.target_date,
        normal,
        scenario["result"] if scenario else None,
        outage_status=scenario["status"] if scenario else None,
        timezone=evidence.key.zone,
        report_interval=minutes,
    )


def _visible_change(old: Decimal, new: Decimal, units: DisplayUnits, *, hourly: bool) -> bool:
    delta = abs(new - old) * 100
    qualifies = delta > 8 * old if hourly else delta >= 3 * old
    decimals = units.hourly_decimals if hourly else units.summary_decimals
    return qualifies and round_energy_decimal(
        old, scale=units.scale, decimals=decimals
    ) != round_energy_decimal(new, scale=units.scale, decimals=decimals)


def _only_effect_unknown(
    hour: tuple[datetime, datetime],
    told: tuple[IncidentEvidence, ...],
    live: tuple[IncidentEvidence, ...],
) -> bool:
    return any(row.effect_unknown and row.overlaps(*hour) for row in live) and not any(
        row.stops_plant and row.overlaps(*hour) for row in (*told, *live)
    )


def material_energy_change(
    previous: ReportDay,
    current: ReportDay,
    units: DisplayUnits,
    told: tuple[IncidentEvidence, ...],
    live: tuple[IncidentEvidence, ...],
) -> bool:
    old, new = figure(previous), figure(current)
    if old.value is None or new.value is None:
        return False
    if _visible_change(Decimal(repr(old.value)), Decimal(repr(new.value)), units, hourly=False):
        return True
    before = hourly_decimal_values(previous, old)
    after = hourly_decimal_values(current, new)
    return any(
        not _only_effect_unknown(hour, told, live)
        and _visible_change(before[hour], after[hour], units, hourly=True)
        for hour in before.keys() & after.keys()
    )


def _record_changes(
    plant_id: int, changed: set[int], start: datetime, end: datetime, at: datetime
) -> list[datetime]:
    ids = list(
        IncidentRevision.objects.filter(
            incident__plant_id=plant_id, incident_id__in=changed, created_at__lte=at
        ).values_list("pk", flat=True)
    )
    revisions = sorted(pinned_incidents(plant_id, ids), key=lambda r: r.revision)
    times: dict[int, datetime] = {}
    last: dict[int, frozenset[tuple[int, str, datetime, datetime]]] = {}
    for row in revisions:
        projection = overlay_record_signature((row,), start, end)
        if last.get(row.incident_id) != projection:
            last[row.incident_id] = projection
            times[row.incident_id] = row.recorded_at
    return list(times.values())


def derive_source_changed_at(
    evidence: Evidence,
    source: PinnedDay,
    baseline: MethodIssueVersion | None,
    changed: set[int],
) -> datetime:
    anchor, key, plant = evidence.anchor, evidence.key, evidence.plant
    issue, version = source.issue, source.version
    times: list[datetime] = []
    if anchor.forecast_kind == Kind.UNAVAILABLE or issue.pk != anchor.method_issue_id:
        times.append(max(issue.issued_at, issue.slot_at))
        baseline = None
    if version is not None and version != baseline:
        times.append(
            change_introducing_time(issue, baseline, version, cutoff=evidence.at)
            or version.committed_at
        )
    if changed:
        times.extend(
            _record_changes(
                plant.pk, changed, *local_day_bounds(issue.target_date, key.zone), evidence.at
            )
        )
    if key.open_due_since:
        times.append(key.open_due_since)
    if key.dirty_since:
        call = call_key_for_issue(issue, key.zone)
        assessment = assess_plant_calls(plant, evidence.at, call_keys=(call,))
        times.extend(
            item.due_since for item in assessment.due if item.call_key == call and item.due_since
        )
    return max((t for t in times if t <= evidence.at), default=evidence.at)


def _partial_losses(
    plant_id: int, day: PinnedDay, start: datetime, end: datetime
) -> frozenset[tuple[object, ...]]:
    """The partial outages of the day that its stored figure was calculated with."""
    pins = (
        day.version.incident_revision_ids
        if day.version is not None
        else day.issue.inputs.get("incident_revision_ids", [])
    )
    return frozenset(
        (
            row.incident_id,
            row.effect,
            row.stations_out,
            row.available_dc_mw,
            max(start, row.starts_at),
            min(end, row.ends_at or end),
        )
        for row in pinned_incidents(plant_id, pinned_ids(pins))
        if row.cancelled_at is None and row.effect in PARTIAL_EFFECTS and row.overlaps(start, end)
    )


def _left_unfinished(evidence: Evidence) -> bool:
    """Whether the last email itself said that something is still to come: such a one is completed
    also where the firm wants no updates."""
    key, anchor = evidence.key, evidence.anchor
    return (
        key.complete is not True
        or (key.kind != Kind.CURRENT and key.issue_id != anchor.method_issue_id)
        or (
            bool(anchor.tomorrow_update_status)
            and key.open_due_since is None
            and (key.issue_id, key.version_id)
            != (anchor.method_issue_id, anchor.method_issue_version_id)
        )
        or Delivery.objects.filter(_LEFT_WITHOUT_OUTAGES, pk=anchor.pk).exists()
    )


def compare_tomorrow_figure(evidence: Evidence) -> Assessment:
    key, anchor, plant = evidence.key, evidence.anchor, evidence.plant
    if key.issue_id is None or (
        key.updates == ForecastUpdates.NONE and not _left_unfinished(evidence)
    ):
        return Assessment(key)
    unavailable = key.kind == Kind.UNAVAILABLE
    old_id = None if unavailable else anchor.method_issue_id
    current_key = (key.issue_id, key.version_id)
    prior_key = (old_id, anchor.method_issue_version_id) if old_id is not None else None
    days = pinned_days(plant.pk, [current_key, prior_key] if prior_key else [current_key])
    current = days[current_key]
    bounds = local_day_bounds(current.issue.target_date, key.zone)
    live = overlay_records(plant.pk, *bounds, evidence.at)
    candidate = _report_day(evidence, current, live, key.interval)
    if figure(candidate).gap:
        return Assessment(key)
    previous: tuple[IncidentEvidence, ...] = ()
    prior = days.get(prior_key) if prior_key else None
    baseline = prior.version if prior else None
    if not unavailable:
        if (
            prior is None
            or prior.issue.configuration is None
            or prior.issue.configuration.measurement_basis != key.measurement_basis
            or anchor.tomorrow_overlay_revision_ids is None
            or anchor.tomorrow_served_minutes is None
        ):
            return Assessment(key, reason=Reason.UNCOMPARABLE_PREDECESSOR)
        previous = pinned_incidents(plant.pk, anchor.tomorrow_overlay_revision_ids)
        if key.kind != Kind.SAVED_PARTIAL and key.complete is not False:
            before = _report_day(evidence, prior, previous, anchor.tomorrow_served_minutes)
            gap = figure(before).gap
            if gap == "missing":
                return Assessment(key, reason=Reason.UNCOMPARABLE_PREDECESSOR)
            if not gap and not material_energy_change(before, candidate, key.units, previous, live):
                return Assessment(key)
    changed = {
        item[0]
        for item in overlay_record_signature(previous, *bounds)
        ^ overlay_record_signature(live, *bounds)
    }
    if (
        anchor.gate == key.gate
        and not changed
        and (
            prior is None
            or _partial_losses(plant.pk, prior, *bounds)
            == _partial_losses(plant.pk, current, *bounds)
        )
    ):
        # A gate gets one update for the weather; a further one needs another outage record.
        return Assessment(key)
    return Assessment(key, derive_source_changed_at(evidence, current, baseline, changed))
