from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum

from django.db.models import F, Q, Subquery

from pyracast.notifications.addressing import explicit_role
from pyracast.notifications.eligibility import awaits_first_approval, notifiable_regions
from pyracast.notifications.first_email import (
    FirstEmailWait,
    first_email_wait,
    without_an_email_yet,
)
from pyracast.notifications.first_schedule import FirstReader, first_email
from pyracast.notifications.models import (
    ForecastUpdates,
    NotificationDelivery,
    NotificationDeliveryError,
    PreparedMessageKind,
    RecipientRole,
    ReminderSchedule,
    ReminderState,
)
from pyracast.notifications.models import NotificationDeliveryStatus as Status
from pyracast.notifications.operations import list_refusal, recipient_limit
from pyracast.notifications.recipients import (
    NO_MEMBERS,
    Explicit,
    Resolved,
    Workspace,
    candidates,
    delivery_addresses,
    delivery_recipient_count,
    delivery_roles,
    disclosure_digest,
    effective,
    explicit_recipients,
    member_set_digest,
    placements,
    reads_people,
    recipient_key,
    stored_choices,
    workspace,
)
from pyracast.notifications.regular_plan import next_slot
from pyracast.notifications.unreachable_decisions import ReturnedAddress, returned_addresses
from pyracast.plants.models import Plant, PlantRegime, PlantRegimeRow
from pyracast.plants.plan_source import MARKET_ZONE, files_plan
from pyracast.regions.delivery import delivery_is_on, forecasts_off_since
from pyracast.regions.models import Region

STATE_OF_PAUSE: dict[str, ReminderState] = {
    NotificationDeliveryError.NO_RECIPIENTS: ReminderState.NO_RECIPIENTS,
    NotificationDeliveryError.INVALID_RECIPIENT: ReminderState.INVALID_RECIPIENT,
    NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED: ReminderState.OVER_RECIPIENT_LIMIT,
}


class MemberKind(StrEnum):
    ADMINISTRATOR = "administrator"
    MEMBER = "member"


@dataclass(frozen=True)
class MemberAddress:
    memberships: list[int]
    address: str
    kind: MemberKind
    role: RecipientRole | None
    placement: RecipientRole


@dataclass(frozen=True)
class AddedAddress:
    """`role` is the explicit choice the rule gives the address, `null` while none applies."""

    address: str
    role: RecipientRole | None
    placement: RecipientRole
    eligible: bool
    memberships: list[int]


@dataclass(frozen=True)
class AddressRole:
    address: str
    role: RecipientRole


@dataclass(frozen=True)
class ReminderAddresses:
    recipients: list[str]
    workspace_recipients: list[str]
    members: list[MemberAddress]
    added: list[AddedAddress]
    stopped: list[str]


@dataclass(frozen=True)
class ReminderDelivery:
    id: int
    scheduled_for: datetime
    is_update: bool
    status: str
    last_error: str
    forecast_status: str | None
    forecast_complete: bool | None
    collected_at: datetime | None
    late: bool | None
    source_age_seconds: float | None
    sent_at: datetime | None
    recipient_count: int | None
    recipients: list[str] | None
    recipient_roles: list[AddressRole] | None
    returned: list[ReturnedAddress] | None


@dataclass(frozen=True)
class ReminderOverview:
    enabled: bool
    state: ReminderState
    revision: int
    include_workspace_members: bool
    hide_recipients: bool
    language: str
    send_time: str
    updates: ForecastUpdates
    next_send_at: datetime | None
    files_plan: bool
    recipient_limit: int
    recipient_count: int
    workspace_member_count: int
    recipient_limit_exceeded: bool
    addresses: ReminderAddresses | None
    member_set: str | None
    deliveries: list[ReminderDelivery]
    forecasts_off_since: date | None
    first_email: FirstEmailWait | None
    awaits_first_approval: bool
    # Whom the first approval switches the email on for; `None` also once approved.
    first_email_to: FirstReader | None
    disclosure: str | None = None


@dataclass(frozen=True)
class ReminderOutcome:
    scheduled_for: datetime
    status: str
    last_error: str


@dataclass(frozen=True)
class ReminderSummary:
    state: ReminderState
    last_delivery: ReminderOutcome | None


@dataclass(frozen=True)
class Assessment:
    schedule: ReminderSchedule
    explicit: list[Explicit]
    recipients: list[str]
    state: ReminderState


def reminder_state(
    schedule: ReminderSchedule, now: datetime, *, notifiable: bool, refusal: str
) -> ReminderState:
    """The scheduler's own predicates, in its order, applied to the stored schedule."""
    if not delivery_is_on(schedule.region, now):
        return ReminderState.FORECASTS_OFF
    if not schedule.enabled:
        return ReminderState.PAUSED_BY_USER
    if not notifiable:
        return ReminderState.WAITING_FOR_APPROVAL
    return STATE_OF_PAUSE.get(refusal, ReminderState.SENDING)


