import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import translation
from django.utils.translation import pgettext

from pyracast.background.failures import limited_read, log_failure
from pyracast.db import limited_savepoint, limited_transaction
from pyracast.incidents.evidence import IncidentEvidence, pinned_incidents
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.incidents.open_losses import (
    ContradictionEvidence,
    open_contradictions_in,
    open_loss_prompts_known_at,
)
from pyracast.json_transforms import KT
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.assumed_state import AssumedState, limited_assumed_state
from pyracast.method_forecasts.issue_basis import safe_latest_usable_production_day
from pyracast.method_forecasts.issued_days import forward_identity, pinned_days
from pyracast.method_forecasts.other_figure import (
    PrecomputedReturnHours,
    prepare_return_hour_states,
)
from pyracast.method_forecasts.production_record import (
    READ_LIMIT,
    UNREAD,
    ProductionRecord,
    RecordSource,
    production_record,
)
from pyracast.method_forecasts.readiness import shown_forecast_reasons
from pyracast.notifications.delivery_ends import last_told_of_today, outages_unchecked
from pyracast.notifications.event_messages import Step, firm_step, missing_forecast_step
from pyracast.notifications.forecast_updates import (
    safe_forecast_update_statuses,
    safe_forecast_update_waiting,
)
from pyracast.notifications.formats import assumed_day, update_moment_text
from pyracast.notifications.links import outages_url
from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.mail_changes import (
    FIRST_FIGURES,
    ChangedHours,
    UpdateCause,
    cause_line,
    changed_hours,
    changed_hours_line,
)
from pyracast.notifications.models import (
    ForecastUpdateGate,
    NotificationDelivery,
    NotificationDeliveryStatus,
    PreparedMessageFormat,
    PreparedMessageKind,
)
from pyracast.notifications.presentation import (
    OUTAGES_UNCHECKED_SINCE,
    open_loss_prompts,
    report_summary,
    tomorrow_assumed_state,
    tomorrow_total,
)
from pyracast.notifications.reminder_notice import due_line, forecast_mail
from pyracast.notifications.reminder_slot import (
    carries_until,
    days_to_carry,
    later_mail_by,
    method_waiting,
    published_days,
    slot_days,
    update_slot,
    without_provisional,
)
from pyracast.notifications.rendering import (
    EMPTY_LOSS_PROMPT,
    ForecastMail,
    format_open_loss_prompt,
    render_forecast_bodies,
)
from pyracast.notifications.report_data import (
    LAST_MAIL_FAILED,
    OPEN_LOSS_PROMPT_FAILED,
    OTHER_FIGURE_FAILED,
    PREVIOUS_TOTAL_FAILED,
    UPDATE_DETAILS_FAILED,
    isolate_optional_part,
    report_context,
    report_plant,
    serialize_open_loss_prompt,
)
from pyracast.notifications.report_notes import last_mail_text
from pyracast.notifications.send_window import may_wait, next_check, overdue
from pyracast.notifications.zero_price_question import question_for_update
from pyracast.outreach.last_mail import LastMailLine, LastMailState, last_mail_line
from pyracast.plants.day_overlays import answered_outages
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.incident_forecasts import known_outages, overlay_records
from pyracast.plants.intervals import (
    FORECAST_INTERVAL_MINUTES,
    plant_forecast_interval,
    select_interval_payload,
)
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.method_outlook import issued_overlays
from pyracast.plants.models import MethodIssue, MethodIssueVersion, Plant, PlantConfiguration
from pyracast.stored_data import DamagedStoredDataError
from pyracast.update_clock import morning_of

logger = logging.getLogger(__name__)

_WAITING_STATUSES = (NotificationDeliveryStatus.PENDING, NotificationDeliveryStatus.RETRY)

ASKS_ABOUT_LOSSES = Q(prepared_message__report_context__open_losses__0__isnull=False)

# Less than the other reads: the email is complete without these optional lines.
LAST_MAIL_LIMIT = timedelta(seconds=1)
CONTRADICTION_LIMIT = timedelta(seconds=1)

_NOT_PREPARED: Mapping[str, object] = {
    "method_issue": None,
    "today_issue": None,
    "method_issue_version": None,
    "today_issue_version": None,
    "today_overlay_revision_ids": None,
    "tomorrow_overlay_revision_ids": None,
    "today_served_minutes": None,
    "tomorrow_served_minutes": None,
    "today_update_status": "",
    "tomorrow_update_status": "",
    "prepared_at": None,
    "forecast_kind": "",
    "forecast_complete": None,
    "prepared_message": None,
}


@dataclass(frozen=True, slots=True)
class PreparedForecast:
    issue: MethodIssue | None
    today_issue: MethodIssue | None
    issue_version: MethodIssueVersion | None
    today_issue_version: MethodIssueVersion | None
    today_overlay_revision_ids: list[int] | None
    tomorrow_overlay_revision_ids: list[int] | None
    today_served_minutes: int | None
    tomorrow_served_minutes: int | None
    today_update_status: str
    tomorrow_update_status: str
    kind: PreparedMessageKind
    context: dict[str, object]
    update_causes: tuple[UpdateCause, ...] = ()


def is_proven_unsent(delivery: NotificationDelivery) -> bool:
    return delivery.status in _WAITING_STATUSES or (
        delivery.status == NotificationDeliveryStatus.SENDING
        and delivery.transmit_started_at is None
    )


def _proven_unsent_filter(delivery: NotificationDelivery) -> Q:
    if delivery.status == NotificationDeliveryStatus.SENDING:
        return Q(
            status=NotificationDeliveryStatus.SENDING,
            lease_token=delivery.lease_token,
            transmit_started_at__isnull=True,
        )
    return Q(status__in=_WAITING_STATUSES)


def _merge_spans(spans: list[tuple[datetime, datetime]]) -> tuple[tuple[datetime, datetime], ...]:
    if not spans:
        return ()
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return tuple(merged)


def overlay_record_signature(
    overlays: Sequence[IncidentEvidence], day_start: datetime, day_end: datetime
) -> frozenset[tuple[int, str, datetime, datetime]]:
    start, end = day_start.astimezone(UTC), day_end.astimezone(UTC)
    return frozenset(
        (
            row.incident_id,
            row.effect,
            max(start, row.starts_at.astimezone(UTC)),
            min(end, (row.ends_at or end).astimezone(UTC)),
        )
        for row in overlays
        if row.cancelled_at is None
        and (row.stops_plant or row.effect_unknown)
        and row.overlaps(start, end)
    )


