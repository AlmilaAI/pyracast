import re
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.base import BaseEmailBackend
from django.test import Client

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.outreach import operations
from pyracast.outreach.models import (
    ContactReason,
    OutreachMail,
    RecipientRole,
    SenderDetails,
)
from pyracast.outreach.operations import NewContact, Signature, When
from pyracast.outreach.people import (
    Addressee,
    Firm,
    Person,
    outsiders,
    picked_with_roles,
    team,
)

ZONE = ZoneInfo("Europe/Istanbul")
MAILBOX = "deniz@posta.example"
LOCAL_MAIL = {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}
CONNECTED: dict[str, Any] = {
    "MAILERS": {
        "default": LOCAL_MAIL,
        "outreach": {"BACKEND": "tests.support.outreach.Mailbox"},
    },
    "PYRACAST_OUTREACH_FROM_EMAIL": MAILBOX,
}
MESSAGE = "Merhaba,\n\nGeçen hafta konuştuğumuz deneme için."


def local(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZONE)


NOON = local("2026-12-24 13:52")


class Mailbox(BaseEmailBackend):
    """Stands for the separate mailbox: accepts, or fails and waits where a test says so."""

    sent: ClassVar[list[EmailMessage]] = []
    on_open: ClassVar[Callable[[], None] | None] = None
    on_send: ClassVar[Callable[[], None] | None] = None

    @classmethod
    def reset(cls) -> None:
        cls.sent, cls.on_open, cls.on_send = [], None, None

    def open(self) -> bool:
        if (on_open := Mailbox.on_open) is not None:
            on_open()
        return True

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        assert email_messages is not None
        if (on_send := Mailbox.on_send) is not None:
            on_send()
        self.sent.extend(email_messages)
        return len(email_messages)


def platform_operator() -> User:
    return User.objects.create_user(
        "deniz", "deniz@operator.example", is_staff=True, is_superuser=True
    )


def sender(operator: User) -> SenderDetails:
    operations.save_sender(
        Platform(operator), Signature("Deniz Örnek", "0500 000 00 00", "Örnek Mah. No: 1")
    )
    return SenderDetails.objects.get()


def firm_with_team(name: str = "Örnek Enerji") -> tuple[Firm, User]:
    tenant = Tenant.objects.create(name=name)
    user = User.objects.create_user(
        f"ayse-{tenant.pk}", f"ayse@firma{tenant.pk}.example", first_name="Ayşe", last_name="Gök"
    )
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.ADMIN)
    return Firm(tenant.name, tenant.pk), user


def add_contact(operator: User, firm: Firm, address: str, name: str = "Mehmet Demir") -> None:
    operations.add_contact(
        Platform(operator),
        firm,
        NewContact(
            address=address,
            name=name,
            reason=ContactReason.ASKED,
            request="Telefonda istedi, 21.12",
            domain_confirmed=True,
        ),
    )


def as_to(people: Sequence[Person]) -> list[Addressee]:
    return [Addressee(person, RecipientRole.TO) for person in people]


def draft(operator: User, firm: Firm, keys: Sequence[str] = ()) -> UUID:
    submission = uuid4()
    members = team(firm)
    everyone = [person.key for person in [*members, *outsiders(firm, members)]]
    roles = dict.fromkeys(keys or everyone, RecipientRole.TO)
    addressees = [
        item
        for item in picked_with_roles(firm, roles)
        if not item.person.own and not item.person.refused
    ]
    operations.write_drafts(
        Platform(operator),
        submission,
        addressees,
        "Örnek GES: 30 günlük deneme",
        MESSAGE,
    )
    return submission


def own_text(client: Client, page: str, *, language: str = "en", **typed: object) -> dict[str, Any]:
    """The form of the operator's own text, as the page holds it."""
    people = client.get(page, headers={"accept-language": language}).context["people"]
    return {"submission": str(uuid4()), "people": people} | typed


def join(firm: Firm, name: str) -> User:
    """A new member of the team."""
    user = User.objects.create_user(name, f"{name}@firma.example", first_name=name.title())
    EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
    tenant = Tenant.objects.get(pk=firm.tenant_id or 0)
    Membership.objects.create(tenant=tenant, user=user, role=WorkspaceRole.VIEWER)
    return user


def seen(submission: UUID, now: datetime) -> str:
    return operations.offer(
        list(operations.drafts(submission)), SenderDetails.objects.filter(pk=1).first(), now
    ).seen


def plan(
    operator: User, submission: UUID, now: datetime, when: When = When.SOON
) -> list[OutreachMail]:
    return operations.plan_mails(Platform(operator), submission, seen(submission, now), when)


def token_of(message: EmailMultiAlternatives) -> str:
    found = re.search(r"/app/stop-emails/#token=([\w-]+)", str(message.body))
    assert found is not None
    assert f"#token={found[1]}" in str(message.alternatives[0][0])
    return found[1]
