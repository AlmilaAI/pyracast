from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from django.db.models import Case, Q, QuerySet, When
from django.utils.translation import gettext as _

from pyracast.accounts.addresses import is_plain, plain_address
from pyracast.accounts.authorization import platform_accounts
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole, active_workspace
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.notifications.recipients import Explicit, effective, resolve_schedules, workspace
from pyracast.outreach.mailbox import own_address as own_address
from pyracast.outreach.mailbox import own_addresses as own_addresses
from pyracast.outreach.models import (
    COMMITTED,
    Contact,
    ContactReason,
    OutreachMail,
    OutreachRecipient,
    RecipientRole,
)
from pyracast.outreach.refusals import refused_among
from pyracast.plants.models import Plant
from pyracast.regions.models import active_region

SEARCH_LIMIT = 20
MAX_GREETING_NAMES = 3
MAX_RECIPIENTS = 15
ROLE_ORDER: dict[str, int] = {RecipientRole.TO: 0, RecipientRole.CC: 1, RecipientRole.BCC: 2}


@dataclass(frozen=True)
class Firm:
    name: str
    tenant_id: int | None = None

    def contacts(self) -> QuerySet[Contact]:
        rows = Contact.objects.order_by("name", "address", "pk")
        if self.tenant_id is not None:
            return rows.filter(tenant_id=self.tenant_id)
        return rows.filter(tenant__isnull=True, firm_name=self.name)

    def mails(self) -> QuerySet[OutreachMail]:
        rows = OutreachMail.objects.filter(copy_of__isnull=True)
        if self.tenant_id is not None:
            return rows.filter(tenant_id=self.tenant_id)
        return rows.filter(of_workspace=False, firm_name=self.name)


def firm_of(mail: OutreachMail) -> Firm:
    return Firm(mail.firm_name, mail.tenant_id)


@dataclass(frozen=True)
class Person:
    firm: Firm
    name: str
    address: str
    refused: bool
    member_id: int | None = None
    administrator: bool = False
    contact: Contact | None = None
    forecast_recipient_id: int | None = None
    plant_name: str = ""
    own: bool = False

    @property
    def key(self) -> str:
        if self.contact is not None:
            return f"contact-{self.contact.pk}"
        if self.own and self.member_id is not None:
            return f"own-{self.member_id}"
        if self.member_id is not None:
            return f"member-{self.member_id}"
        return f"forecast-{self.forecast_recipient_id}"

    @property
    def label(self) -> str:
        return self.name or self.address

    @property
    def general(self) -> bool:
        return self.contact is not None and self.contact.reason == ContactReason.GENERAL_ADDRESS

    @property
    def is_team_member(self) -> bool:
        return self.member_id is not None and not self.own


@dataclass(frozen=True)
class Addressee:
    """One chosen recipient on a company's mail, with their header role."""

    person: Person
    role: RecipientRole


@dataclass(frozen=True)
class NotWritten:
    """People who were chosen and get no email."""

    firm: str
    people: str
    reason: str


def not_written(people: Sequence[Person], reason: str) -> NotWritten:
    """`people` are of one firm."""
    return NotWritten(people[0].firm.name, ", ".join(person.label for person in people), reason)


def refusing(people: Iterable[Person]) -> list[NotWritten]:
    reason = _("This person does not want our emails.")
    return [not_written([person], reason) for person in people if person.refused]


def recipients_of(mail: OutreachMail) -> list[OutreachRecipient]:
    """The mail's recipients in To, Cc, Bcc then insertion order."""
    if "recipients" in getattr(mail, "_prefetched_objects_cache", {}):
        rows = list(mail.recipients.all())
    else:
        rows = list(mail.recipients.select_related("contact").all())
    return sorted(rows, key=lambda row: (ROLE_ORDER.get(row.role, 9), row.pk))


def has_company_to(addressees: Sequence[Addressee]) -> bool:
    return any(item.role == RecipientRole.TO and not item.person.own for item in addressees)


def _recipient_fields(
    item: OutreachRecipient | Addressee,
) -> tuple[str, str, str, int | None, int | None]:
    if isinstance(item, OutreachRecipient):
        return (str(item.role), item.address.lower(), item.name, item.member_id, item.contact_id)
    return (
        item.role.value,
        plain_address(item.person.address.strip().lower()),
        item.person.name,
        item.person.member_id,
        item.person.contact.pk if item.person.contact else None,
    )