def effective_overlay_signature(
    overlays: Sequence[IncidentEvidence], day_start: datetime, day_end: datetime
) -> tuple[tuple[str, tuple[tuple[datetime, datetime], ...]], ...]:
    start_utc = day_start.astimezone(UTC)
    end_utc = day_end.astimezone(UTC)
    full_stops: list[tuple[datetime, datetime]] = []
    unknowns: list[tuple[datetime, datetime]] = []
    for row in overlays:
        if row.cancelled_at is not None:
            continue
        clipped_start = max(row.starts_at.astimezone(UTC), start_utc)
        clipped_end = (
            min(row.ends_at.astimezone(UTC), end_utc) if row.ends_at is not None else end_utc
        )
        if clipped_end <= clipped_start:
            continue
        if row.stops_plant:
            full_stops.append((clipped_start, clipped_end))
        elif row.effect_unknown:
            unknowns.append((clipped_start, clipped_end))
    entries: list[tuple[str, tuple[tuple[datetime, datetime], ...]]] = []
    if merged_stops := _merge_spans(full_stops):
        entries.append(("full_stop", merged_stops))
    if merged_unknowns := _merge_spans(unknowns):
        entries.append(("unknown", merged_unknowns))
    return tuple(entries)


def _frozen_resolution_minutes(payload: Mapping[str, Any] | None) -> int | None:
    if not isinstance(payload, Mapping):
        return None
    context = payload.get("report_context")
    if not isinstance(context, Mapping):
        return None
    raw = context.get("resolution_minutes")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw in FORECAST_INTERVAL_MINUTES:
        return raw
    return None


def _has_data(payload: dict[str, object] | None) -> bool:
    summary = report_summary(payload)
    return summary.get("energy_mwh") is not None or bool(summary.get("coverage_fraction"))


def _day_has_data(selected: Chosen | None, resolution_minutes: int) -> bool:
    if selected is None or selected.issue is None:
        return False
    source = selected.version if selected.version is not None else selected.issue
    _, payload = select_interval_payload(source.payloads, resolution_minutes)
    return _has_data(cast(dict[str, object], payload))


def _overlay_matches(
    plant_id: int,
    issue: MethodIssue,
    stored_revision_ids: list[int],
    now: datetime,
    *,
    strict_record_identity: bool = False,
    live_overlays: Sequence[IncidentEvidence] | None = None,
) -> bool:
    configuration = cast(PlantConfiguration, issue.configuration)
    day_start, day_end = local_day_bounds(issue.target_date, configuration.timezone)
    overlays = (
        overlay_records(plant_id, day_start, day_end, now)
        if live_overlays is None
        else live_overlays
    )
    live_ids = sorted(dict.fromkeys(row.revision_id for row in overlays))
    stored_sorted = sorted(dict.fromkeys(stored_revision_ids))
    if live_ids == stored_sorted:
        return True
    if not stored_sorted or not overlays:
        return False
    try:
        stored_overlays = pinned_incidents(plant_id, stored_sorted)
    except DamagedStoredDataError, ValueError:
        return False
    if strict_record_identity:
        return overlay_record_signature(
            stored_overlays, day_start, day_end
        ) == overlay_record_signature(overlays, day_start, day_end)
    return effective_overlay_signature(
        stored_overlays, day_start, day_end
    ) == effective_overlay_signature(overlays, day_start, day_end)


def _day_identity_matches(
    *,
    outages_read: bool = True,
    live_issue: MethodIssue | None,
    live_version: MethodIssueVersion | None,
    live_status: str,
    stored_issue_id: int | None,
    stored_version_id: int | None,
    stored_overlay_ids: list[int] | None,
    stored_served_minutes: int | None,
    stored_status: str,
) -> bool:
    live_issue_id = live_issue.pk if live_issue is not None else None
    live_version_id = live_version.pk if live_version is not None else None
    if (
        stored_issue_id != live_issue_id
        or stored_version_id != live_version_id
        or stored_status != live_status
    ):
        return False
    if live_issue is None:
        return stored_overlay_ids is None and stored_served_minutes is None
    if (stored_overlay_ids is not None) != outages_read or stored_served_minutes is None:
        return False
    source = live_version if live_version is not None else live_issue
    try:
        served_minutes, _ = select_interval_payload(source.payloads, stored_served_minutes)
    except KeyError, TypeError, ValueError:
        return False
    return served_minutes == stored_served_minutes


def _message_kind(
    delivery: NotificationDelivery, tomorrow_issue: MethodIssue | None, now: datetime
) -> PreparedMessageKind:
    if tomorrow_issue is None:
        return PreparedMessageKind.UNAVAILABLE
    reference = update_slot(delivery, now)
    if reference is None or tomorrow_issue.reference_at < reference:
        return PreparedMessageKind.SAVED_COMPLETE
    return PreparedMessageKind.CURRENT


