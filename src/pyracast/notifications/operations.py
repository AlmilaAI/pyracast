from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import translation
from django.utils.translation import gettext

from pyracast.accounts.addresses import plain_address
from pyracast.accounts.authorization import (
    WorkspaceAccess,
    authorize,
    authorize_change,
    require_platform_admin,
)
from pyracast.accounts.models import Language, WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.local_time import CLOCK_PATTERN, slot_clock
from pyracast.notifications.cancellation import OPEN, cancel_open_deliveries
from pyracast.notifications.models import (
    MAX_REMINDER_TIMES,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationSettings,
    RecipientRole,
    ReminderSchedule,
)
from pyracast.notifications.recipients import (
    HIDDEN,
    NO_CHOICE,
    NO_MEMBERS,
    Choices,
    Explicit,
    Resolved,
    TypedChoice,
    Workspace,
    choices,
    disclosure_digest,
    effective,
    explicit_recipients,
    grouped_recipients,
    member_choices,
    member_set_digest,
    placements,
    planned_recipients,
    reads_people,
    recipient_key,
    store_member_choices,
    store_recipients,
    typed_choices,
    workspace,
    workspaces,
)
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region, active_region, approved_at_current_revision

RECIPIENT_MAX_LENGTH = 254


def validate_recipient(address: str) -> None:
    if len(address) > RECIPIENT_MAX_LENGTH:
        raise ValidationError(
            gettext("Recipient addresses cannot exceed %(limit)s characters."),
            params={"limit": RECIPIENT_MAX_LENGTH},
        )
    plain_address(address)


def recipient_refusal(recipients: list[str], limit: int) -> str:
    try:
        for address in recipients:
            validate_recipient(address)
    except ValidationError:
        return NotificationDeliveryError.INVALID_RECIPIENT
    if not recipients:
        return NotificationDeliveryError.NO_RECIPIENTS
    if len(recipients) > limit:
        return NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED
    return ""


def list_refusal(resolved: Resolved, limit: int) -> str:
    """Why the resolved list is not sent, or `""`; a read of people holding an address that is
    not plain refuses it first."""
    if resolved.members.holds_non_plain:
        return NotificationDeliveryError.INVALID_RECIPIENT
    return recipient_refusal(resolved.addresses, limit)


def _all_valid(addresses: list[str]) -> bool:
    try:
        for address in addresses:
            validate_recipient(address)
    except ValidationError:
        return False
    return True


def invalid_recipient_region_ids() -> set[int]:
    """Regions whose enabled reminders would go to an invalid address, or read people holding
    one, in at most three statements."""
    schedules: dict[int, tuple[int, bool, bool, int]] = {}
    rows: list[tuple[int, int, str, int | None]] = []
    for pk, region_id, include, hide, tenant_id, row, address, membership_id in (
        ReminderSchedule.objects.filter(
            active_region("region__"),
            approved_at_current_revision("region__"),
            enabled=True,
        )
        .order_by("pk", "recipient_rows__pk")
        .values_list(
            "pk",
            "region_id",
            "include_workspace_members",
            "hide_recipients",
            "region__tenant_id",
            "recipient_rows__pk",
            "recipient_rows__address",
            "recipient_rows__ties__membership_id",
        )
    ):
        schedules[pk] = (region_id, include, hide, tenant_id)
        if row is not None:
            rows.append((pk, row, address, membership_id))
    explicit = grouped_recipients(rows)
    read = {
        pk: reads_people(include, hide, explicit.get(pk, []))
        for pk, (_, include, hide, _) in schedules.items()
    }
    members = workspaces({tenant_id for pk, (*_, tenant_id) in schedules.items() if read[pk]})
    found = set()
    for pk, (region_id, include, _, tenant_id) in schedules.items():
        people = members[tenant_id] if read[pk] else NO_MEMBERS
        addresses = effective(include, explicit.get(pk, []), people)
        if people.holds_non_plain or not _all_valid(addresses):
            found.add(region_id)
    return found


SHARED_LIMIT = (
    "SELECT max_recipients FROM notifications_notificationsettings WHERE id = 1 FOR SHARE"
)