def recipient_signature(
    items: Sequence[OutreachRecipient | Addressee],
) -> tuple[tuple[str, str, str, int | None, int | None], ...]:
    return tuple(_recipient_fields(item) for item in items)


def save_recipients(mail: OutreachMail, items: Sequence[Addressee | OutreachRecipient]) -> None:
    OutreachRecipient.objects.bulk_create(
        OutreachRecipient(
            mail=mail,
            role=role,
            address=address,
            name=name,
            member_id=member_id,
            contact_id=contact_id,
        )
        for role, address, name, member_id, contact_id in map(_recipient_fields, items)
    )


def addressees_of(mail: OutreachMail) -> list[Addressee]:
    firm = firm_of(mail)
    rows = recipients_of(mail)
    ours = own_addresses([row.address for row in rows])
    return [
        Addressee(
            Person(
                firm,
                row.name,
                row.address,
                refused=False,
                member_id=row.member_id,
                contact=row.contact,
                own=row.address in ours,
            ),
            RecipientRole(row.role),
        )
        for row in rows
    ]


def greeting_for(to_people: Sequence[Person | OutreachRecipient]) -> str:
    """Names of 1-3 named non-general To recipients in natural Turkish, else 'Merhaba,'."""
    if not 1 <= len(to_people) <= MAX_GREETING_NAMES:
        return "Merhaba,"
    names: list[str] = []
    for recipient in to_people:
        general = (
            recipient.general
            if isinstance(recipient, Person)
            else recipient.contact is not None
            and recipient.contact.reason == ContactReason.GENERAL_ADDRESS
        )
        name = recipient.name.strip()
        if general or not name:
            return "Merhaba,"
        names.append(name)
    if len(names) == 1:
        return f"Sayın {names[0]},"  # noqa: RUF001 -- Turkish copy.
    if len(names) == 2:
        return f"Sayın {names[0]} ve {names[1]},"  # noqa: RUF001 -- Turkish copy.
    return f"Sayın {names[0]}, {names[1]} ve {names[2]},"  # noqa: RUF001 -- Turkish copy.


def greeting_of_mail(mail: OutreachMail) -> str:
    return greeting_for([row for row in recipients_of(mail) if row.role == RecipientRole.TO])


def one_mail_each(addressees: Iterable[Addressee]) -> list[Addressee]:
    """Who belongs to two firms is written to for the first of them; our own Cc/Bcc may stand on
    several companies' mails."""
    first: dict[str, Addressee] = {}
    kept: list[Addressee] = []
    for item in addressees:
        if item.person.own:
            kept.append(item)
            continue
        if item.person.address not in first:
            first[item.person.address] = item
            kept.append(item)
    return kept


def written_already(person: Person, first: Firm) -> NotWritten:
    reason = _("The same person already gets the email of %(company)s.") % {"company": first.name}
    return not_written([person], reason)


def without_a_second_mail(addressees: Sequence[Addressee]) -> list[NotWritten]:
    first: dict[str, Addressee] = {}
    dropped: list[NotWritten] = []
    for item in addressees:
        if item.person.own:
            continue
        earlier = first.setdefault(item.person.address, item)
        if item is not earlier:
            dropped.append(written_already(item.person, earlier.person.firm))
    return dropped


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


def regions_mailing_their_firm(region_ids: Collection[int] | None = None) -> set[int]:
    """Those, of these or of all, whose forecast email is on and reaches somebody other than
    ourselves."""
    schedules = ReminderSchedule.objects.filter(
        active_region("region__"), enabled=True
    ).select_related("region")
    if region_ids is not None:
        schedules = schedules.filter(region_id__in=region_ids)
    planned = list(schedules)
    recipients = {
        schedule.region_id: set(resolved.addresses)
        for schedule, resolved in zip(planned, resolve_schedules(planned), strict=True)
    }
    ours = own_addresses(set[str]().union(*recipients.values()))
    return {region_id for region_id, addresses in recipients.items() if addresses - ours}


