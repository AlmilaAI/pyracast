from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from email.utils import parseaddr

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils.translation import gettext as _

from pyracast.accounts.authorization import platform_accounts
from pyracast.accounts.event_mail import reachable_members
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.recipients import effective, explicit_recipients, workspaces
from pyracast.outreach import mailbox
from pyracast.outreach.models import Contact, ContactReason, OutreachMail
from pyracast.outreach.refusals import refused_among
from pyracast.regions.models import active_region

SEARCH_LIMIT = 20


@dataclass(frozen=True)
class Firm:
    name: str
    tenant_id: int | None = None

    def contacts(self) -> QuerySet[Contact]:
        rows = Contact.objects.order_by("name", "pk")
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

    @property
    def key(self) -> str:
        return f"member-{self.member_id}" if self.contact is None else f"contact-{self.contact.pk}"

    @property
    def label(self) -> str:
        return self.name or self.address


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


def person_of(mail: OutreachMail) -> Person:
    return Person(
        firm_of(mail),
        mail.recipient_name,
        mail.address,
        refused=False,
        member_id=mail.member_id,
        contact=mail.contact,
    )


def greeting(name: str, contact: Contact | None) -> str:
    general = contact is not None and contact.reason == ContactReason.GENERAL_ADDRESS
    return "Merhaba," if general or not name else f"Sayın {name},"  # noqa: RUF001 -- Turkish copy.


def greeting_of_all(people: Sequence[Person]) -> str:
    """A text that goes to several people names none of them."""
    if len(people) > 1:
        return greeting("", None)
    return greeting(people[0].name, people[0].contact)


def one_mail_each(people: Iterable[Person]) -> list[Person]:
    """Who belongs to two firms is written to for the first of them."""
    first: dict[str, Person] = {}
    for person in people:
        first.setdefault(person.address, person)
    return list(first.values())


def written_already(person: Person, first: Firm) -> NotWritten:
    reason = _("The same person already gets the email of %(company)s.") % {"company": first.name}
    return not_written([person], reason)


def without_a_second_mail(people: Sequence[Person]) -> list[NotWritten]:
    first = {person.address: person for person in one_mail_each(people)}
    return [
        written_already(person, first[person.address].firm)
        for person in people
        if person is not first[person.address]
    ]


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower()


def own_addresses(addresses: Collection[str]) -> set[str]:
    """Ours: the sending domains and every platform account, also in a firm's workspace."""
    domains = {_domain(parseaddr(settings.DEFAULT_FROM_EMAIL)[1]), _domain(mailbox.address())}
    accounts = {email.lower() for email in platform_accounts().values_list("email", flat=True)}
    return {
        address
        for address in addresses
        if _domain(address) in domains or address.lower() in accounts
    }


def own_address(address: str) -> bool:
    return bool(own_addresses([address]))


def regions_mailing_their_firm(region_ids: Collection[int] | None = None) -> set[int]:
    """Those, of these or of all, whose forecast email is on and reaches somebody other than
    ourselves."""
    schedules = ReminderSchedule.objects.filter(
        active_region("region__"), enabled=True
    ).select_related("region")
    if region_ids is not None:
        schedules = schedules.filter(region_id__in=region_ids)
    typed = explicit_recipients(schedule.pk for schedule in schedules)
    members = workspaces(schedule.region.tenant_id for schedule in schedules)
    recipients = {
        schedule.region_id: set(
            effective(
                schedule.include_workspace_members,
                typed.get(schedule.pk, []),
                members[schedule.region.tenant_id],
            )
        )
        for schedule in schedules
    }
    ours = own_addresses(set[str]().union(*recipients.values()))
    return {region_id for region_id, addresses in recipients.items() if addresses - ours}


def team(firm: Firm) -> list[Person]:
    if firm.tenant_id is None:
        return []
    members = [
        member
        for member in reachable_members(firm.tenant_id).order_by(
            "role", "user__first_name", "user_id"
        )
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
    contacts = [contact for contact in firm.contacts() if contact.address not in addresses]
    refusals = refused_among([contact.address for contact in contacts])
    return [
        Person(firm, contact.name, contact.address, contact.address in refusals, contact=contact)
        for contact in contacts
    ]


def picked(firm: Firm, keys: Collection[str]) -> list[Person]:
    """Also who refuses our emails."""
    members = team(firm)
    return [
        person
        for person in [*members, *outsiders(firm, members)]
        if person.key in keys and not own_address(person.address)
    ]


def chosen(firm: Firm, keys: Collection[str]) -> list[Person]:
    return [person for person in picked(firm, keys) if not person.refused]


def unfamiliar_domain(firm: Firm, address: str) -> bool:
    known = {_domain(member.address) for member in team(firm)}
    known |= {_domain(contact) for contact in firm.contacts().values_list("address", flat=True)}
    return bool(known) and _domain(address) not in known


def find_firms(text: str) -> list[Firm]:
    workspaces = (
        Tenant.objects.filter(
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
    return [*(Firm(name, pk) for name, pk in workspaces), *(Firm(name) for name in typed)]


def _people_named(text: str) -> QuerySet[Contact]:
    return Contact.objects.filter(Q(name__icontains=text) | Q(address__icontains=text))