def recipient_limit(*, lock: bool = False) -> int:
    """`lock` holds a share lock until commit: readers never wait for each other, and the
    platform form's change of the limit waits for every check made under the old one."""
    if not lock:
        stored = NotificationSettings.objects.values_list("max_recipients", flat=True).first()
        return NotificationSettings().max_recipients if stored is None else stored
    with connection.cursor() as cursor:
        cursor.execute(SHARED_LIMIT)
        row = cursor.fetchone()
    if row is None:
        NotificationSettings.objects.get_or_create(pk=1)
        return recipient_limit(lock=True)
    return int(row[0])


@dataclass(frozen=True)
class RecipientLimitChange:
    previous: int
    current: int

    @property
    def changed(self) -> bool:
        return self.previous != self.current


def set_recipient_limit(actor: User, value: int, *, expected: int) -> RecipientLimitChange:
    """A value equal to the stored limit is reported unchanged before the stale check, so a
    repeated submit is not refused."""
    require_platform_admin(actor)
    with transaction.atomic():
        settings, _created = NotificationSettings.objects.select_for_update().get_or_create(pk=1)
        previous = settings.max_recipients
        if value == previous:
            return RecipientLimitChange(previous, previous)
        if previous != expected:
            raise ConflictError(
                ErrorCode.CONFLICT, gettext("The settings changed. Reload this page before saving.")
            )
        settings.max_recipients = value
        settings.full_clean()
        settings.save(update_fields=("max_recipients",))
        LogEntry.objects.create(
            user=actor,
            content_type=ContentType.objects.get_for_model(NotificationSettings),
            object_id=str(settings.pk),
            object_repr="Forecast email settings",
            action_flag=CHANGE,
            change_message=f"Recipient limit changed from {previous} to {value}.",
        )
    return RecipientLimitChange(previous, value)


@dataclass(frozen=True)
class AddressChoice:
    """`memberships` are the members of the address the form showed; `None` clears the choice."""

    address: str
    role: RecipientRole | None
    memberships: frozenset[int]


@dataclass(frozen=True)
class MemberChoice:
    """`memberships` and `address` are a member row the form showed; `None` deletes the choice."""

    memberships: frozenset[int]
    address: str
    role: RecipientRole | None


@dataclass(frozen=True)
class ReminderSettings:
    enabled: bool
    recipients: tuple[str, ...]
    include_workspace_members: bool
    times: tuple[str, ...]
    language: str


DEFAULT_SEND_TIME = "09:00"


def get_reminder_schedule(
    access: WorkspaceAccess, tenant_id: int, region_id: int, now: datetime
) -> tuple[ReminderSchedule, bool]:
    authority = authorize(access, tenant_id)
    region = Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
    schedule = ReminderSchedule.objects.filter(region=region).first() or ReminderSchedule(
        region=region,
        effective_from=now,
        language=translation.get_language(),
        hide_recipients=False,
        times=[DEFAULT_SEND_TIME],
    )
    schedule.region = region
    return schedule, authority.administrator


def _check_recipients(submitted: ReminderSettings) -> None:
    for address in submitted.recipients:
        try:
            validate_recipient(address)
        except ValidationError as error:
            raise ValidationError({"recipients": error}) from None
    if len({recipient_key(address) for address in submitted.recipients}) != len(
        submitted.recipients
    ):
        raise DomainError(ErrorCode.DUPLICATE_RECIPIENTS, field="recipients")
    if submitted.enabled and not (submitted.recipients or submitted.include_workspace_members):
        raise DomainError(ErrorCode.RECIPIENT_REQUIRED, field="recipients")


def _check_times(submitted: ReminderSettings) -> None:
    if any(CLOCK_PATTERN.fullmatch(clock) is None for clock in submitted.times):
        raise ValidationError(gettext("Reminder times must use HH:MM."))
    if len(set(submitted.times)) != len(submitted.times):
        raise DomainError(ErrorCode.DUPLICATE_REMINDER_TIMES, field="times")
    if submitted.enabled and not submitted.times:
        raise DomainError(ErrorCode.REMINDER_TIME_REQUIRED, field="times")
    if len(submitted.times) > MAX_REMINDER_TIMES:
        raise DomainError(
            ErrorCode.TOO_MANY_REMINDER_TIMES,
            gettext("This plant allows at most %(limit)s delivery times a day.")
            % {"limit": MAX_REMINDER_TIMES},
            field="times",
        )