def _eligible_forecast_rows(tenant_id: int) -> list[tuple[int, str, str]]:
    """Distinct lowercased plain forecast-email addresses typed on active plants of `tenant_id`
    (regardless of `enabled`), with the lowest `ReminderRecipient.pk` and plant name(s)."""
    schedules = list(
        ReminderSchedule.objects.filter(
            active_region("region__"), region__tenant_id=tenant_id
        ).values_list("pk", "region_id", "region__name", "stopped_recipients")
    )
    if not schedules:
        return []
    schedule_ids = [pk for pk, *_ in schedules]
    plant_by_region = dict(
        Plant.objects.filter(region_id__in=[rid for _pk, rid, *_ in schedules])
        .order_by("pk")
        .values_list("region_id", "name")
    )
    plant_by_schedule = {pk: plant_by_region.get(rid, rname) for pk, rid, rname, _ in schedules}
    stopped = {pk: keys for pk, _, _, keys in schedules}
    members = workspace(tenant_id)
    found: dict[str, tuple[int, list[str]]] = {}
    ties_by_row: dict[int, tuple[str, int, set[int]]] = {}
    for pk, address, schedule_id, membership_id in (
        ReminderRecipient.objects.filter(schedule_id__in=schedule_ids)
        .order_by("pk")
        .values_list("pk", "address", "schedule_id", "ties__membership_id")
    ):
        ties = ties_by_row.setdefault(pk, (address, schedule_id, set()))[2]
        if membership_id is not None:
            ties.add(membership_id)
    for pk, (raw_address, schedule_id, ties) in ties_by_row.items():
        if not effective(
            False, [Explicit(raw_address, frozenset(ties))], members, stopped=stopped[schedule_id]
        ):
            continue
        cleaned = raw_address.strip()
        if not cleaned or not is_plain(cleaned):
            continue
        normalized = plain_address(cleaned.lower())
        plant_name = plant_by_schedule.get(schedule_id, "")
        _first_pk, plants = found.setdefault(normalized, (pk, []))
        if plant_name and plant_name not in plants:
            plants.append(plant_name)
    return [(pk, address, ", ".join(plants)) for address, (pk, plants) in found.items()]


def eligible_forecast_addresses(tenant_id: int) -> set[str]:
    return {address for _, address, _ in _eligible_forecast_rows(tenant_id)}


def team(firm: Firm) -> list[Person]:
    if firm.tenant_id is None:
        return []
    members = [
        member
        for member in reachable_members(firm.tenant_id)
        .annotate(admin_rank=Case(When(role=WorkspaceRole.ADMIN, then=0), default=1))
        .order_by("admin_rank", "user__first_name", "user_id")
        if not own_address(member.user.email)
    ]
    refusals = refused_among([member.user.email for member in members])
    return [
        Person(
            firm,
            member.user.get_full_name(),
            member.user.email.lower(),
            member.user.email in refusals,
            member_id=member.user_id,
            administrator=member.role == WorkspaceRole.ADMIN,
        )
        for member in members
    ]


def outsiders(firm: Firm, members: Sequence[Person]) -> list[Person]:
    addresses = {member.address for member in members}
    contacts = [
        contact
        for contact in firm.contacts()
        if contact.address.lower() not in addresses and not own_address(contact.address)
    ]
    refusals = refused_among([contact.address for contact in contacts])
    return [
        Person(
            firm,
            contact.name,
            contact.address.lower(),
            contact.address in refusals,
            contact=contact,
        )
        for contact in contacts
    ]


def forecast_people(firm: Firm, known: Collection[str]) -> list[Person]:
    if firm.tenant_id is None:
        return []
    rows = sorted(
        (
            (pk, address, plant_name)
            for pk, address, plant_name in _eligible_forecast_rows(firm.tenant_id)
            if address not in known and not own_address(address)
        ),
        key=lambda item: (item[2], item[1], item[0]),
    )
    refusals = refused_among([address for _, address, _ in rows])
    return [
        Person(
            firm,
            "",
            address,
            address in refusals,
            forecast_recipient_id=pk,
            plant_name=plant_name,
        )
        for pk, address, plant_name in rows
    ]


def own_people(firm: Firm) -> list[Person]:
    accounts = list(
        platform_accounts()
        .filter(is_active=True, is_staff=True, is_superuser=True)
        .exclude(email="")
        .order_by("first_name", "last_name", "pk")
    )
    seen: set[str] = set()
    result: list[Person] = []
    for account in accounts:
        cleaned = account.email.strip()
        if not is_plain(cleaned) or (address := plain_address(cleaned.lower())) in seen:
            continue
        seen.add(address)
        result.append(
            Person(
                firm,
                account.get_full_name(),
                address,
                refused=False,
                member_id=account.pk,
                own=True,
            )
        )
    return result


