from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import cast

from django.db.models import F, Q

from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.incidents.models import PARTIAL_EFFECTS, WHOLE_PLANT_EFFECTS, IncidentRevision
from pyracast.local_time import local_day_bounds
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
from pyracast.method_forecasts.refresh_status import bid_round_settled
from pyracast.plants.display_units import DisplayUnits, plant_display_units, round_energy_decimal
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.method_outlook import overlay_method_figure
from pyracast.plants.models import (
    ForecastUpdateState,
    ForecastUpdateStatus,
    MethodIssueVersion,
    Plant,
)
from pyracast.plants.plan_source import GateWindow, MarketGate
from pyracast.update_clock import QUALIFIED_ZONES, is_refresh_slot, morning_of

from .delivery_ends import MAY_HAVE_ARRIVED, last_told_of_today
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
from .send_window import takes_changes

DAY = timedelta(days=1)
# The intraday market closes 60 minutes before the hour; the rest is time to read and trade.
TRADE_LEAD = timedelta(minutes=90)
# Percent of the mailed value. Somebody types the plan again after each update: new weather is still
# a guess and must move an hour further than a recorded outage, which is a fact.
DAY_LIMIT = 3
HOUR_LIMIT_WEATHER_ONLY = 20
# Percent of applicable AC capacity per hour: dim hours must not mail on small absolute moves.
HOUR_POWER_FLOOR_WEATHER_ONLY = 2
HOUR_LIMIT_OUTAGES_CHANGED = 8
_LEFT_WITHOUT_OUTAGES = Q(
    **{f"prepared_message__report_context__{OUTAGES_UNCHECKED_SINCE}__isnull": False}
)


@dataclass(frozen=True, slots=True)
class TodayKey:
    """What stands for today, of which only the hours from `ahead_from` on can still be traded, and
    the last email that carried it."""

    mail_id: int
    ahead_from: datetime
    ends_at: datetime
    issue_id: int
    version_id: int | None
    overlay_ids: tuple[int, ...]
    open_due_since: datetime | None
    refresh: bool = False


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
    # Only for a firm that wants updates throughout the day.
    today: TodayKey | None = None
    awaiting_bid_round: bool = False

    @property
    def completes_only(self) -> bool:
        return not takes_changes(self.updates, self.gate)


@dataclass(frozen=True, slots=True)
class Evidence:
    key: UpdateAssessmentKey
    plant: Plant
    anchor: Delivery
    at: datetime
    today_mail: Delivery | None = None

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
            and self._today_unchanged()
        )

    def _today_unchanged(self) -> bool:
        mail, today = self.today_mail, self.key.today
        return (
            today is None
            or mail is None
            or (
                (
                    mail.today_issue_id,
                    mail.today_issue_version_id,
                    tuple(cast(list[int], mail.today_overlay_revision_ids)),
                )
                == (today.issue_id, today.version_id, today.overlay_ids)
                and today.open_due_since is None
            )
        )


@dataclass(frozen=True, slots=True)
class Assessment:
    key: UpdateAssessmentKey
    changed_at: datetime | None = None
    reason: str = ""
    # No update leaves without a whole forecast of tomorrow, also not for a change of today.
    complete: bool = True
    outage: bool = False


@dataclass(frozen=True, slots=True)
class DayChange:
    """What changed for one day since the last email; `prior` is empty if it carried nothing."""

    source: PinnedDay
    prior: PinnedDay | None
    records: set[int]
    bounds: tuple[datetime, datetime]
    open_due_since: datetime | None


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


def _today_key(
    mail: Delivery, plant_id: int, today: date, zone: str, at: datetime
) -> TodayKey | None:
    ends_at = local_day_bounds(today, zone)[1]
    ahead_from = first_tradable_hour(at)
    identity = forward_identity(plant_id, today, at) if ahead_from < ends_at else None
    if identity is None:
        return None
    return TodayKey(
        mail.pk,
        ahead_from,
        ends_at,
        identity.issue.pk,
        identity.version_id,
        _overlay_key(plant_id, today, zone, at),
        _open_due(identity, zone, at),
        is_refresh_slot(identity.issue.reference_at),
    )


def first_tradable_hour(at: datetime) -> datetime:
    return whole_hour_from(at + TRADE_LEAD)


def whole_hour_from(moment: datetime) -> datetime:
    whole = moment.replace(minute=0, second=0, microsecond=0)
    return whole if whole == moment else whole + timedelta(hours=1)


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
    today_mail = last_told_of_today(anchor) if schedule.updates == ForecastUpdates.DAY else None
    today = _today_key(today_mail, plant.pk, day - DAY, zone, at) if today_mail else None
    awaiting_bid_round = (
        window.gate == MarketGate.SALE
        and identity is not None
        and (is_refresh_slot(identity.issue.reference_at) or (today is not None and today.refresh))
        and zone in QUALIFIED_ZONES
        and not bid_round_settled(plant, day, morning_of(at), at)
    )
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
        today,
        awaiting_bid_round=awaiting_bid_round,
    )
    return Evidence(key, plant, anchor, at, today_mail)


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