def _check_enabling(region: Region) -> None:
    if not Region.objects.active().filter(approved_at_current_revision(), pk=region.pk).exists():
        raise DomainError(ErrorCode.PLANT_NOT_APPROVED, field="enabled")


def _check_recipient_limit(count: int, current: int, limit: int, unchanged_pause: bool) -> None:
    # A save that lowers an over-limit count, or only pauses the schedule, stays possible.
    if count > limit and not (count < current or unchanged_pause):
        raise DomainError(
            ErrorCode.RECIPIENT_LIMIT_EXCEEDED,
            gettext("This plant allows at most %(limit)s distinct recipient addresses in total.")
            % {"limit": limit},
            field="recipients",
        )


def _check_entries(entries: Iterable[AddressChoice | MemberChoice], members: Workspace) -> None:
    """Every entry names exactly the members of its address in this read of people."""
    if not all(members.are_members(entry.address, entry.memberships) for entry in entries):
        raise ConflictError(ErrorCode.REMINDER_SCHEDULE_CHANGED)


def _member_choices(selections: Sequence[MemberChoice]) -> dict[int, RecipientRole | None]:
    decided: dict[int, RecipientRole | None] = {}
    for choice in selections:
        decided.update(dict.fromkeys(choice.memberships, choice.role))
    return decided


def _typed_choice(entry: AddressChoice) -> TypedChoice:
    if entry.role is None:
        return NO_CHOICE
    if entry.role == RecipientRole.BCC:
        return HIDDEN
    return TypedChoice(entry.role, entry.memberships)


def _typed_choices(
    planned: Sequence[Explicit], stored: Choices, changes: Sequence[AddressChoice]
) -> list[TypedChoice]:
    named = {recipient_key(entry.address): entry for entry in changes}
    return [
        _typed_choice(entry)
        if (entry := named.get(recipient_key(row.address)))
        else stored.typed(row.address) or NO_CHOICE
        for row in planned
    ]


def _check_disclosure(
    schedule: ReminderSchedule,
    members: Workspace,
    planned: Sequence[Explicit],
    addresses: Sequence[str],
    roles: Sequence[TypedChoice],
    decided: dict[int, RecipientRole | None],
    submitted: str | None,
) -> None:
    """The administrator's preview digest binds the visible result about to be saved."""
    chosen = member_choices(schedule)
    for pk, role in decided.items():
        if role is None:
            chosen.pop(pk, None)
        else:
            chosen[pk] = role
    read = choices(
        [(row.address, role, row.ties) for row, role in zip(planned, roles, strict=True)], chosen
    )
    if submitted != disclosure_digest(schedule, members, addresses, read):
        raise ConflictError(ErrorCode.REMINDER_DISCLOSURE_CHANGED)


def record_schedule_update(actor: User, schedule: ReminderSchedule, resolved: Resolved) -> None:
    visible = [
        address
        for address, role in zip(
            resolved.addresses,
            placements(schedule, resolved.members, resolved.addresses),
            strict=True,
        )
        if role != RecipientRole.BCC
    ]
    record_audit(
        AuditAction.REMINDER_SCHEDULE_UPDATED,
        actor=actor,
        region=schedule.region,
        revision=schedule.region.revision,
        details={
            "schedule_revision": schedule.revision,
            "visible_recipients": len(visible),
            "visible_outside": sum(resolved.members.member(address) is None for address in visible),
        },
    )


def _cancel_withdrawn(
    schedule: ReminderSchedule, settings: ReminderSettings, now: datetime
) -> None:
    """Cancels the open deliveries this save takes away: every one when email is turned off,
    else those whose local clock is no longer a sending time."""
    deliveries = NotificationDelivery.objects.filter(schedule=schedule)
    if settings.enabled:
        timezone = schedule.region.timezone
        withdrawn = [
            pk
            for pk, slot in deliveries.filter(OPEN, gate="").values_list("pk", "scheduled_for")
            if slot_clock(slot, timezone) not in settings.times
        ]
        deliveries = deliveries.filter(pk__in=withdrawn)
    cancel_open_deliveries(deliveries, NotificationDeliveryError.CANCELLED_BY_SETTINGS_CHANGE, now)