@dataclass(frozen=True)
class OfferedPeople:
    team: list[Person]
    forecast: list[Person]
    contacts: list[Person]
    own: list[Person]

    @property
    def everyone(self) -> list[Person]:
        return [*self.team, *self.forecast, *self.contacts, *self.own]


def offered(firm: Firm) -> OfferedPeople:
    """Everyone offered for one company, each address once: members, contacts, typed forecast
    addresses without an account, and our own platform administrators (Cc/Bcc only)."""
    members = team(firm)
    contacts = outsiders(firm, members)
    known = {person.address for person in (*members, *contacts)}
    forecast = forecast_people(firm, known)
    return OfferedPeople(members, forecast, contacts, own_people(firm))


def known_addresses(firm: Firm) -> list[str]:
    """Every address of the firm we could write to or wrote to before."""
    people = offered(firm)
    written = OutreachRecipient.objects.filter(mail__in=firm.mails())
    known = {person.address for person in (*people.team, *people.forecast, *people.contacts)}
    known |= {address.lower() for address in written.values_list("address", flat=True)}
    return sorted(known - own_addresses(known))


def firm_name_of(address: str) -> str:
    """The firm we know the address from, if any."""
    written = OutreachRecipient.objects.filter(address__iexact=address, mail__copy_of=None)
    if name := written.order_by("-pk").values_list("mail__firm_name", flat=True).first():
        return name
    if contact := Contact.objects.select_related("tenant").filter(address__iexact=address).first():
        return contact.tenant.name if contact.tenant else contact.firm_name
    member = Membership.objects.filter(active_workspace("tenant__"), user__email__iexact=address)
    return member.values_list("tenant__name", flat=True).first() or ""


def default_selection(firm: Firm) -> dict[str, RecipientRole]:
    """Start with the still-reachable unrefused people and roles of the last committed mail to
    this company; if none remain in To, fall back to its unrefused workspace administrators."""
    people = offered(firm)
    by_address = {person.address: person for person in people.everyone if not person.refused}
    last = firm.mails().filter(status__in=COMMITTED).order_by("-planned_at", "-pk").first()
    if last is not None:
        selection: dict[str, RecipientRole] = {}
        for row in recipients_of(last):
            person = by_address.get(row.address.lower())
            role = RecipientRole(row.role)
            if person is None or (person.own and role == RecipientRole.TO):
                continue
            selection[person.key] = role
        if any(role == RecipientRole.TO for role in selection.values()):
            return selection
    return {
        member.key: RecipientRole.TO
        for member in people.team
        if member.administrator and not member.refused
    }


def picked_with_roles(firm: Firm, roles_by_key: Mapping[str, RecipientRole]) -> list[Addressee]:
    """Also who refuses our emails, ordered To, Cc, Bcc."""
    people = offered(firm).everyone
    found = [
        Addressee(person, roles_by_key[person.key])
        for person in people
        if person.key in roles_by_key
    ]
    return sorted(found, key=lambda item: ROLE_ORDER[item.role])


def unfamiliar_domain(firm: Firm, address: str) -> bool:
    known = {_domain(member.address) for member in team(firm)}
    known |= {_domain(contact) for contact in firm.contacts().values_list("address", flat=True)}
    if firm.tenant_id is not None:
        known |= {_domain(addr) for addr in eligible_forecast_addresses(firm.tenant_id)}
    return bool(known) and _domain(address) not in known


def find_firms(text: str) -> list[Firm]:
    workspaces_qs = (
        Tenant.objects.filter(active_workspace())
        .filter(
            Q(name__icontains=text)
            | Q(
                pk__in=Membership.objects.filter(
                    Q(user__email__icontains=text)
                    | Q(user__first_name__icontains=text)
                    | Q(user__last_name__icontains=text)
                ).values("tenant_id")
            )
            | Q(pk__in=_people_named(text).exclude(tenant=None).values("tenant_id"))
        )
        .order_by("name", "pk")
        .values_list("name", "pk")[:SEARCH_LIMIT]
    )
    typed = (
        Contact.objects.filter(tenant=None)
        .filter(Q(firm_name__icontains=text) | Q(pk__in=_people_named(text).values("pk")))
        .order_by("firm_name")
        .values_list("firm_name", flat=True)
        .distinct()[:SEARCH_LIMIT]
    )
    return [*(Firm(name, pk) for name, pk in workspaces_qs), *(Firm(name) for name in typed)]


def _people_named(text: str) -> QuerySet[Contact]:
    return Contact.objects.filter(Q(name__icontains=text) | Q(address__icontains=text))