def _reads_differently(old: Decimal, new: Decimal, units: DisplayUnits, decimals: int) -> bool:
    return round_energy_decimal(old, scale=units.scale, decimals=decimals) != round_energy_decimal(
        new, scale=units.scale, decimals=decimals
    )


def _day_moved(old: Decimal, new: Decimal, units: DisplayUnits) -> bool:
    return abs(new - old) * 100 >= DAY_LIMIT * old and _reads_differently(
        old, new, units, units.summary_decimals
    )


def _hour_moved(
    old: Decimal,
    new: Decimal,
    units: DisplayUnits,
    limit: int,
    *,
    power_mw: Decimal | None = None,
) -> bool:
    diff = abs(new - old)
    if not (
        diff * 100 > limit * old and _reads_differently(old, new, units, units.hourly_decimals)
    ):
        return False
    return power_mw is None or diff * 100 > HOUR_POWER_FLOOR_WEATHER_ONLY * power_mw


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
    *,
    outages_changed: bool,
    ahead_from: datetime | None = None,
) -> bool:
    """With `ahead_from` only the hours from then on count, against the whole day's total."""
    old, new = figure(previous), figure(current)
    if new.value is None:
        return False
    before = hourly_decimal_values(previous, old)
    after = hourly_decimal_values(current, new)
    hours: Iterable[tuple[datetime, datetime]] = before.keys() & after.keys()
    if ahead_from is not None:
        hours = [hour for hour in hours if hour[0] >= ahead_from]
    if old.value is not None:
        total, new_total = Decimal(repr(old.value)), Decimal(repr(new.value))
        if ahead_from is not None:
            new_total = total + sum((after[hour] - before[hour] for hour in hours), Decimal(0))
        if _day_moved(total, new_total, units):
            return True
    hour_limit = HOUR_LIMIT_OUTAGES_CHANGED if outages_changed else HOUR_LIMIT_WEATHER_ONLY
    power_mw = (
        Decimal(repr(current.limit_mw))
        if not outages_changed and current.limit_mw is not None
        else None
    )
    return any(
        not _only_effect_unknown(hour, told, live)
        and _hour_moved(before[hour], after[hour], units, hour_limit, power_mw=power_mw)
        for hour in hours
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


def derive_source_changed_at(evidence: Evidence, change: DayChange) -> datetime:
    key, plant = evidence.key, evidence.plant
    issue, version = change.source.issue, change.source.version
    times: list[datetime] = []
    baseline: MethodIssueVersion | None = None
    if change.prior is None or issue.pk != change.prior.issue.pk:
        times.append(max(issue.issued_at, issue.slot_at))
    else:
        baseline = change.prior.version
    if version is not None and version != baseline:
        times.append(
            change_introducing_time(issue, baseline, version, cutoff=evidence.at)
            or version.committed_at
        )
    if change.records:
        times.extend(_record_changes(plant.pk, change.records, *change.bounds, evidence.at))
    if change.open_due_since:
        times.append(change.open_due_since)
    if key.dirty_since:
        call = call_key_for_issue(issue, key.zone)
        assessment = assess_plant_calls(plant, evidence.at, call_keys=(call,))
        times.extend(
            item.due_since for item in assessment.due if item.call_key == call and item.due_since
        )
    return max((t for t in times if t <= evidence.at), default=evidence.at)


def partial_losses(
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
            row.grid_limit_mw,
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
        (key.complete is not True and not anchor.tomorrow_update_status)
        or (key.kind != Kind.CURRENT and key.issue_id != anchor.method_issue_id)
        or (
            bool(anchor.tomorrow_update_status)
            and key.open_due_since is None
            and (key.issue_id, key.version_id)
            != (anchor.method_issue_id, anchor.method_issue_version_id)
        )
        or Delivery.objects.filter(_LEFT_WITHOUT_OUTAGES, pk=anchor.pk).exists()
    )


def _changed_records(
    told: tuple[IncidentEvidence, ...],
    live: tuple[IncidentEvidence, ...],
    bounds: tuple[datetime, datetime],
) -> set[int]:
    return {
        item[0]
        for item in overlay_record_signature(told, *bounds)
        ^ overlay_record_signature(live, *bounds)
    }


def _outages_changed(plant_id: int, change: DayChange) -> bool:
    """Partial outages are part of the calculated figure and never among `records`."""
    return bool(change.records) or (
        change.prior is not None
        and partial_losses(plant_id, change.prior, *change.bounds)
        != partial_losses(plant_id, change.source, *change.bounds)
    )


def _covered_by_gate(evidence: Evidence, change: DayChange) -> bool:
    """A gate gets one update for the weather; a further one needs another outage record. Until the
    plan is due an update for an outage takes the weather's place too; throughout the day not."""
    prior = change.prior
    if (
        prior is None
        or evidence.anchor.gate != evidence.key.gate
        or _outages_changed(evidence.plant.pk, change)
    ):
        return False
    awaits_weather = (
        evidence.key.updates == ForecastUpdates.DAY
        and change.source.issue.pk != prior.issue.pk
        and not _gate_took_weather(evidence.anchor)
    )
    return not awaits_weather


def _gate_took_weather(anchor: Delivery) -> bool:
    new_tomorrow = ~Q(method_issue_id=F("predecessor__method_issue_id"))
    new_today = Q(today_issue_id__isnull=False, predecessor__today_issue_id__isnull=False) & ~Q(
        today_issue_id=F("predecessor__today_issue_id")
    )
    return Delivery.objects.filter(
        MAY_HAVE_ARRIVED,
        new_tomorrow | new_today,
        schedule_id=anchor.schedule_id,
        region_revision=anchor.region_revision,
        target_date=anchor.target_date,
        gate=anchor.gate,
    ).exists()


def _today_change(evidence: Evidence, mail: Delivery, today: TodayKey) -> Assessment:
    key, plant = evidence.key, evidence.plant
    prior_key = (cast(int, mail.today_issue_id), mail.today_issue_version_id)
    current_key = (today.issue_id, today.version_id)
    days = pinned_days(plant.pk, [prior_key, current_key])
    prior, current = days.get(prior_key), days[current_key]
    told = pinned_incidents(plant.pk, cast(list[int], mail.today_overlay_revision_ids))
    live = overlay_records(
        plant.pk, *local_day_bounds(current.issue.target_date, key.zone), evidence.at
    )
    bounds = (today.ahead_from, today.ends_at)
    change = DayChange(
        current, prior, _changed_records(told, live, bounds), bounds, today.open_due_since
    )
    if prior is None or not material_energy_change(
        _report_day(evidence, prior, told, cast(int, mail.today_served_minutes)),
        _report_day(evidence, current, live, key.interval),
        key.units,
        told,
        live,
        outages_changed=_outages_changed(plant.pk, change),
        ahead_from=today.ahead_from,
    ):
        return Assessment(key)
    return _assessment(evidence, change)


def _assessment(evidence: Evidence, change: DayChange) -> Assessment:
    if _covered_by_gate(evidence, change):
        return Assessment(evidence.key)
    return Assessment(
        evidence.key,
        derive_source_changed_at(evidence, change),
        outage=_outages_changed(evidence.plant.pk, change),
    )


def compare_mailed_days(evidence: Evidence) -> Assessment:
    tomorrow = compare_tomorrow_figure(evidence)
    if tomorrow.reason or not tomorrow.complete:
        return tomorrow
    mail, today = evidence.today_mail, evidence.key.today
    changes = [tomorrow]
    if mail and today:
        changes.append(_today_change(evidence, mail, today))
    if (
        evidence.key.awaiting_bid_round
        and evidence.key.kind != Kind.UNAVAILABLE
        and not _left_unfinished(evidence)
        and not any(c.outage for c in changes)
    ):
        return Assessment(evidence.key)
    return replace(
        tomorrow, changed_at=max((c.changed_at for c in changes if c.changed_at), default=None)
    )


def compare_tomorrow_figure(evidence: Evidence) -> Assessment:
    key, anchor, plant = evidence.key, evidence.anchor, evidence.plant
    if key.issue_id is None:
        return Assessment(key, complete=False)
    if key.completes_only and not _left_unfinished(evidence):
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
        return Assessment(key, complete=False)
    prior = days.get(prior_key) if prior_key else None
    previous = (
        ()
        if unavailable
        else pinned_incidents(plant.pk, anchor.tomorrow_overlay_revision_ids or [])
    )
    records = _changed_records(previous, live, bounds)
    change = DayChange(current, prior, records, bounds, key.open_due_since)
    if not unavailable:
        if (
            prior is None
            or prior.issue.configuration is None
            or prior.issue.configuration.measurement_basis != key.measurement_basis
            or anchor.tomorrow_overlay_revision_ids is None
            or anchor.tomorrow_served_minutes is None
        ):
            return Assessment(key, reason=Reason.UNCOMPARABLE_PREDECESSOR)
        if key.complete is not False:
            before = _report_day(evidence, prior, previous, anchor.tomorrow_served_minutes)
            gap = figure(before).gap
            if gap == "missing":
                return Assessment(key, reason=Reason.UNCOMPARABLE_PREDECESSOR)
            if not gap and not material_energy_change(
                before,
                candidate,
                key.units,
                previous,
                live,
                outages_changed=_outages_changed(plant.pk, change),
            ):
                return Assessment(key)
    return _assessment(evidence, change)
