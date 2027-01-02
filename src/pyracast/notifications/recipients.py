import hashlib
import json
import string
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from email import policy
from email.parser import BytesParser
from typing import Literal

from allauth.account.models import EmailAddress
from django.core.mail import EmailMessage
from django.db import connection
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone

from pyracast.accounts.addresses import is_plain
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.mail.policy import wire_policy
from pyracast.notifications.addressing import Candidate, members_choice, roles
from pyracast.notifications.models import (
    DeliveryRecipient,
    ForecastUpdateMailReason,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.unreachable import (
    close_departed,
    close_unlisted,
    hold_for_administrator,
    open_entries,
    tell_administrator,
    unreached,
)
from pyracast.regions.models import Region

OPEN_DELIVERIES = (
    NotificationDeliveryStatus.PENDING,
    NotificationDeliveryStatus.RETRY,
    NotificationDeliveryStatus.SENDING,
    NotificationDeliveryStatus.UNCERTAIN,
)


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def recipient_key(address: str) -> str:
    """The identity of an address: its exact text with only `A`-`Z` lower-cased."""
    return address.translate(_ASCII_LOWER)


def recipient_keys(addresses: Iterable[str]) -> set[str]:
    return {recipient_key(address) for address in addresses if address.strip()}


@dataclass(frozen=True)
class Explicit:
    """An address the administrator entered, eligible while untied or while any tie is active."""

    address: str
    ties: frozenset[int]


@dataclass(frozen=True)
class Person:
    membership: int
    administrator: bool
    active: bool
    primary: str
    verified: frozenset[str]


@dataclass(frozen=True)
class Member:
    """A verified primary address of active members, in the lowest membership's spelling."""

    address: str
    memberships: tuple[int, ...]
    administrator: bool


@dataclass(frozen=True)
class Workspace:
    """`holds_non_plain`: a person of the read, active or not, holds a primary or verified
    address that is not plain, so a list that reads these people is not sent."""

    active: frozenset[int]
    _members: Mapping[str, Member]
    _holders: Mapping[str, frozenset[int]]
    holds_non_plain: bool = False

    @property
    def members(self) -> tuple[Member, ...]:
        return tuple(self._members.values())

    @property
    def addresses(self) -> tuple[str, ...]:
        return tuple(member.address for member in self._members.values())

    def member(self, address: str) -> Member | None:
        return self._members.get(recipient_key(address))

    def memberships(self, address: str) -> frozenset[int]:
        found = self.member(address)
        return frozenset(found.memberships) if found else frozenset()

    def are_members(self, address: str, memberships: Collection[int]) -> bool:
        """Whether these are exactly the members of the address in this read of people."""
        return self.memberships(address) == frozenset(memberships)

    def holders(self, address: str) -> frozenset[int]:
        """Memberships whose accounts hold this key verified, including inactive accounts."""
        return self._holders.get(recipient_key(address), frozenset())


NO_MEMBERS = Workspace(frozenset(), {}, {})


def workspace(tenant_id: int) -> Workspace:
    return workspaces([tenant_id])[tenant_id]


def workspaces(tenant_ids: Iterable[int], *, leaving: Collection[int] = ()) -> dict[int, Workspace]:
    """Read memberships, primary spelling and verification in one database snapshot."""
    ids = set(tenant_ids)
    rows = Membership.objects.filter(tenant_id__in=ids)
    if leaving:
        rows = rows.exclude(pk__in=leaving)
    people: dict[int, dict[int, Person]] = {pk: {} for pk in ids}
    for tenant_id, pk, role, active, primary, address, verified in rows.order_by(
        "pk", "user__emailaddress__pk"
    ).values_list(
        "tenant_id",
        "pk",
        "role",
        "user__is_active",
        "user__email",
        "user__emailaddress__email",
        "user__emailaddress__verified",
    ):
        known = people[tenant_id].get(pk) or Person(
            pk, role == WorkspaceRole.ADMIN, active, primary, frozenset()
        )
        if verified:
            known = replace(known, verified=known.verified | {address})
        people[tenant_id][pk] = known
    return {tenant_id: _workspace(list(found.values())) for tenant_id, found in people.items()}


def _workspace(people: Sequence[Person]) -> Workspace:
    grouped: dict[str, list[Person]] = {}
    holders: dict[str, set[int]] = defaultdict(set)
    for person in people:
        key = recipient_key(person.primary)
        verified = recipient_keys(person.verified)
        if person.active and key in verified:
            grouped.setdefault(key, []).append(person)
        for verified_key in verified:
            holders[verified_key].add(person.membership)
    return Workspace(
        frozenset(person.membership for person in people if person.active),
        {
            key: Member(
                found[0].primary,
                tuple(person.membership for person in found),
                any(person.administrator for person in found),
            )
            for key, found in grouped.items()
        },
        {key: frozenset(found) for key, found in holders.items()},
        not all(
            is_plain(address)
            for person in people
            for address in (person.primary, *person.verified)
            if address.strip()
        ),
    )


def grouped_recipients(
    rows: Iterable[tuple[int, int, str, int | None]],
) -> dict[int, list[Explicit]]:
    """Rows of (schedule id, recipient id, address, tied membership id or None), one per tie."""
    found: dict[int, tuple[int, str, set[int]]] = {}
    for schedule_id, pk, address, membership_id in rows:
        ties = found.setdefault(pk, (schedule_id, address, set()))[2]
        if membership_id is not None:
            ties.add(membership_id)
    grouped: dict[int, list[Explicit]] = defaultdict(list)
    for schedule_id, address, ties in found.values():
        grouped[schedule_id].append(Explicit(address, frozenset(ties)))
    return grouped


def explicit_recipients(schedule_ids: Iterable[int | None]) -> dict[int, list[Explicit]]:
    return grouped_recipients(
        ReminderRecipient.objects.filter(schedule_id__in=[pk for pk in schedule_ids if pk])
        .order_by("pk")
        .values_list("schedule_id", "pk", "address", "ties__membership_id")
    )


def needs_members(include_workspace_members: bool, explicit: Sequence[Explicit]) -> bool:
    return include_workspace_members or any(row.ties for row in explicit)


def effective(
    include_workspace_members: bool,
    explicit: Sequence[Explicit],
    members: Workspace,
    *,
    stopped: Collection[str],
) -> list[str]:
    addresses: dict[str, str] = {}
    for row in explicit:
        if not row.ties or members.active & row.ties:
            addresses.setdefault(recipient_key(row.address), row.address)
    if include_workspace_members:
        for address in members.addresses:
            addresses.setdefault(recipient_key(address), address)
    return [address for key, address in addresses.items() if key not in stopped]


@dataclass(frozen=True)
class Resolved:
    """A schedule's typed rows, the workspace read with them and the addresses they permit."""

    explicit: list[Explicit]
    members: Workspace
    addresses: list[str]


def reads_people(
    include_workspace_members: bool, hide_recipients: bool, explicit: Sequence[Explicit]
) -> bool:
    """Whether the list depends on the workspace's people: for its members or for placement."""
    return needs_members(include_workspace_members, explicit) or not hide_recipients


def resolve_schedules(schedules: Sequence[ReminderSchedule]) -> list[Resolved]:
    explicit = explicit_recipients(schedule.pk for schedule in schedules)
    inputs = [(schedule, explicit.get(schedule.pk, [])) for schedule in schedules]
    members = workspaces(
        schedule.region.tenant_id
        for schedule, rows in inputs
        if reads_people(schedule.include_workspace_members, schedule.hide_recipients, rows)
    )
    resolved = []
    for schedule, rows in inputs:
        include = schedule.include_workspace_members
        people = (
            members[schedule.region.tenant_id]
            if reads_people(include, schedule.hide_recipients, rows)
            else NO_MEMBERS
        )
        resolved.append(
            Resolved(
                rows, people, effective(include, rows, people, stopped=schedule.stopped_recipients)
            )
        )
    return resolved


def resolve(schedule: ReminderSchedule) -> Resolved:
    (resolved,) = resolve_schedules([schedule])
    return resolved


def effective_recipients(schedule: ReminderSchedule) -> list[str]:
    return resolve(schedule).addresses


@dataclass(frozen=True)
class TypedChoice:
    """`members` are the address's members when its To or Cc was chosen."""

    role: str
    members: frozenset[int] = frozenset()
    address_only_bcc: bool = False

    @property
    def hides_tied_members(self) -> bool:
        return self.role == RecipientRole.BCC and not self.address_only_bcc


NO_CHOICE = TypedChoice("")
HIDDEN = TypedChoice(RecipientRole.BCC)


@dataclass(frozen=True)
class Choices:
    _typed: Mapping[str, TypedChoice]
    _chosen: Mapping[int, RecipientRole]
    _hidden_ties: frozenset[int] = frozenset()

    def typed(self, address: str) -> TypedChoice | None:
        return self._typed.get(recipient_key(address))

    def of(self, member: Member) -> RecipientRole | None:
        return members_choice(self._chosen[pk] for pk in member.memberships if pk in self._chosen)

    def hides(self, member: Member) -> bool:
        """Whether one of the members is tied to a typed row whose choice is Hidden."""
        return not self._hidden_ties.isdisjoint(member.memberships)


TypedRow = tuple[str, TypedChoice, frozenset[int]]


def choices(typed: Iterable[TypedRow], chosen: Mapping[int, RecipientRole]) -> Choices:
    """A schedule holds one typed row per key."""
    rows = list(typed)
    return Choices(
        {recipient_key(address): choice for address, choice, _ in rows if choice.role},
        chosen,
        frozenset(pk for _, choice, ties in rows if choice.hides_tied_members for pk in ties),
    )


def typed_choices(schedule: ReminderSchedule) -> list[TypedRow]:
    """Each typed row's address, choice and ties, in one statement."""
    found: dict[int, tuple[str, TypedChoice, set[int]]] = {}
    for pk, address, role, members, address_only_bcc, tie in (
        ReminderRecipient.objects.filter(schedule_id=schedule.pk)
        .order_by("pk")
        .values_list(
            "pk", "address", "role", "role_members", "address_only_bcc", "ties__membership_id"
        )
    ):
        choice = TypedChoice(role, frozenset(members), address_only_bcc)
        row = found.setdefault(pk, (address, choice, set()))
        if tie is not None:
            row[2].add(tie)
    return [(address, choice, frozenset(ties)) for address, choice, ties in found.values()]


def member_choices(schedule: ReminderSchedule) -> dict[int, RecipientRole]:
    chosen = ReminderMemberRole.objects.filter(schedule_id=schedule.pk)
    return {pk: RecipientRole(role) for pk, role in chosen.values_list("membership_id", "role")}


def stored_choices(schedule: ReminderSchedule) -> Choices:
    return choices(typed_choices(schedule), member_choices(schedule))


def candidates(
    addresses: Sequence[str], members: Workspace, selections: Choices
) -> list[Candidate]:
    found = []
    for address in addresses:
        member, typed = members.member(address), selections.typed(address)
        found.append(
            Candidate(
                address,
                member=member is not None,
                administrator=member is not None and member.administrator,
                chosen=selections.of(member) if member else None,
                typed=RecipientRole(typed.role) if typed else None,
                counts=typed is None or members.are_members(address, typed.members),
                tied_hidden=member is not None and selections.hides(member),
            )
        )
    return found


def placements(
    schedule: ReminderSchedule,
    members: Workspace,
    addresses: Sequence[str],
    read: Choices | None = None,
) -> list[RecipientRole]:
    """The header of each address of the list; a schedule sent hidden, or a read of people
    holding an address that is not plain, reads no choice and hides every address."""
    hidden = schedule.hide_recipients or members.holds_non_plain
    found = (
        [Candidate(address) for address in addresses]
        if hidden
        else candidates(addresses, members, stored_choices(schedule) if read is None else read)
    )
    return roles(
        found,
        hide_recipients=hidden,
        include_workspace_members=schedule.include_workspace_members,
    )


Headers = tuple[list[str], list[str], list[str]]


def headers(addresses: Sequence[str], placed: Sequence[RecipientRole]) -> Headers:
    """`To`, `Cc` and `Bcc`, each key once in its address's text at its first placement."""
    found: dict[RecipientRole, list[str]] = {role: [] for role in RecipientRole}
    keys: set[str] = set()
    for address, role in zip(addresses, placed, strict=True):
        if (key := recipient_key(address)) not in keys:
            keys.add(key)
            found[role].append(address)
    return found[RecipientRole.TO], found[RecipientRole.CC], found[RecipientRole.BCC]


def disclosure_digest(
    schedule: ReminderSchedule,
    members: Workspace,
    addresses: Sequence[str],
    read: Choices | None = None,
) -> str:
    """A digest of the mode, the exact `To` and `Cc` lists the configuration places and the
    active members it was placed for, so a save previewed before a member left is refused."""
    to, cc, _ = headers(addresses, placements(schedule, members, addresses, read))
    shown = {
        "hidden": schedule.hide_recipients,
        "to": to,
        "cc": cc,
        "members": sorted(members.active),
    }
    canonical = json.dumps(shown, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def member_set_digest(members: Workspace) -> str:
    """A digest of the active memberships, so a draft opened before one left or joined is
    refused."""
    canonical = json.dumps(sorted(members.active), separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _lists(raw: bytes) -> tuple[list[str] | None, ...]:
    """Each header's addr-specs, `[]` when absent, `None` when repeated, empty or defective."""
    parsed = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    found: list[list[str] | None] = []
    for name in ("To", "Cc", "Bcc"):
        values = parsed.get_all(name) or []
        if not values:
            found.append([])
        elif len(values) > 1 or values[0].defects or not values[0].addresses:
            found.append(None)
        else:
            found.append([address.addr_spec for address in values[0].addresses])
    return tuple(found)


def serialized_headers(message: EmailMessage) -> dict[str, tuple[list[str] | None, ...]]:
    """`To`, `Cc` and `Bcc` read back from the bytes each transport writes: SMTP under either
    body type, and Gmail, which also writes the hidden list into the message."""
    seven_bit = message.message(policy=wire_policy(eight_bit=False))
    eight_bit = message.message(policy=wire_policy(eight_bit=True))
    found = {"smtp 7bit": _lists(seven_bit.as_bytes()), "smtp 8bit": _lists(eight_bit.as_bytes())}
    if message.bcc:
        eight_bit["Bcc"] = ", ".join(message.bcc)
    found["gmail"] = _lists(eight_bit.as_bytes())
    return found


def carries_exactly(message: EmailMessage, placed: Headers) -> bool:
    """Whether every address is plain and the envelope and every serialization carry exactly
    the placed `To`, `Cc` and `Bcc`, in order."""
    to, cc, bcc = placed
    if not all(is_plain(address) for address in (*to, *cc, *bcc)):
        return False
    if list(message.recipients()) != [*to, *cc, *bcc]:
        return False
    expected = {"smtp 7bit": (to, cc, []), "smtp 8bit": (to, cc, []), "gmail": (to, cc, bcc)}
    return serialized_headers(message) == expected


def planned_recipients(
    members: Workspace, stored: Sequence[Explicit], addresses: Sequence[str]
) -> list[Explicit]:
    """Each address keeps its ties and gains those of the members who hold it now, so an email
    change of its member never makes it an external address."""
    ties: dict[str, frozenset[int]] = defaultdict(frozenset)
    for row in stored:
        ties[recipient_key(row.address)] |= row.ties
    return [
        Explicit(address, ties.get(recipient_key(address), frozenset()) | members.holders(address))
        for address in addresses
    ]


def store_recipients(
    schedule: ReminderSchedule,
    stored: Sequence[Explicit],
    planned: Sequence[Explicit],
    *,
    selected_roles: Sequence[TypedChoice],
    stored_roles: Sequence[TypedChoice],
) -> bool:
    """Rewrites the rows when they, their ties or their aligned choices differ; whether it did."""
    if list(stored) == list(planned) and list(selected_roles) == list(stored_roles):
        return False
    ReminderRecipient.objects.filter(schedule=schedule).delete()
    rows = ReminderRecipient.objects.bulk_create(
        ReminderRecipient(
            schedule=schedule,
            address=row.address,
            key=recipient_key(row.address),
            role=choice.role,
            role_members=sorted(choice.members),
            address_only_bcc=choice.address_only_bcc,
        )
        for row, choice in zip(planned, selected_roles, strict=True)
    )
    ReminderRecipientTie.objects.bulk_create(
        ReminderRecipientTie(recipient=stored_row, membership_id=membership_id)
        for stored_row, row in zip(rows, planned, strict=True)
        for membership_id in sorted(row.ties)
    )
    return True


def store_member_choices(
    schedule: ReminderSchedule, selections: Mapping[int, RecipientRole | None]
) -> bool:
    """Stores or, for `None`, deletes each named membership's choice; whether any changed."""
    rows = ReminderMemberRole.objects.filter(schedule=schedule)
    stored = dict(rows.filter(membership_id__in=selections).values_list("membership_id", "role"))
    deleted = [pk for pk, role in selections.items() if role is None and pk in stored]
    changed = {pk: role for pk, role in selections.items() if role and stored.get(pk) != role}
    if deleted:
        rows.filter(membership_id__in=deleted).delete()
    ReminderMemberRole.objects.bulk_create(
        (
            ReminderMemberRole(schedule=schedule, membership_id=pk, role=role)
            for pk, role in changed.items()
        ),
        update_conflicts=True,
        unique_fields=("schedule", "membership"),
        update_fields=("role",),
    )
    return bool(deleted or changed)


def freeze_recipients(delivery: NotificationDelivery, addresses: Sequence[str]) -> None:
    DeliveryRecipient.objects.bulk_create(
        DeliveryRecipient(delivery=delivery, address=address, key=recipient_key(address))
        for address in addresses
    )


def narrow_recipients(
    delivery: NotificationDelivery, current: Sequence[str], *, leaving: bool = False
) -> list[str]:
    """Deletes the candidate rows that are revoked or no longer current; rows never return.
    As the email leaves, paused ones are left out but keep their rows for the day's next email;
    if nobody else is left, they are mailed all the same: no plant's email ends by itself."""
    keys = {recipient_key(address) for address in current}
    candidates = DeliveryRecipient.objects.filter(delivery=delivery).order_by("pk")
    rows = list(candidates.annotate(unreached=unreached() if leaving else Value(value=False)))
    kept = [row for row in rows if not row.revoked and row.key in keys]
    if excluded := [row.pk for row in rows if row not in kept]:
        DeliveryRecipient.objects.filter(pk__in=excluded).delete()
    if leaving:
        kept = [row for row in kept if not row.unreached] or kept
    return [row.address for row in kept]


def record_roles(
    delivery: NotificationDelivery, addresses: Sequence[str], placed: Sequence[RecipientRole]
) -> None:
    """Writes every remaining row's header of this attempt and who is left out of it, so a retry
    keeps nothing of an earlier one."""
    keys = {
        role: [
            recipient_key(address)
            for address, given in zip(addresses, placed, strict=True)
            if given == role
        ]
        for role in (RecipientRole.TO, RecipientRole.CC)
    }
    DeliveryRecipient.objects.filter(delivery=delivery).update(
        paused=~Q(key__in=[recipient_key(address) for address in addresses]),
        role=Case(
            *(When(key__in=found, then=Value(role)) for role, found in keys.items() if found),
            default=Value(RecipientRole.BCC),
        ),
    )


def _written_for(delivery: NotificationDelivery) -> list[DeliveryRecipient]:
    return [
        row
        for row in delivery.recipient_rows.all()
        if delivery.transmit_started_at is not None or not row.revoked
    ]


def _envelope(delivery: NotificationDelivery) -> list[DeliveryRecipient]:
    return [row for row in _written_for(delivery) if not row.paused]


def delivery_addresses(delivery: NotificationDelivery) -> list[str]:
    """The envelope once the transmit marker is set, otherwise the rows not revoked."""
    return [row.address for row in _envelope(delivery)]


def original_addresses(delivery: NotificationDelivery) -> list[str]:
    """Whom the email was written for, also those a pause left out of it."""
    return [row.address for row in _written_for(delivery)]


def delivery_recipient_count(delivery: NotificationDelivery) -> int | None:
    """None when nobody knows: a slot recorded after a restore without an envelope may have
    gone out from the older database to whoever its recipients were then."""
    if delivery.recipient_count is not None:
        return delivery.recipient_count
    envelope = _envelope(delivery)
    if not envelope and (
        delivery.last_error == NotificationDeliveryError.RESTORED
        or delivery.update_decision_reason == ForecastUpdateMailReason.RESTORED
    ):
        return None
    return len(envelope)


def delivery_roles(delivery: NotificationDelivery) -> list[tuple[str, RecipientRole]] | None:
    """Only for a message that reached or may have reached anyone: a rejected one showed none."""
    if delivery.status not in (
        NotificationDeliveryStatus.SENT,
        NotificationDeliveryStatus.UNCERTAIN,
    ):
        return None
    return [(row.address, RecipientRole(row.role)) for row in _envelope(delivery)]


def _held_keys(account_id: int, keys: Collection[str]) -> set[str]:
    """Read other verified holders after the region locks, including confirmations during waits."""
    if not keys:
        return set()
    with connection.cursor() as cursor:
        cursor.execute(
            """SELECT email FROM account_emailaddress
            WHERE verified AND user_id <> %s
              AND translate(email COLLATE "C", %s, %s) = ANY(%s)""",
            [account_id, string.ascii_uppercase, string.ascii_lowercase, list(keys)],
        )
        return {recipient_key(email) for (email,) in cursor.fetchall()}


@dataclass
class Departure:
    exclusive_keys: set[str]
    recipient_ids_to_delete: set[int] = field(default_factory=set)
    ties: set[int] = field(default_factory=set)
    schedules: set[int] = field(default_factory=set)
    recipient_ids_to_lock: set[int] = field(default_factory=set)
    tied_keys: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))

    def apply(self) -> Counter[str]:
        recipients = ReminderRecipient.objects.filter(pk__in=self.recipient_ids_to_lock)
        ties = ReminderRecipientTie.objects.filter(
            Q(pk__in=self.ties) | Q(recipient_id__in=self.recipient_ids_to_delete)
        )
        list(recipients.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
        list(ties.select_for_update(of=("self",)).order_by("pk").values_list("pk", flat=True))
        changes: Counter[str] = Counter()
        changes.update(recipients.filter(pk__in=self.recipient_ids_to_delete).delete()[1])
        changes.update(ties.filter(pk__in=self.ties).delete()[1])
        changes[ReminderSchedule._meta.label] += ReminderSchedule.objects.filter(
            pk__in=self.schedules
        ).update(revision=F("revision") + 1)
        return +changes


def plan_departure(
    account_id: int, leaving: frozenset[int], region_ids: Collection[int], keys: set[str]
) -> Departure:
    """A row goes when its key is one of the person's addresses no other account holds
    verified, or when every tie it has is a leaving membership; otherwise only the leaving
    ties go."""
    departure = Departure(keys - _held_keys(account_id, keys))
    rows = (
        ReminderRecipient.objects.filter(schedule__region_id__in=region_ids)
        .filter(Q(key__in=departure.exclusive_keys) | Q(ties__membership_id__in=leaving))
        .distinct()
        .prefetch_related("ties")
        .order_by("pk")
    )
    for row in rows:
        ties = list(row.ties.all())
        leaving_ties = {tie.pk for tie in ties if tie.membership_id in leaving}
        if leaving_ties:
            departure.tied_keys[row.schedule_id].add(row.key)
        if row.key in departure.exclusive_keys or (ties and len(leaving_ties) == len(ties)):
            departure.recipient_ids_to_delete.add(row.pk)
        else:
            departure.ties.update(leaving_ties)
        departure.schedules.add(row.schedule_id)
        departure.recipient_ids_to_lock.add(row.pk)
    return departure


def remove_member_recipients(
    tenant_id: int, membership_id: int, account_id: int, emails: set[str]
) -> None:
    regions = list(
        Region.objects.select_for_update()
        .filter(tenant_id=tenant_id)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    keys = recipient_keys(emails)
    leaving = frozenset({membership_id})
    departure = plan_departure(account_id, leaving, regions, keys)
    departure.apply()
    withdraw_open_candidates(
        _departure_schedule_keys({tenant_id}, keys, departure.tied_keys),
        leaving=leaving,
        mode="revoke",
    )
    now = timezone.now()
    close_departed(tenant_id, membership_id, now)
    close_unlisted(tenant_id, now)


def membership_changed(membership: Membership, now: datetime) -> None:
    """Somebody joined or became the administrator. A typed address of theirs that emails do not
    reach is their person's matter from now on, and an administrator learns of the others."""
    user = membership.user
    verified = EmailAddress.objects.filter(user=user, verified=True).values_list("email", flat=True)
    open_entries(membership.tenant_id).filter(
        membership=None, key__in=recipient_keys([user.email, *verified])
    ).update(membership=membership)
    if membership.role == WorkspaceRole.ADMIN:
        hold_for_administrator(membership.tenant_id)
        tell_administrator(membership.tenant_id, now)


def erase_account_recipients(
    account_id: int,
    memberships: Mapping[int, int],
    region_ids: Collection[int],
    keys: set[str],
    stopped_keys: set[str],
) -> Counter[str]:
    leaving = frozenset(memberships)
    departure = plan_departure(account_id, leaving, region_ids, keys)
    changes = departure.apply()
    changes[ReminderSchedule._meta.label] += _forget_stopped_recipients(
        region_ids, stopped_keys, leaving
    )
    schedule_keys = _departure_schedule_keys(
        set(memberships.values()), keys - departure.exclusive_keys, departure.tied_keys
    )
    exclusive = DeliveryRecipient.objects.filter(
        key__in=departure.exclusive_keys, delivery__schedule__region_id__in=region_ids
    ).values_list("pk", flat=True)
    changes[DeliveryRecipient._meta.label] += _apply_delivery_withdrawal(
        _unauthorized_open_candidates(schedule_keys, leaving=leaving),
        mode=DeleteUnmarked(exclusive=frozenset(exclusive)),
    )
    return +changes


def _forget_stopped_recipients(
    region_ids: Collection[int], keys: set[str], leaving: Collection[int]
) -> int:
    schedules = list(
        ReminderSchedule.objects.filter(
            region_id__in=region_ids, stopped_recipients__overlap=sorted(keys)
        )
        .select_related("region")
        .order_by("pk")
    )
    explicit = explicit_recipients(schedule.pk for schedule in schedules)
    members = workspaces(
        (schedule.region.tenant_id for schedule in schedules if schedule.include_workspace_members),
        leaving=leaving,
    )
    changed = []
    for schedule in schedules:
        listed = recipient_keys(row.address for row in explicit.get(schedule.pk, []))
        if schedule.include_workspace_members:
            listed.update(recipient_keys(members[schedule.region.tenant_id].addresses))
        remove = keys - listed
        remaining = [key for key in schedule.stopped_recipients if key not in remove]
        if remaining != schedule.stopped_recipients:
            schedule.stopped_recipients = remaining
            schedule.revision += 1
            changed.append(schedule)
    return ReminderSchedule.objects.bulk_update(changed, ("stopped_recipients", "revision"))


def _departure_schedule_keys(
    tenant_ids: Collection[int], direct_keys: set[str], tied_keys: Mapping[int, set[str]]
) -> dict[int, set[str]]:
    result = {schedule_id: keys.copy() for schedule_id, keys in tied_keys.items()}
    if direct_keys and tenant_ids:
        schedules = ReminderSchedule.objects.filter(region__tenant_id__in=tenant_ids).values_list(
            "pk", flat=True
        )
        for schedule_id in schedules:
            result.setdefault(schedule_id, set()).update(direct_keys)
    return result


@dataclass(frozen=True)
class DeleteUnmarked:
    exclusive: frozenset[int] = frozenset()


type WithdrawalMode = Literal["revoke"] | DeleteUnmarked


def withdraw_open_candidates(
    schedule_keys: Mapping[int, Collection[str]],
    *,
    mode: WithdrawalMode,
    leaving: Collection[int] = (),
) -> int:
    return _apply_delivery_withdrawal(
        _unauthorized_open_candidates(schedule_keys, leaving=leaving),
        mode=mode,
    )


def _apply_delivery_withdrawal(
    unauthorized_by_delivery: Mapping[int, set[int]],
    *,
    mode: WithdrawalMode,
) -> int:
    exclusive = mode.exclusive if isinstance(mode, DeleteUnmarked) else frozenset()
    if not unauthorized_by_delivery and not exclusive:
        return 0
    # Transport completion locks only the delivery itself and can finish while its region is locked.
    open_deliveries = (
        NotificationDelivery.objects.filter(
            pk__in=unauthorized_by_delivery, status__in=OPEN_DELIVERIES
        )
        .select_for_update(of=("self",))
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    candidate_ids = set(exclusive)
    for delivery_id in open_deliveries:
        candidate_ids.update(unauthorized_by_delivery[delivery_id])
    locked_candidates = (
        DeliveryRecipient.objects.filter(pk__in=candidate_ids)
        .select_for_update(of=("self",))
        .order_by("pk")
    )
    if mode == "revoke":
        unrevoked = locked_candidates.filter(revoked=False).values("pk")
        return DeliveryRecipient.objects.filter(pk__in=unrevoked).update(revoked=True)
    remove: list[int] = []
    revoke: list[int] = []
    for pk, revoked, marker in locked_candidates.values_list(
        "pk", "revoked", "delivery__transmit_started_at"
    ):
        if pk in exclusive or marker is None:
            remove.append(pk)
        elif not revoked:
            revoke.append(pk)
    deleted, _ = DeliveryRecipient.objects.filter(pk__in=remove).delete()
    return deleted + DeliveryRecipient.objects.filter(pk__in=revoke).update(revoked=True)


def _unauthorized_open_candidates(
    schedule_keys: Mapping[int, Collection[str]], *, leaving: Collection[int] = ()
) -> dict[int, set[int]]:
    schedules_by_keys: dict[frozenset[str], set[int]] = defaultdict(set)
    for schedule_id, keys in schedule_keys.items():
        schedules_by_keys[frozenset(keys)].add(schedule_id)
    if not schedules_by_keys:
        return {}
    matches = Q()
    for keys, schedule_ids in schedules_by_keys.items():
        matches |= Q(delivery__schedule_id__in=schedule_ids, key__in=keys)
    open_recipients = list(
        DeliveryRecipient.objects.filter(matches, delivery__status__in=OPEN_DELIVERIES)
        .order_by()
        .values_list(
            "pk",
            "key",
            "delivery_id",
            "delivery__schedule_id",
            "delivery__schedule__region__tenant_id",
            "delivery__schedule__include_workspace_members",
            "delivery__schedule__stopped_recipients",
        )
    )
    if not open_recipients:
        return {}
    schedules = {
        schedule_id: (tenant_id, include, stopped)
        for _, _, _, schedule_id, tenant_id, include, stopped in open_recipients
    }
    explicit = explicit_recipients(schedules)
    members = workspaces({tenant_id for tenant_id, _, _ in schedules.values()}, leaving=leaving)
    authorized = {
        schedule_id: {
            recipient_key(address)
            for address in effective(
                include, explicit.get(schedule_id, []), members[tenant_id], stopped=stopped
            )
        }
        for schedule_id, (tenant_id, include, stopped) in schedules.items()
    }
    result: dict[int, set[int]] = defaultdict(set)
    for candidate_id, key, delivery_id, schedule_id, *_ in open_recipients:
        if key not in authorized[schedule_id]:
            result[delivery_id].add(candidate_id)
    return result