def delivery_matches_live(
    delivery: NotificationDelivery, plant: Plant | None, now: datetime, *, outages_read: bool = True
) -> bool:
    """Compare stored durable figure identity on `delivery` against live state without loading
    `prepared_message`."""
    if plant is None:
        return delivery.method_issue_id is None and delivery.today_issue_id is None
    today, tomorrow = slot_days(delivery)
    days = _mailed_days(published_days(delivery, plant.pk, now), today, outages_read=outages_read)
    update_statuses = safe_forecast_update_statuses(
        delivery, plant, days, now, outages_read=outages_read
    )
    tomorrow_sel = days.get(tomorrow)
    today_sel = days.get(today)
    tomorrow_issue = tomorrow_sel.issue if tomorrow_sel is not None else None
    tomorrow_version = tomorrow_sel.version if tomorrow_sel is not None else None
    today_issue = today_sel.issue if today_sel is not None else None
    today_version = today_sel.version if today_sel is not None else None

    if delivery.forecast_kind != _message_kind(delivery, tomorrow_issue, now):
        return False

    resolution_hint = (
        delivery.tomorrow_served_minutes
        or delivery.today_served_minutes
        or plant_forecast_interval(plant)
    )
    try:
        shows_days = _day_has_data(today_sel, resolution_hint) or _day_has_data(
            tomorrow_sel, resolution_hint
        )
    except KeyError, TypeError, ValueError:
        return False

    effective_today_issue = today_issue if shows_days else None
    effective_today_version = today_version if shows_days else None
    effective_today_status = (
        update_statuses.get(today, "") if effective_today_issue is not None else ""
    )
    effective_tomorrow_status = (
        update_statuses.get(tomorrow, "") if tomorrow_issue is not None else ""
    )

    if not _day_identity_matches(
        outages_read=outages_read,
        live_issue=tomorrow_issue,
        live_version=tomorrow_version,
        live_status=effective_tomorrow_status,
        stored_issue_id=delivery.method_issue_id,
        stored_version_id=delivery.method_issue_version_id,
        stored_overlay_ids=delivery.tomorrow_overlay_revision_ids,
        stored_served_minutes=delivery.tomorrow_served_minutes,
        stored_status=delivery.tomorrow_update_status,
    ):
        return False
    if not _day_identity_matches(
        outages_read=outages_read,
        live_issue=effective_today_issue,
        live_version=effective_today_version,
        live_status=effective_today_status,
        stored_issue_id=delivery.today_issue_id,
        stored_version_id=delivery.today_issue_version_id,
        stored_overlay_ids=delivery.today_overlay_revision_ids,
        stored_served_minutes=delivery.today_served_minutes,
        stored_status=delivery.today_update_status,
    ):
        return False
    if not outages_read:
        return True

    overlay_checks: list[tuple[MethodIssue, list[int], datetime, datetime]] = []
    for live_issue, stored_overlay_ids in (
        (tomorrow_issue, delivery.tomorrow_overlay_revision_ids),
        (effective_today_issue, delivery.today_overlay_revision_ids),
    ):
        if live_issue is not None:
            configuration = cast(PlantConfiguration, live_issue.configuration)
            day_start, day_end = local_day_bounds(live_issue.target_date, configuration.timezone)
            overlay_checks.append(
                (live_issue, cast(list[int], stored_overlay_ids), day_start, day_end)
            )
    if not overlay_checks:
        return True
    batched_overlays = overlay_records(
        plant.pk,
        min(start for _, _, start, _ in overlay_checks),
        max(end for _, _, _, end in overlay_checks),
        now,
    )
    return all(
        _overlay_matches(
            plant.pk,
            live_issue,
            stored_overlay_ids,
            now,
            strict_record_identity=live_issue == tomorrow_issue,
            live_overlays=tuple(
                row for row in batched_overlays if row.overlaps(day_start, day_end)
            ),
        )
        for live_issue, stored_overlay_ids, day_start, day_end in overlay_checks
    )


type IssueKey = tuple[int, int | None]


@dataclass(frozen=True, slots=True)
class LastMailRead:
    """What the plant's last mail day has the email say now. Unread, an email that waits keeps the
    line it was prepared with and a new one has none."""

    line: LastMailLine | None = None
    read: bool = True


@dataclass(frozen=True, slots=True)
class ContradictionRead:
    plant_id: int | None = None
    has_plans: bool = False
    items: Mapping[int, tuple[int, ContradictionEvidence]] = field(default_factory=dict)
    read: bool = True


@dataclass(frozen=True, slots=True)
class ProductionDays:
    """Read before the delivery's locks; the plant state belongs to the issue in `latest_usable`.
    Without `outages_read` the email keeps the outages its forecast was issued with, and says so."""

    latest_usable: Mapping[IssueKey, str | None]
    record: ProductionRecord = UNREAD
    # None until it is read; empty where there is no reason to give.
    missing_forecast: Mapping[str, str] | None = None
    assumed_state: AssumedState | None = None
    outages_read: bool = True
    # Why an updated forecast leaves; empty where that could not be read.
    update_causes: tuple[UpdateCause, ...] = ()
    last_mail: LastMailRead | None = None
    contradictions: ContradictionRead | None = None
    return_hours: PrecomputedReturnHours | None = None
    plan_answers: Mapping[int, tuple[IncidentEvidence, ...]] = field(default_factory=dict)


NOTHING_READ = ProductionDays({})


def _mailed_days(
    days: Mapping[date, Chosen], today: date, *, outages_read: bool
) -> Mapping[date, Chosen]:
    """A forecast is issued without the stops of its day that were already over, so today's
    figure is wrong while the outages cannot be read."""
    return days if outages_read else {day: days[day] for day in days if day != today}


def _outages_read(production: ProductionDays | None) -> bool:
    return production is None or production.outages_read


class FigureChangedError(Exception):
    pass


def _has_open_partial_loss(issue: MethodIssue, version: MethodIssueVersion | None) -> bool:
    stages = (version or issue).stages
    whole = stages.get("whole_plant") if isinstance(stages, Mapping) else None
    losses = whole.get("losses") if isinstance(whole, Mapping) else None
    return isinstance(losses, list) and any(
        isinstance(item, Mapping) and item.get("ends_at") is None for item in losses
    )


def _limited_return_hours(
    delivery: NotificationDelivery,
    plant_id: int,
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    now: datetime,
) -> PrecomputedReturnHours | None:
    if not _has_open_partial_loss(issue, version):
        return None

    def read() -> PrecomputedReturnHours | None:
        configuration = cast(PlantConfiguration, issue.configuration)
        start, end = local_day_bounds(issue.target_date, configuration.timezone)
        plant = Plant.objects.get(pk=plant_id)
        known = known_outages(plant.pk, start, end, now)
        requested = plant_forecast_interval(plant, None)
        return prepare_return_hour_states(issue, version, known, requested, now)

    return limited_read(
        read,
        None,
        limit=CONTRADICTION_LIMIT,
        logger=logger,
        event="return_hours_precompute_failed",
        delivery_id=delivery.pk,
        issue_id=issue.pk,
    )


def _plan_answers(
    delivery: NotificationDelivery, plant_id: int, now: datetime
) -> dict[int, tuple[IncidentEvidence, ...]]:
    today, _ = slot_days(delivery)
    start, _ = local_day_bounds(today, delivery.schedule.region.timezone)
    known = known_outages(plant_id, start, now, now)
    plans = [stop for stop in known.stops if stop.planned]
    if not plans:
        return {}
    plant = Plant.objects.select_related("region", "current_configuration").get(pk=plant_id)
    answered = answered_outages(plant, known, now, {})
    return {
        plan.revision_id: tuple(
            row for row in answered.stops if row.revision_id == plan.revision_id
        )
        for plan in plans
    }