def assess(
    schedules: Sequence[ReminderSchedule], members: Workspace, limit: int, now: datetime
) -> list[Assessment]:
    """Recipients and state of schedules of one workspace, in a fixed number of queries."""
    explicit = explicit_recipients(schedule.pk for schedule in schedules)
    notifiable = notifiable_regions((schedule.region_id for schedule in schedules), now)
    assessed = []
    for schedule in schedules:
        rows = explicit.get(schedule.pk, [])
        include = schedule.include_workspace_members
        recipients = effective(include, rows, members, stopped=schedule.stopped_recipients)
        read = reads_people(include, schedule.hide_recipients, rows)
        state = reminder_state(
            schedule,
            now,
            notifiable=schedule.region_id in notifiable,
            refusal=list_refusal(
                Resolved(rows, members if read else NO_MEMBERS, recipients), limit
            ),
        )
        assessed.append(Assessment(schedule, rows, recipients, state))
    return assessed


def _source_age(
    delivery: NotificationDelivery, collected_at: datetime | None, now: datetime
) -> float | None:
    if collected_at is None:
        return None
    basis = delivery.prepared_at or delivery.sent_at or now
    return max(0.0, (basis - collected_at).total_seconds())


def _delivery(
    delivery: NotificationDelivery,
    now: datetime,
    *,
    administrator: bool,
    returned: list[ReturnedAddress] | None,
) -> ReminderDelivery:
    issue = delivery.method_issue
    collected_at = (
        issue.slot_at
        if issue is not None
        and delivery.forecast_kind
        in (PreparedMessageKind.CURRENT, PreparedMessageKind.SAVED_COMPLETE)
        else None
    )
    age = _source_age(delivery, collected_at, now)
    count = delivery_recipient_count(delivery)
    shows_addresses = (
        administrator
        and count is not None
        and (delivery.recipient_count is None or bool(delivery.recipient_rows.all()))
    )
    addresses = delivery_addresses(delivery) if shows_addresses else None
    roles = delivery_roles(delivery) if shows_addresses else None
    return ReminderDelivery(
        id=delivery.pk,
        scheduled_for=delivery.scheduled_for,
        is_update=delivery.is_update,
        status=delivery.status,
        last_error=delivery.last_error,
        forecast_status=delivery.forecast_kind or None,
        forecast_complete=delivery.forecast_complete,
        collected_at=collected_at,
        late=delivery.sent_at - delivery.scheduled_for > timedelta(seconds=60)
        if delivery.sent_at and not delivery.is_update
        else None,
        source_age_seconds=age,
        sent_at=delivery.sent_at,
        recipient_count=count,
        recipients=addresses,
        recipient_roles=None
        if roles is None
        else [AddressRole(address, role) for address, role in roles],
        returned=returned,
    )


def _addresses(
    schedule: ReminderSchedule, assessment: Assessment, members: Workspace
) -> tuple[ReminderAddresses, str]:
    """The administrator's addresses and the `disclosure` digest of the placements they show."""
    explicit = assessment.explicit
    choices = stored_choices(schedule)
    typed = candidates([row.address for row in explicit], members, choices)
    sent = assessment.recipients
    placed = {
        recipient_key(address): role
        for address, role in zip(sent, placements(schedule, members, sent, choices), strict=True)
    }

    def placement(address: str) -> RecipientRole:
        return placed.get(recipient_key(address), RecipientRole.BCC)

    shown = ReminderAddresses(
        [row.address for row in explicit],
        list(members.addresses),
        [
            MemberAddress(
                list(member.memberships),
                member.address,
                MemberKind.ADMINISTRATOR if member.administrator else MemberKind.MEMBER,
                choices.of(member),
                placement(member.address),
            )
            for member in members.members
        ],
        [
            AddedAddress(
                row.address,
                explicit_role(candidate),
                placement(row.address),
                recipient_key(row.address) not in schedule.stopped_recipients
                and (not row.ties or bool(members.active & row.ties)),
                sorted(members.memberships(row.address)),
            )
            for row, candidate in zip(explicit, typed, strict=True)
        ],
        schedule.stopped_recipients,
    )
    return shown, disclosure_digest(schedule, members, sent, choices)


_INTERNAL_UPDATE = ~Q(gate="") & (
    Q(status=Status.SKIPPED, last_error__in=("", NotificationDeliveryError.RESTORED))
    | Q(status__in=(Status.PENDING, Status.RETRY), available_at__gt=F("cutoff_at"))
)


def region_files_plan(region: Region, now: datetime) -> bool:
    tomorrow = now.astimezone(MARKET_ZONE).date() + timedelta(days=1)
    latest = PlantRegime.objects.filter(plant__region=region).order_by("-revision").values("pk")[:1]
    row = (
        PlantRegimeRow.objects.filter(regime_id=Subquery(latest), first_day__lte=tomorrow)
        .only("licence_kind", "grid_level", "seller")
        .order_by("-first_day")
        .first()
    )
    return files_plan(region.timezone, row)