def configure_reminders(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    *,
    enabled: bool,
    recipients: list[str],
    times: list[str],
    language: str,
    include_workspace_members: bool = False,
    now: datetime,
    expected_member_set: str | None,
    expected_revision: int | None = None,
    hide_recipients: bool = True,
    address_roles: Sequence[AddressChoice] | None = None,
    member_roles: Sequence[MemberChoice] | None = None,
    disclosure: str | None = None,
    preview: bool = False,
) -> ReminderSchedule:
    """`expected_revision` and `expected_member_set` are what the administrator's form was
    read at; a schedule changed or a member who left or joined since then is refused instead of
    overwritten. The member set is required: `None` is refused like a stale one. A visible result
    is saved only with the `disclosure` of its preview; a preview binds nothing."""
    if now.tzinfo is None:
        raise ValidationError("An aware timestamp is required.")
    if language not in Language.values:
        raise ValidationError(gettext("A supported reminder language is required."))
    submitted = ReminderSettings(
        enabled,
        tuple(address.strip() for address in recipients),
        include_workspace_members,
        tuple(sorted(times)),
        language,
    )
    with transaction.atomic():
        actor = authorize_change(access, tenant_id, role=WorkspaceRole.ADMIN).user
        limit = recipient_limit(lock=True)
        region = (
            Region.objects.active()
            .select_for_update(of=("self",))
            .get(pk=region_id, tenant_id=tenant_id)
        )
        schedule, created = ReminderSchedule.objects.get_or_create(
            region=region, defaults={"effective_from": now}
        )
        schedule.region = region
        if expected_revision is not None and expected_revision != schedule.revision:
            raise ConflictError(ErrorCode.REMINDER_SCHEDULE_CHANGED)
        explicit = explicit_recipients([schedule.pk])[schedule.pk]
        stored = ReminderSettings(
            schedule.enabled,
            tuple(row.address for row in explicit),
            schedule.include_workspace_members,
            tuple(schedule.times),
            schedule.language,
        )
        _check_recipients(submitted)
        _check_times(submitted)
        if enabled and (created or not stored.enabled):
            _check_enabling(region)
        members = workspace(tenant_id)
        if expected_member_set != member_set_digest(members):
            raise ConflictError(ErrorCode.REMINDER_SCHEDULE_CHANGED)
        _check_entries([*(address_roles or ()), *(member_roles or ())], members)
        decided = _member_choices(member_roles or ())
        current = len(effective(stored.include_workspace_members, explicit, members))
        planned = planned_recipients(members, explicit, submitted.recipients)
        schedule.include_workspace_members = include_workspace_members
        unchanged_pause = not enabled and replace(submitted, enabled=stored.enabled) == stored
        addresses = effective(include_workspace_members, planned, members)
        _check_recipient_limit(len(addresses), current, limit, unchanged_pause)
        stored_typed = typed_choices(schedule)
        stored_roles = [choice for _, choice, _ in stored_typed]
        roles = _typed_choices(planned, choices(stored_typed, {}), address_roles or ())
        mode = schedule.hide_recipients != hide_recipients
        schedule.hide_recipients = hide_recipients
        if not preview and not hide_recipients:
            _check_disclosure(schedule, members, planned, addresses, roles, decided, disclosure)
        rows = store_recipients(
            schedule, explicit, planned, selected_roles=roles, stored_roles=stored_roles
        )
        chosen = store_member_choices(schedule, decided)
        _cancel_withdrawn(schedule, submitted, now)
        schedule.enabled, schedule.times, schedule.language = (
            enabled,
            list(submitted.times),
            language,
        )
        configured = created or submitted != stored or mode or roles != stored_roles or chosen
        if configured:
            schedule.configured_by = actor
            schedule.effective_from = now
        if configured or rows:
            schedule.revision += 1
            schedule.save()
            record_schedule_update(actor, schedule, Resolved(planned, members, addresses))
        return schedule