def precompute_production(
    delivery: NotificationDelivery, now: datetime, known: ProductionDays = NOTHING_READ
) -> ProductionDays:
    """Adds what tomorrow's issue counts on, or why there is none, to what this attempt knows;
    nothing is read twice."""
    _, day = slot_days(delivery)
    plant_id = (known.contradictions.plant_id if known.contradictions else None) or (
        Plant.objects.filter(region_id=delivery.schedule.region_id)
        .values_list("pk", flat=True)
        .first()
    )
    if plant_id is None:
        return known
    # A failed short read of the outage tables must not lead to another optional wait.
    can_check_outages = known.outages_read and (
        known.contradictions is None or known.contradictions.read
    )
    if can_check_outages and (known.contradictions is None or known.contradictions.has_plans):
        known = replace(
            known,
            plan_answers=limited_read(
                lambda: _plan_answers(delivery, plant_id, now),
                {},
                limit=CONTRADICTION_LIMIT,
                logger=logger,
                event="planned_stop_read_failed",
                delivery_id=delivery.pk,
            ),
        )
    selected = forward_identity(plant_id, day, now, reference_until=carries_until(delivery))
    if selected is None:
        if known.missing_forecast is not None:
            return known
        return replace(known, missing_forecast=_limited_missing_forecast(delivery, now))
    key = selected.key
    if key in known.latest_usable:
        return known
    if not known.outages_read:
        return replace(known, latest_usable={key: None})
    pinned = pinned_days(plant_id, [key])[key]
    try:
        latest = safe_latest_usable_production_day(pinned.issue, pinned.version)
    except DatabaseError as error:
        log_failure(
            logger,
            "notification_production_read_failed",
            error,
            delivery_id=delivery.pk,
            issue_id=pinned.issue.pk,
        )
        close_old_connections()
        latest = None
    return_hours = (
        _limited_return_hours(delivery, plant_id, pinned.issue, pinned.version, now)
        if delivery.prepared_at is None and can_check_outages
        else None
    )
    return replace(
        known,
        latest_usable={key: latest.isoformat() if latest else None},
        assumed_state=limited_assumed_state(pinned.issue, pinned.version),
        return_hours=return_hours,
    )


def _missing_forecast(delivery: NotificationDelivery, now: datetime) -> dict[str, str]:
    plant = report_plant(delivery)
    with translation.override(delivery.language):
        step = missing_forecast_step(plant, slot_days(delivery)[1], now) if plant else None
        return _written_step(step)


def _written_step(step: Step | None) -> dict[str, str]:
    if step is None:
        return {}
    return {"text": str(step.text), "link_label": str(step.link_label), "link": step.link}


def _details_to_check(
    delivery: NotificationDelivery, issue: MethodIssue, version: MethodIssueVersion | None
) -> dict[str, str]:
    def written() -> dict[str, str]:
        with translation.override(delivery.language):
            reasons = shown_forecast_reasons(issue, version)
            return _written_step(firm_step(delivery.schedule.region, reasons))

    return isolate_optional_part(delivery.pk, written, {}, event="details_warning_failed")


def _limited_missing_forecast(delivery: NotificationDelivery, now: datetime) -> dict[str, str]:
    return limited_read(
        lambda: _missing_forecast(delivery, now),
        {},
        limit=READ_LIMIT,
        logger=logger,
        event="missing_forecast_read_failed",
        delivery_id=delivery.pk,
    )


def _was_said(delivery: NotificationDelivery, line: LastMailLine) -> bool:
    said = "prepared_message__report_context__last_mail"
    # Of an email from months ago only the date is kept; the first one after the change said it.
    trimmed = Q(prepared_message__isnull=True)
    return NotificationDelivery.objects.filter(
        trimmed | Q(**{f"{said}__state": line.state, f"{said}__day": line.day.isoformat()}),
        schedule=delivery.schedule_id,
        status=NotificationDeliveryStatus.SENT,
        sent_at__gte=line.since,
    ).exists()


def _read_last_mail(delivery: NotificationDelivery) -> LastMailRead:
    line = last_mail_line(delivery.schedule.region_id, slot_days(delivery)[0])
    if line is None or line.state == LastMailState.TRIAL:
        return LastMailRead()
    old_news = line.state == LastMailState.GOES_ON and not line.is_news
    if old_news and _was_said(delivery, line):
        return LastMailRead()
    return LastMailRead(line)


def limited_contradictions(
    delivery: NotificationDelivery, now: datetime, known: ContradictionRead | None
) -> ContradictionRead:
    """Read once, before the locks; a failed read costs the email only these lines."""
    if known is not None:
        return known

    def read() -> ContradictionRead:
        region_id = delivery.schedule.region_id
        items = open_contradictions_in(region_id, now)
        start, _ = local_day_bounds(slot_days(delivery)[0], delivery.schedule.region.timezone)
        plans = PlantIncident.objects.filter(
            Q(ends_at=None) | Q(ends_at__gt=start),
            plant_id=OuterRef("pk"),
            planned=True,
            cancelled_at__isnull=True,
            starts_at__lt=now,
        )
        plant_id, has_plans = Plant.objects.filter(region_id=region_id).values_list(
            "pk", Exists(plans)
        ).first() or (None, False)
        return ContradictionRead(plant_id, has_plans, items)

    return limited_read(
        read,
        ContradictionRead(read=False),
        limit=CONTRADICTION_LIMIT,
        logger=logger,
        event="partial_loss_contradictions_read_failed",
        delivery_id=delivery.pk,
    )


def limited_last_mail(delivery: NotificationDelivery, known: LastMailRead | None) -> LastMailRead:
    """Read anew each time, as a yes may come while the email waits; a read that failed once is
    not tried again."""
    if known is not None and not known.read:
        return known
    return limited_read(
        lambda: _read_last_mail(delivery),
        LastMailRead(read=False),
        limit=LAST_MAIL_LIMIT,
        logger=logger,
        event="last_mail_day_read_failed",
        delivery_id=delivery.pk,
    )


def _last_mail_under_lock(
    delivery: NotificationDelivery, production: ProductionDays | None
) -> ProductionDays | None:
    """An answer that held the plant's lock while the day was read before it is seen only here. A
    look that fails or takes too long leaves what was read."""
    if production is None or production.last_mail is None or not production.last_mail.read:
        return production
    try:
        with limited_savepoint(LAST_MAIL_LIMIT):
            last_mail = _read_last_mail(delivery)
    except DatabaseError as error:
        log_failure(logger, "last_mail_day_read_failed", error, delivery_id=delivery.pk)
        return production
    return replace(production, last_mail=last_mail)