def _first_email(assessment: Assessment, now: datetime) -> FirstEmailWait | None:
    schedule = assessment.schedule
    if (
        assessment.state != ReminderState.SENDING
        or not without_an_email_yet().filter(pk=schedule.pk).exists()
    ):
        return None
    plant = Plant.objects.select_related("region").filter(region_id=schedule.region_id).first()
    return first_email_wait(plant, now) if plant else None


def reminder_overview(
    schedule: ReminderSchedule, now: datetime, *, administrator: bool
) -> ReminderOverview:
    """What the reminder screen shows; viewers get counts, only administrators addresses."""
    limit = recipient_limit()
    members = workspace(schedule.region.tenant_id)
    (assessment,) = assess([schedule], members, limit, now)
    addresses, disclosure = (
        _addresses(schedule, assessment, members) if administrator else (None, None)
    )
    awaiting = awaits_first_approval(schedule.region)
    start = first_email(schedule.region) if awaiting else None
    deliveries = (
        NotificationDelivery.objects.exclude(_INTERNAL_UPDATE)
        .filter(schedule__region_id=schedule.region_id)
        .select_related("method_issue")
        .only(
            "gate",
            "scheduled_for",
            "status",
            "last_error",
            "update_decision_reason",
            "forecast_kind",
            "forecast_complete",
            "prepared_at",
            "sent_at",
            "transmit_started_at",
            "recipient_count",
            "method_issue__slot_at",
        )
        .prefetch_related("recipient_rows")
        .order_by("-scheduled_for", "-pk")[:20]
    )
    returned = returned_addresses(schedule.region.tenant_id, deliveries) if administrator else {}
    slot = next_slot(schedule, now) if assessment.state == ReminderState.SENDING else None
    return ReminderOverview(
        enabled=schedule.enabled,
        state=assessment.state,
        revision=schedule.revision,
        include_workspace_members=schedule.include_workspace_members,
        hide_recipients=schedule.hide_recipients,
        language=schedule.language,
        send_time=schedule.send_time.strftime("%H:%M"),
        updates=ForecastUpdates(schedule.updates),
        next_send_at=slot if slot and delivery_is_on(schedule.region, slot) else None,
        files_plan=region_files_plan(schedule.region, now),
        recipient_limit=limit,
        recipient_count=len(assessment.recipients),
        workspace_member_count=len(members.addresses),
        recipient_limit_exceeded=len(assessment.recipients) > limit,
        addresses=addresses,
        member_set=member_set_digest(members) if administrator else None,
        deliveries=[
            _delivery(
                delivery,
                now,
                administrator=administrator,
                returned=returned.get(delivery.pk, []) if administrator else None,
            )
            for delivery in deliveries
        ],
        forecasts_off_since=forecasts_off_since(schedule.region, now),
        first_email=_first_email(assessment, now),
        awaits_first_approval=awaiting,
        first_email_to=start.reader if start else None,
        disclosure=disclosure,
    )


def reminder_summaries(
    tenant_id: int, region_ids: Sequence[int], now: datetime
) -> dict[int, ReminderSummary]:
    """Each saved schedule's state and latest delivery outcome, keyed by region."""
    schedules = list(
        ReminderSchedule.objects.filter(
            region_id__in=region_ids, region__tenant_id=tenant_id
        ).select_related("region")
    )
    if not schedules:
        return {}
    latest = {
        delivery.schedule_id: ReminderOutcome(
            delivery.scheduled_for, delivery.status, delivery.last_error
        )
        for delivery in NotificationDelivery.objects.exclude(_INTERNAL_UPDATE)
        .filter(schedule__in=schedules)
        .order_by("schedule_id", "-scheduled_for", "-pk")
        .distinct("schedule_id")
        .only("schedule", "scheduled_for", "status", "last_error")
    }
    return {
        assessment.schedule.region_id: ReminderSummary(
            assessment.state, latest.get(assessment.schedule.pk)
        )
        for assessment in assess(schedules, workspace(tenant_id), recipient_limit(), now)
    }


def plants_at_recipient_limit(tenant_id: int, now: datetime) -> int:
    """Plants whose reminders include the members, are sending and already reach the limit, so
    one more member pauses them."""
    schedules = list(
        ReminderSchedule.objects.filter(
            region__in=Region.objects.active().filter(tenant_id=tenant_id),
            enabled=True,
            include_workspace_members=True,
        ).select_related("region")
    )
    if not schedules:
        return 0
    limit = recipient_limit()
    return sum(
        assessment.state == ReminderState.SENDING and len(assessment.recipients) == limit
        for assessment in assess(schedules, workspace(tenant_id), limit, now)
    )