def _last_mail_context(
    delivery: NotificationDelivery, last_mail: LastMailRead | None, *, has_forecast: bool
) -> dict[str, object]:
    if last_mail is None or (line := last_mail.line) is None:
        return {}
    # Without tomorrow's forecast the email covers nothing, and the forecast may still follow.
    in_last_mail = has_forecast and line.day == slot_days(delivery)[0]

    def written() -> dict[str, object]:
        with translation.override(delivery.language):
            return {
                "last_mail": {
                    **line.as_dict(),
                    "text": last_mail_text(line, in_last_mail=in_last_mail),
                }
            }

    return isolate_optional_part(delivery.pk, written, {}, event=LAST_MAIL_FAILED)


def _last_mail_holds(delivery: NotificationDelivery, last_mail: LastMailRead | None) -> bool:
    if last_mail is None or not last_mail.read:
        return True
    line = "prepared_message__report_context__last_mail"
    frozen: tuple[str | None, str | None] = (
        NotificationDelivery.objects.filter(pk=delivery.pk)
        .values_list(KT(f"{line}__state"), KT(f"{line}__day"))
        .get()
    )
    live = last_mail.line
    return frozen == ((live.state, live.day.isoformat()) if live else (None, None))


def _latest_production_day(
    issue: MethodIssue, version: MethodIssueVersion | None, production: ProductionDays | None
) -> str | None:
    if production is None:
        latest = safe_latest_usable_production_day(issue, version)
        return latest.isoformat() if latest else None
    key = (issue.pk, version.pk if version else None)
    if key not in production.latest_usable:
        raise FigureChangedError
    return production.latest_usable[key]


def delivery_record(delivery: NotificationDelivery, now: datetime) -> ProductionRecord:
    plant = (
        Plant.objects.select_related("region", "current_configuration")
        .filter(region_id=delivery.schedule.region_id)
        .first()
    )
    return production_record(plant, now) if plant is not None else UNREAD


def read_outages(delivery: NotificationDelivery, now: datetime) -> None:
    """Every read of the outages that an email needs, in a transaction of its own. As in the email
    itself, a damaged question is only left out."""
    plant = report_plant(delivery)
    if plant is None:
        return
    zone = delivery.schedule.region.timezone
    today, tomorrow = slot_days(delivery)
    start, end = local_day_bounds(today, zone)[0], local_day_bounds(tomorrow, zone)[1]

    def questions() -> object:
        return open_loss_prompts_known_at(plant.pk, now, zone, contradictions={})

    with limited_transaction(READ_LIMIT):
        overlay_records(plant.pk, start, end, now)
        isolate_optional_part(delivery.pk, questions, None, event=OPEN_LOSS_PROMPT_FAILED)


def settle_unchecked_outages(delivery: NotificationDelivery, now: datetime) -> None:
    """Once the outages can be read, an email that left without them gets the ones its forecast
    was issued with, and the update rule compares it like any other."""
    read_outages(delivery, now)
    issue = cast(MethodIssue, delivery.method_issue)
    NotificationDelivery.objects.filter(outages_unchecked(now), pk=delivery.pk).update(
        tomorrow_overlay_revision_ids=sorted(row.revision_id for row in issued_overlays(issue))
    )


def compose(
    delivery: NotificationDelivery,
    now: datetime,
    *,
    plant: Plant | None = None,
    resolution_minutes: int | None = None,
    production: ProductionDays | None = None,
) -> PreparedForecast:
    """Composes as of `now`: the issues, their versions, reference morning and outages.
    Without `production`, read before the caller took its locks, it is read here."""
    outages_read = _outages_read(production)
    today, tomorrow = slot_days(delivery)
    plant = plant if plant is not None else report_plant(delivery)
    requested = plant_forecast_interval(plant, resolution_minutes)
    page_days = days_to_carry(delivery, plant.pk, now) if plant is not None else {}
    settled_days = without_provisional(page_days)
    days = _mailed_days(settled_days, today, outages_read=outages_read)
    update_statuses = safe_forecast_update_statuses(
        delivery, plant, days, now, outages_read=outages_read
    )
    selection = days.get(tomorrow)
    issue = selection.issue if selection is not None else None
    issue_version = selection.version if selection is not None else None
    same_day = days.get(today)
    today_issue = same_day.issue if same_day is not None else None
    today_issue_version = same_day.version if same_day is not None else None
    contradictions = (
        production.contradictions.items
        if production is not None and production.contradictions is not None
        else (limited_contradictions(delivery, now, None).items if outages_read else {})
    )
    context = report_context(
        delivery,
        days,
        plant=plant,
        known_at=now,
        resolution_minutes=requested,
        update_statuses=update_statuses,
        outages_read=outages_read,
        contradictions=contradictions,
        plan_answers=production.plan_answers if production else None,
        precomputed_return_hours=production.return_hours if production is not None else None,
    )
    if issue and not outages_read:
        context[OUTAGES_UNCHECKED_SINCE] = issue.reference_at.isoformat()
    latest_day = _latest_production_day(issue, issue_version, production) if issue else None
    record = production.record if production else delivery_record(delivery, now)
    if production:
        state = production.assumed_state
    else:
        state = limited_assumed_state(issue, issue_version) if issue else None
    if record.source is not RecordSource.UPLOAD and latest_day:
        context["latest_usable_production_day"] = latest_day
    if today in page_days and today not in settled_days:
        context["today_provisional"] = True
    if record.old_day:
        context["old_production_day"] = record.old_day.isoformat()
    if plant is not None and (question := question_for_update(delivery, plant, now)):
        context["zero_price_hours"] = question.as_dict()
    context |= _last_mail_context(
        delivery,
        production.last_mail if production else limited_last_mail(delivery, None),
        has_forecast=issue is not None,
    )
    if issue is None:
        missing = (
            production.missing_forecast if production else _limited_missing_forecast(delivery, now)
        )
        if missing:
            context["missing_forecast"] = missing
    elif to_check := _details_to_check(delivery, issue, issue_version):
        context["details_to_check"] = to_check
    today_row, tomorrow_row = cast(list[dict[str, object]], context["days"])
    tomorrow_payload = cast(dict[str, object] | None, tomorrow_row["normal"])
    tomorrow_figures = report_summary(tomorrow_payload)
    if (
        state
        and (state.stations_back or not state.whole_plant or context["open_losses"])
        and _has_data(tomorrow_payload)
        and tomorrow_payload is not None
        and not {"outage_adjusted", "outage_update_pending"}.intersection(
            cast(Sequence[str], tomorrow_payload.get("quality_flags", ()))
        )
    ):
        context["assumed_state"] = state.as_dict()
    unfinished = tomorrow_figures.get("energy_mwh") is None or not outages_read
    if unfinished and (later := later_mail_by(delivery, now)):
        context["later_mail_by"] = later.isoformat()
    return PreparedForecast(
        issue=issue,
        today_issue=today_issue,
        issue_version=issue_version,
        today_issue_version=today_issue_version,
        today_overlay_revision_ids=cast(list[int] | None, today_row["overlay_revision_ids"]),
        tomorrow_overlay_revision_ids=cast(list[int] | None, tomorrow_row["overlay_revision_ids"])
        if outages_read
        else None,
        today_served_minutes=cast(int | None, today_row["served_minutes"]),
        tomorrow_served_minutes=cast(int | None, tomorrow_row["served_minutes"]),
        today_update_status=cast(str, today_row["update_status"]),
        tomorrow_update_status=cast(str, tomorrow_row["update_status"]),
        kind=_message_kind(delivery, issue, now),
        context=context,
        update_causes=production.update_causes if production else (),
    )


def _message_matches_live(
    delivery: NotificationDelivery,
    plant: Plant | None,
    now: datetime,
    production: ProductionDays | None,
) -> bool:
    return (
        delivery_matches_live(delivery, plant, now, outages_read=_outages_read(production))
        and (not _outages_read(production) or _outages_hold(delivery, plant, now))
        and _question_holds(delivery, plant, now)
        and _last_mail_holds(delivery, production.last_mail if production else None)
    )


def _outages_hold(delivery: NotificationDelivery, plant: Plant | None, now: datetime) -> bool:
    """Also those of today: whether one goes on decides the other figure of tomorrow."""
    if plant is None or delivery.prepared_at is None:
        return True
    recorded_since = IncidentRevision.objects.filter(
        incident__plant_id=plant.pk, created_at__gt=delivery.prepared_at, created_at__lte=now
    )
    if not recorded_since.exists():
        return True
    zone = delivery.schedule.region.timezone
    (start, _), (_, end) = (local_day_bounds(day, zone) for day in slot_days(delivery))

    def as_known(moment: datetime) -> dict[int, tuple[object, ...]]:
        known = known_outages(plant.pk, start, end, moment)
        return {
            row.incident_id: (
                row.starts_at,
                row.ends_at,
                row.effect,
                row.stations_out,
                row.available_dc_mw,
                row.grid_limit_mw,
            )
            for row in (*known.stops, *(known.losses or ()))
        }

    return as_known(delivery.prepared_at) == as_known(now)


def _outages_were_read(delivery: NotificationDelivery) -> bool:
    message = cast(Mapping[str, Any], delivery.prepared_message or {})
    return OUTAGES_UNCHECKED_SINCE not in (message.get("report_context") or {})


def _question_holds(delivery: NotificationDelivery, plant: Plant | None, now: datetime) -> bool:
    if plant is None or delivery.gate != ForecastUpdateGate.PLAN:
        return True
    frozen = cast(Mapping[str, Any], delivery.prepared_message or {}).get("report_context") or {}
    question = question_for_update(delivery, plant, now)
    return frozen.get("zero_price_hours") == (question and question.as_dict())


def freeze_outdated(delivery: NotificationDelivery, now: datetime) -> bool:
    prepared_at = delivery.prepared_at
    return prepared_at is not None and (
        overdue(delivery, now)
        or morning_of(now) > morning_of(prepared_at)
        or later_mail_by(delivery, now) != later_mail_by(delivery, prepared_at)
    )


def discard_freeze(delivery: NotificationDelivery) -> tuple[str, ...]:
    """Only for a delivery known not sent; returns the fields to save."""
    _assign(delivery, _NOT_PREPARED)
    return tuple(_NOT_PREPARED)


def _assign(delivery: NotificationDelivery, values: Mapping[str, object]) -> None:
    for name, value in values.items():
        setattr(delivery, name, value)


def defer_for_morning_forecast(
    delivery: NotificationDelivery,
    now: datetime,
    *,
    outages_read: bool = True,
    on_unread: Callable[[], None] = lambda: None,
) -> bool:
    """Never loads the stored message."""
    if delivery.status not in _WAITING_STATUSES or not may_wait(delivery, now):
        return False
    prepared = list(
        NotificationDelivery.objects.filter(
            pk=delivery.pk, prepared_message__isnull=False
        ).values_list(KT("prepared_message__format"), flat=True)[:1]
    )
    has_prepared = bool(prepared)
    if has_prepared and prepared[0] == PreparedMessageFormat.PLAIN:
        return False
    plant = report_plant(delivery)
    if plant is None:
        return False
    morning_wait = (not has_prepared) and method_waiting(delivery, plant.pk, now)
    update_wait = False
    if not morning_wait or delivery.forecast_update_waited_at is None:
        update_wait = safe_forecast_update_waiting(
            delivery, plant, None, now, outages_read=outages_read, on_unread=on_unread
        )
    if not (morning_wait or update_wait):
        return False
    delivery.available_at = next_check(delivery, now)
    updated: list[str] = ["available_at"]
    if update_wait and delivery.forecast_update_waited_at is None:
        delivery.forecast_update_waited_at = now
        updated.append("forecast_update_waited_at")
    delivery.save(update_fields=updated)
    return True


def _prompt_key(item: Mapping[str, Any]) -> tuple[object, ...]:
    panels = item["panels_mwp"]
    contradiction = item.get("contradiction")
    contradiction_key = (
        (
            contradiction.get("starts_at"),
            contradiction.get("ends_at"),
            float(contradiction["peak_mw"]),
        )
        if isinstance(contradiction, Mapping)
        else None
    )
    return (
        item["effect"],
        item.get("grid_limit_mw"),
        item["since"],
        item.get("since_clock"),
        item["question"],
        None if panels is None else float(panels),
        item["stations_out_count"],
        tuple(item.get("stations_out") or ()),
        item.get("stated_end"),
        contradiction_key,
    )


def _remaining_open_losses(
    context: Mapping[str, Any],
    frozen_losses: list[dict[str, Any]],
    now: datetime,
    contradictions: ContradictionRead | None,
) -> list[dict[str, Any]]:
    """Without `contradictions`, read before the locks, they are read here; those that could not
    be read stay in the email as it was drawn up."""
    plant_id = context["plant_id"]
    if isinstance(plant_id, bool) or not isinstance(plant_id, int):
        raise ValueError("Frozen report context is missing plant_id.")
    fresh = [
        serialize_open_loss_prompt(prompt)
        for prompt in open_loss_prompts_known_at(
            plant_id,
            now,
            cast(str, context["timezone"]),
            contradictions=contradictions.items if contradictions else None,
        )
    ]
    unread = contradictions is not None and not contradictions.read
    available = Counter(_prompt_key(item) for item in fresh)
    kept: list[dict[str, Any]] = []
    for item in frozen_losses:
        key = _prompt_key(item)
        if unread and item.get("contradiction") is not None:
            kept.append(item)
        elif available[key] > 0:
            available[key] -= 1
            kept.append(item)
    return kept


def _refresh_open_losses(
    delivery: NotificationDelivery,
    payload: dict[str, Any],
    now: datetime,
    reading: AbstractContextManager[None] | None = None,
    contradictions: ContradictionRead | None = None,
) -> None:
    context = payload.get("report_context")
    if not isinstance(context, dict):
        return
    frozen_losses = context.get("open_losses")
    if (
        not isinstance(frozen_losses, list)
        or not frozen_losses
        or not all(isinstance(item, dict) for item in frozen_losses)
    ):
        return
    try:
        with reading or nullcontext():
            kept = _remaining_open_losses(context, frozen_losses, now, contradictions)
        if len(kept) == len(frozen_losses):
            return
        updated_context: dict[str, object] = {**context, "open_losses": kept}
        with translation.override(delivery.language):
            rendered = render_forecast_bodies(
                prepared_at=delivery.prepared_at or delivery.scheduled_for,
                report_context=updated_context,
                stale=delivery.forecast_kind == PreparedMessageKind.SAVED_COMPLETE,
                mail=replace(
                    forecast_mail(delivery, with_stop=payload.get("stop_footer") is True),
                    due_line=cast(str, payload["due_line"]),
                ),
                subject=cast(str, payload["subject"]),
            )
        updated_payload: dict[str, object] = {
            **payload,
            "body": rendered["body"],
            "html": rendered["html"],
            "report_context": updated_context,
        }
        NotificationDelivery.objects.filter(_proven_unsent_filter(delivery), pk=delivery.pk).update(
            prepared_message=updated_payload
        )
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, "notification_open_loss_refresh_failed", error, delivery_id=delivery.pk)
        return
    delivery.prepared_message = updated_payload


def _drop_questions_just_answered(delivery: NotificationDelivery, now: datetime) -> bool:
    """Call it under the plant's lock, which an answer takes too. A check that fails or takes too
    long leaves the email as it is, so that it still leaves on time."""
    if not NotificationDelivery.objects.filter(ASKS_ABOUT_LOSSES, pk=delivery.pk).exists():
        return False
    delivery.refresh_from_db(fields=("prepared_message",))
    frozen = cast(dict[str, Any], delivery.prepared_message)
    try:
        with transaction.atomic():
            _refresh_open_losses(delivery, frozen, now, limited_savepoint(READ_LIMIT))
    except DatabaseError as error:
        log_failure(logger, "notification_open_loss_refresh_failed", error, delivery_id=delivery.pk)
    return delivery.prepared_message is not frozen


def _prepare_loss_prompt(
    delivery: NotificationDelivery, context: Mapping[str, object]
) -> Mapping[str, object] | None:
    raw_losses = cast(list[Mapping[str, Any]], context.get("open_losses", []))
    units = DisplayUnits.from_payload(cast(Mapping[str, Any] | None, context.get("display_units")))
    mail = ForecastMail(
        footer="",
        plant_url="",
        outages_url=outages_url(delivery.schedule.region),
    )

    def format_prompt() -> Mapping[str, object]:
        prompts = open_loss_prompts(raw_losses)
        tomorrow_state = tomorrow_assumed_state(context)
        today_day, _ = slot_days(delivery)
        zone = cast(str | None, context.get("timezone")) or delivery.schedule.region.timezone
        with translation.override(delivery.language):
            return format_open_loss_prompt(
                prompts,
                units,
                mail,
                tomorrow_state=tomorrow_state,
                timezone=zone,
                today=today_day,
            )

    return isolate_optional_part(delivery.pk, format_prompt, None, event=OPEN_LOSS_PROMPT_FAILED)


def prepare_delivery(
    delivery: NotificationDelivery, now: datetime, production: ProductionDays | None = None
) -> None:
    if not is_proven_unsent(delivery):
        return
    if delivery.prepared_message is None:
        _freeze(delivery, compose(delivery, now, production=production), now)
    elif delivery.prepared_message.get("format") != PreparedMessageFormat.PLAIN:
        plant = report_plant(delivery)
        if _outages_were_read(delivery) == _outages_read(production) and _message_matches_live(
            delivery, plant, now, production
        ):
            _refresh_open_losses(
                delivery,
                delivery.prepared_message,
                now,
                contradictions=production.contradictions if production else None,
            )
        else:
            _recompose(delivery, plant, now, production)


def _recompose(
    delivery: NotificationDelivery,
    plant: Plant | None,
    now: datetime,
    production: ProductionDays | None,
) -> None:
    minutes = _frozen_resolution_minutes(delivery.prepared_message)
    frozen = cast(Mapping[str, Any], delivery.prepared_message or {}).get("report_context") or {}
    prepared = compose(
        delivery, now, plant=plant, resolution_minutes=minutes, production=production
    )
    last_mail = production.last_mail if production else None
    if last_mail is not None and not last_mail.read and "last_mail" in frozen:
        prepared.context["last_mail"] = frozen["last_mail"]
    _freeze(delivery, prepared, now)


def revalidate_before_transmit(
    delivery: NotificationDelivery, now: datetime, production: ProductionDays | None = None
) -> bool:
    """Check durable figure identity first; rebuild once if changed, else only drop the questions
    answered since; return whether the message is another one."""
    if not is_proven_unsent(delivery):
        return False
    production = _last_mail_under_lock(delivery, production)
    plant = report_plant(delivery)
    if _message_matches_live(delivery, plant, now, production):
        return _drop_questions_just_answered(delivery, now)
    delivery.refresh_from_db(fields=("prepared_message",))
    if (
        delivery.prepared_message is not None
        and delivery.prepared_message.get("format") == PreparedMessageFormat.PLAIN
    ):
        return False
    _recompose(delivery, plant, now, production)
    return True


def _update_lead(changed: ChangedHours | None, *, arrived: bool) -> str:
    """Without a comparison it names no day as the changed one."""
    if changed is None and arrived:
        return pgettext(
            "forecast mail update lead",
            "The forecast was updated and replaces the %(previous_time)s email.",
        )
    if changed is None:
        return pgettext(
            "forecast mail update lead",
            "The forecast was updated. If you received the %(previous_time)s email, "
            "use this one instead.",
        )
    if changed.only_today and arrived:
        return pgettext(
            "forecast mail update lead",
            "Today's forecast was updated and replaces the %(previous_time)s email. "
            "Tomorrow is unchanged.",
        )
    if changed.only_today:
        return pgettext(
            "forecast mail update lead",
            "Today's forecast was updated. If you received the %(previous_time)s email, "
            "use this one instead. Tomorrow is unchanged.",
        )
    if arrived:
        return pgettext(
            "forecast mail update lead",
            "The forecast for %(day)s was updated and replaces the %(previous_time)s email.",
        )
    return pgettext(
        "forecast mail update lead",
        "The forecast for %(day)s was updated. If you received the %(previous_time)s "
        "email, use this one instead.",
    )


def _mailed_context(mail: NotificationDelivery) -> Mapping[str, Any] | None:
    return cast(Mapping[str, Any], mail.prepared_message or {}).get("report_context")


def _told_days(prior: NotificationDelivery) -> Mapping[str, Any] | None:
    """What the last email said, with today as the last one that carried it said."""
    context, told = _mailed_context(prior), last_told_of_today(prior)
    earlier = _mailed_context(told) if told and told.pk != prior.pk else None
    if context is None or earlier is None:
        return context
    return {**context, "days": [earlier["days"][0], context["days"][1]]}


def _replaced_email(
    delivery: NotificationDelivery,
    prior: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> dict[str, object]:
    today, tomorrow = slot_days(delivery)
    timezone = delivery.schedule.region.timezone
    arrived = prior.status == NotificationDeliveryStatus.SENT

    def compared() -> ChangedHours:
        told = _told_days(prior)
        return changed_hours(told, prepared.context, prepared_at) if told else FIRST_FIGURES

    def details() -> list[str]:
        return [
            *([cause_line(prepared.update_causes)] if prepared.update_causes else []),
            *([changed_hours_line(changed, timezone)] if changed and changed.any else []),
        ]

    changed: ChangedHours | None = isolate_optional_part(
        delivery.pk, compared, None, event=UPDATE_DETAILS_FAILED
    )
    with translation.override(delivery.language):
        lead = _update_lead(changed, arrived=arrived) % {
            "day": assumed_day(tomorrow),
            "previous_time": update_moment_text(
                prior.sent_at or prior.transmit_started_at or prior.scheduled_for,
                timezone=timezone,
                today=today,
            ),
        }
        lines: list[str] = isolate_optional_part(
            delivery.pk, details, [], event=UPDATE_DETAILS_FAILED
        )

    def previous_total() -> float | None:
        told = _mailed_context(prior)
        return tomorrow_total(told) if arrived and told else None

    return {
        "update_lead": lead,
        "update_details": lines,
        "only_today_changed": changed is not None and changed.only_today,
        "previous_total_mwh": isolate_optional_part(
            delivery.pk, previous_total, None, event=PREVIOUS_TOTAL_FAILED
        ),
    }


def _freeze(
    delivery: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> None:
    context = prepared.context
    loss_prompt = _prepare_loss_prompt(delivery, context)
    if loss_prompt is None:
        context = {**context, "open_losses": []}
        loss_prompt = EMPTY_LOSS_PROMPT
    today_figures, tomorrow_figures = (
        cast(dict[str, object] | None, day["normal"])
        for day in cast(list[dict[str, object]], context["days"])
    )
    forecast_complete = report_summary(tomorrow_figures).get("energy_mwh") is not None
    if delivery.is_update and not forecast_complete:
        raise ValueError("An updated forecast must be complete.")
    if delivery.predecessor is not None:
        context = {
            **context,
            **_replaced_email(delivery, delivery.predecessor, prepared, prepared_at),
        }

    def rendered() -> EmailMultiAlternatives:
        return render_message(
            delivery,
            context,
            prepared_at=prepared_at,
            stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
            loss_prompt=loss_prompt,
        )

    days = cast(list[dict[str, object]], context["days"])
    message = None
    if any(day.get("return_hours") for day in days):
        message = isolate_optional_part(delivery.pk, rendered, None, event=OTHER_FIGURE_FAILED)
        if message is None:
            context = {
                **context,
                "days": [{k: v for k, v in day.items() if k != "return_hours"} for day in days],
            }
            days = cast(list[dict[str, object]], context["days"])
    if message is None and any(day["other"] for day in days):
        message = isolate_optional_part(delivery.pk, rendered, None, event=OTHER_FIGURE_FAILED)
        if message is None:
            context = {**context, "days": [{**day, "other": None} for day in days]}
    message = message or rendered()
    with translation.override(delivery.language):
        frozen_due_line = due_line(delivery)
    has_today = prepared.today_issue is not None and (
        _has_data(today_figures) or _has_data(tomorrow_figures)
    )
    values: dict[str, object] = {
        "method_issue": prepared.issue,
        "today_issue": prepared.today_issue if has_today else None,
        "method_issue_version": prepared.issue_version,
        "today_issue_version": prepared.today_issue_version if has_today else None,
        "today_overlay_revision_ids": prepared.today_overlay_revision_ids if has_today else None,
        "tomorrow_overlay_revision_ids": prepared.tomorrow_overlay_revision_ids,
        "today_served_minutes": prepared.today_served_minutes if has_today else None,
        "tomorrow_served_minutes": prepared.tomorrow_served_minutes,
        "today_update_status": prepared.today_update_status if has_today else "",
        "tomorrow_update_status": prepared.tomorrow_update_status,
        "prepared_at": prepared_at,
        "forecast_kind": prepared.kind,
        "forecast_complete": forecast_complete,
        "prepared_message": {
            **message_payload(message),
            "report_context": context,
            "due_line": frozen_due_line,
            "stop_footer": True,
        },
    }
    NotificationDelivery.objects.filter(_proven_unsent_filter(delivery), pk=delivery.pk).update(
        **values
    )
    _assign(delivery, values)
