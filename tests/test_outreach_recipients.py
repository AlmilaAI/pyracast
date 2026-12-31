import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from pyracast import erasure
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.errors import ConflictError, DomainError
from pyracast.mail.errors import NotSentError
from pyracast.notifications.models import ReminderRecipient, ReminderRecipientTie, ReminderSchedule
from pyracast.notifications.recipients import recipient_key
from pyracast.outreach import offer_operations, operations, queue, refusals
from pyracast.outreach.composition import address_source
from pyracast.outreach.models import (
    Comparison,
    Contact,
    ContactReason,
    HeldBack,
    MailRefusal,
    Offer,
    OutreachKind,
    OutreachMail,
    OutreachOutcome,
    OutreachRecipient,
    OutreachStatus,
    RecipientRole,
    RefusalSource,
    SenderDetails,
)
from pyracast.outreach.offer_operations import OfferTerms
from pyracast.outreach.offers import offer_to_replace
from pyracast.outreach.people import (
    Addressee,
    Firm,
    Person,
    default_selection,
    greeting_for,
    offered,
)
from pyracast.outreach.queue import settle_after_restore
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from tests.support.outreach import (
    CONNECTED,
    NOON,
    Mailbox,
    add_contact,
    draft,
    firm_with_team,
    plan,
    platform_operator,
    seen,
    sender,
    token_of,
)
from tests.support.passkeys import PasskeyDevice
from tests.support.step_up import with_proof

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])

TURKISH = {"Accept-Language": "tr"}
LEAVES = NOON + timedelta(minutes=6)


def _at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def _url(name: str, *args: object) -> str:
    return reverse(f"admin:workspace_{name}", args=args)


def _console(operator: User) -> Client:
    EmailAddress.objects.get_or_create(
        user=operator, email=operator.email, defaults={"primary": True, "verified": True}
    )
    client = Client()
    client.force_login(operator)
    factor = PasskeyDevice().seed(operator, "Phone")
    with_proof(client, operator, "mfa", age=0, reauthenticated=True, type=factor.type, id=factor.pk)
    return client


def _tenant_of(firm: Firm) -> Tenant:
    assert firm.tenant_id is not None
    return Tenant.objects.get(pk=firm.tenant_id)


def _add_member(
    tenant: Tenant,
    username: str,
    email: str,
    *,
    first_name: str = "",
    last_name: str = "",
    role: WorkspaceRole = WorkspaceRole.VIEWER,
    verified: bool = True,
) -> tuple[User, Membership]:
    user = User.objects.create_user(username, email, first_name=first_name, last_name=last_name)
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=verified)
    membership = Membership.objects.create(tenant=tenant, user=user, role=role)
    return user, membership


def _terms(
    firm: Firm,
    *,
    plant: Plant | None = None,
    legal_name: str | None = None,
    opening: str = "Merhaba,\n\nTeklifimiz ektedir.",
) -> OfferTerms:
    return OfferTerms(
        plant=plant,
        plant_name=plant.name if plant else "Örnek GES",
        legal_name=legal_name or f"{firm.name} A.Ş.",
        net_price=Decimal("10000"),
        starts_on=date(2027, 1, 1),
        ends_on=date(2027, 12, 31),
        valid_until=date(2027, 1, 15),
        opening=opening,
    )


def _plant_for(tenant: Tenant, name: str = "Örnek GES", *, latitude: float = 38.0) -> Plant:
    region = Region.objects.create(
        tenant=tenant,
        name=name,
        timezone="Europe/Istanbul",
        latitude=latitude,
        longitude=32.0,
    )
    return Plant.objects.create(region=region, name=name)


def _by_address(firm: Firm) -> dict[str, Person]:
    return {person.address: person for person in offered(firm).everyone}


@pytest.fixture(autouse=True)
def reset_mailbox() -> None:
    Mailbox.reset()


@pytest.fixture
def operator(monkeypatch: pytest.MonkeyPatch) -> User:
    _at(monkeypatch, NOON)
    user = platform_operator()
    sender(user)
    return user


def test_offered_people_group_admins_first_forecast_addresses_contacts_and_own_accounts(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    tenant = _tenant_of(firm)
    viewer, _vm = _add_member(
        tenant, "veli", "veli@firma.example", first_name="Veli", last_name="Can"
    )
    departed, departed_membership = _add_member(
        tenant, "eski", "eski@firma.example", first_name="Eski", last_name="Kişi"
    )
    departed_membership_id = departed_membership.pk
    departed_membership.delete()

    plant_on = _plant_for(tenant, "Acik GES", latitude=38.0)
    plant_off = _plant_for(tenant, "Kapali GES", latitude=39.0)
    sched_on = ReminderSchedule.objects.create(
        region=plant_on.region, enabled=True, effective_from=NOON
    )
    sched_off = ReminderSchedule.objects.create(
        region=plant_off.region, enabled=False, effective_from=NOON
    )
    ReminderRecipient.objects.create(
        schedule=sched_on,
        address="scada@firma.example",
        key=recipient_key("scada@firma.example"),
    )
    same_name = _plant_for(tenant, plant_on.name, latitude=40.0)
    same_name_schedule = ReminderSchedule.objects.create(
        region=same_name.region, enabled=True, effective_from=NOON
    )
    ReminderRecipient.objects.create(
        schedule=same_name_schedule,
        address="scada@firma.example",
        key=recipient_key("scada@firma.example"),
    )
    # Older schedules could carry an address outside the current plain-address syntax.
    legacy = "legacy!desk@firma.example"
    ReminderRecipient.objects.create(schedule=sched_on, address=legacy, key=recipient_key(legacy))
    # Duplicate of member email and departed tied membership must both be excluded.
    ReminderRecipient.objects.create(
        schedule=sched_on, address=viewer.email, key=recipient_key(viewer.email)
    )
    tied = ReminderRecipient.objects.create(
        schedule=sched_on, address=departed.email, key=recipient_key(departed.email)
    )
    ReminderRecipientTie.objects.create(recipient=tied, membership_id=departed_membership_id)
    # Disabled schedule still offers its active typed forecast recipient.
    ReminderRecipient.objects.create(
        schedule=sched_off,
        address="bakim@firma.example",
        key=recipient_key("bakim@firma.example"),
    )
    add_contact(operator, firm, "satis@firma.example", name="Selin Ak")

    colleague = User.objects.create_user(
        "colleague",
        "ali@pyracast.example",
        first_name="Ali",
        last_name="Ekip",
        is_staff=True,
        is_superuser=True,
    )
    EmailAddress.objects.create(user=colleague, email=colleague.email, primary=True, verified=True)

    duplicate = User.objects.create_superuser(
        "duplicate-colleague", colleague.email, first_name="Zeynep"
    )

    group = offered(firm)

    # Admins first, marked administrator=True, then viewer, then forecast (by plant), then contacts.
    assert [p.member_id for p in group.team] == [admin.pk, viewer.pk]
    assert [p.administrator for p in group.team] == [True, False]
    assert [(p.plant_name, p.address) for p in group.forecast] == [
        ("Acik GES", "scada@firma.example"),
        ("Kapali GES", "bakim@firma.example"),
    ]
    # Choosing page shows each plant's name in its forecast group legend.
    choosing_html = (
        _console(operator)
        .get(f"{_url('email_people')}?firm={firm.tenant_id}", headers=TURKISH)
        .content.decode()
    )
    assert "Acik GES" in choosing_html
    assert "Kapali GES" in choosing_html
    assert departed.email not in [p.address for p in group.everyone]
    assert [p.address for p in group.contacts] == ["satis@firma.example"]
    assert legacy not in choosing_html
    assert f'value="own-{colleague.pk}"' in choosing_html
    assert f'value="own-{duplicate.pk}"' not in choosing_html
    assert {p.address for p in group.own} == {operator.email, colleague.email}


@override_settings(**CONNECTED)
def test_default_selection_restores_last_mail_roles_and_falls_back_to_admins(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    tenant = _tenant_of(firm)
    viewer, _vm = _add_member(
        tenant, "veli", "veli@firma.example", first_name="Veli", last_name="Can"
    )
    add_contact(operator, firm, "finans@firma.example", name="Finans")

    # Initially defaults to workspace admins in To.
    assert default_selection(firm) == {f"member-{admin.pk}": RecipientRole.TO}

    # Send a multi-recipient mail with To, Cc, and own Bcc.
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[viewer.email], RecipientRole.TO),
            Addressee(by_addr["finans@firma.example"], RecipientRole.CC),
            Addressee(by_addr[operator.email], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)

    # Next time restores exact roles from last committed mail.
    assert default_selection(firm) == {
        f"member-{viewer.pk}": RecipientRole.TO,
        by_addr["finans@firma.example"].key: RecipientRole.CC,
        by_addr[operator.email].key: RecipientRole.BCC,
    }

    # If Cc refuses, Cc is omitted while surviving To and Bcc remain.
    cc_row = planned.recipients.get(role=RecipientRole.CC)
    refusals.record_recipient_refusals([cc_row], RefusalSource.LINK, NOON)
    assert default_selection(firm) == {
        f"member-{viewer.pk}": RecipientRole.TO,
        by_addr[operator.email].key: RecipientRole.BCC,
    }

    # If sole To also refuses, fall back to workspace admins.
    to_row = planned.recipients.get(role=RecipientRole.TO)
    refusals.record_recipient_refusals([to_row], RefusalSource.LINK, NOON)
    assert default_selection(firm) == {f"member-{admin.pk}": RecipientRole.TO}


def test_inline_add_preserves_unsaved_ticks_and_roles_and_saves_optional_name_contact(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    client = _console(operator)
    by_addr = _by_address(firm)
    admin_key = by_addr[admin.email].key
    own_key = by_addr[operator.email].key

    # Submit inline add with blank name and reason on unfamiliar domain while holding unsaved ticks.
    payload: dict[str, Any] = {
        "action": "add:0",
        "company": f"0:firm:{firm.tenant_id}",
        "pick-0": [admin_key, own_key],
        f"role-0-{admin_key}": "cc",
        f"role-0-{own_key}": "bcc",
        "add_address-0": "yeni@dis-domain.example",
        "add_name-0": "",
    }
    asked = client.post(f"{_url('email_people')}?firm={firm.tenant_id}", payload, headers=TURKISH)
    assert asked.status_code == 400
    assert "add_domain-0" in asked.content.decode()
    assert not Contact.objects.exists()

    # Confirm domain with single tick; prior unsaved Cc and Bcc ticks must survive.
    confirmed = client.post(
        f"{_url('email_people')}?firm={firm.tenant_id}",
        payload | {"add_domain-0": "on"},
        headers=TURKISH,
    )
    assert confirmed.status_code == 302
    contact = Contact.objects.get(address="yeni@dis-domain.example")
    assert (contact.name, contact.reason) == ("", "")
    location = confirmed["Location"]
    assert f"to=contact-{contact.pk}" in location
    assert f"cc={admin_key}" in location
    assert f"bcc={own_key}" in location


def test_roles_validation_rejects_missing_to_duplicate_address_own_to_and_cap(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    by_addr = _by_address(firm)
    admin_person = by_addr[admin.email]
    own_person = by_addr[operator.email]

    # Missing To (only Cc) is rejected.
    with pytest.raises(DomainError, match="at least one recipient in To"):
        operations.write_drafts(
            Platform(operator),
            uuid4(),
            [Addressee(admin_person, RecipientRole.CC)],
            "Konu",
            "Merhaba,\n\nMetin.",
        )

    # Own account in To is rejected.
    with pytest.raises(DomainError, match="Cc or Bcc"):
        operations.write_drafts(
            Platform(operator),
            uuid4(),
            [Addressee(own_person, RecipientRole.TO)],
            "Konu",
            "Merhaba,\n\nMetin.",
        )

    # Duplicate address across To and Cc (case-insensitive) is rejected.
    upper_dup = Person(
        firm=firm,
        name="Ayşe",
        address=admin.email.upper(),
        refused=False,
        member_id=admin.pk,
    )
    with pytest.raises(DomainError, match="once"):
        operations.write_drafts(
            Platform(operator),
            uuid4(),
            [
                Addressee(admin_person, RecipientRole.TO),
                Addressee(upper_dup, RecipientRole.CC),
            ],
            "Konu",
            "Merhaba,\n\nMetin.",
        )

    # 16th recipient exceeds MAX_RECIPIENTS=15.
    contacts: list[Addressee] = [Addressee(admin_person, RecipientRole.TO)]
    for idx in range(15):
        add_contact(operator, firm, f"kisi{idx}@firma{firm.tenant_id}.example", name=f"Kişi {idx}")
    for person in offered(firm).contacts:
        contacts.append(Addressee(person, RecipientRole.CC))
    assert len(contacts) == 16
    with pytest.raises(DomainError, match="15"):
        operations.write_drafts(Platform(operator), uuid4(), contacts, "Konu", "Merhaba,\n\nMetin.")

    # Valid draft succeeds, and DB unique constraint refuses case-insensitive duplicate.
    sub = uuid4()
    operations.write_drafts(Platform(operator), sub, contacts[:15], "Konu", "Merhaba,\n\nMetin.")
    mail = OutreachMail.objects.get(submission=sub)
    assert mail.recipients.count() == 15
    with pytest.raises(IntegrityError):
        OutreachRecipient.objects.create(
            mail=mail, role=RecipientRole.BCC, address=admin.email.upper(), name="Dup"
        )


def test_greeting_follows_named_non_general_to_recipients_and_ignores_cc_bcc() -> None:
    firm = Firm("Örnek Enerji")
    general_contact = Contact(
        firm_name=firm.name,
        name="Genel",
        address="info@firma.example",
        reason=ContactReason.GENERAL_ADDRESS,
    )

    def person(name: str, addr: str, *, general: bool = False) -> Person:
        return Person(
            firm=firm,
            name=name,
            address=addr,
            refused=False,
            contact=general_contact if general else None,
        )

    a = Addressee(person("Ayşe Gök", "ayse@firma.example"), RecipientRole.TO)
    b = Addressee(person("Mehmet Demir", "mehmet@firma.example"), RecipientRole.TO)
    c = Addressee(person("Can Yilmaz", "can@firma.example"), RecipientRole.TO)
    d = Addressee(person("Ece Kaya", "ece@firma.example"), RecipientRole.TO)

    assert greeting_for([a.person]) == "Sayın Ayşe Gök,"  # noqa: RUF001
    assert greeting_for([a.person, b.person]) == "Sayın Ayşe Gök ve Mehmet Demir,"  # noqa: RUF001
    assert (
        greeting_for([a.person, b.person, c.person])
        == "Sayın Ayşe Gök, Mehmet Demir ve Can Yilmaz,"  # noqa: RUF001
    )
    assert greeting_for([a.person, b.person, c.person, d.person]) == "Merhaba,"
    assert greeting_for([a.person, person("", "isimsiz@firma.example")]) == "Merhaba,"
    assert (
        greeting_for([a.person, person("Genel", "info@firma.example", general=True)]) == "Merhaba,"
    )


@override_settings(**CONNECTED)
def test_preview_digest_invalidates_on_role_change_and_draft_people_editor_updates_roles(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "mehmet@firma.example", name="Mehmet Demir")
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["mehmet@firma.example"], RecipientRole.CC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    mail = OutreachMail.objects.get(submission=sub)
    old_seen = seen(sub, NOON)

    client = _console(operator)
    # Move mehmet from Cc to Bcc via draft recipient editor.
    admin_key = by_addr[admin.email].key
    mehmet_key = by_addr["mehmet@firma.example"].key
    resp = client.post(
        _url("email_draft_people", sub, mail.pk),
        {
            "action": "save",
            "company": f"0:firm:{firm.tenant_id}",
            "pick-0": [admin_key, mehmet_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{mehmet_key}": "bcc",
        },
    )
    assert resp.status_code == 302
    assert list(mail.recipients.order_by("pk").values_list("address", "role")) == [
        (admin.email, "to"),
        ("mehmet@firma.example", "bcc"),
    ]
    # Old seen digest is now stale.
    with pytest.raises(ConflictError):
        operations.plan_mails(Platform(operator), sub, old_seen, operations.When.SOON)

    look_html = client.get(_url("email_look", sub), headers=TURKISH).content.decode()
    assert "Kime" in look_html
    assert "Gizli" in look_html
    assert "mehmet@firma.example" in look_html


@override_settings(**CONNECTED)
def test_worker_holds_back_naming_refused_departed_or_unverified_recipient(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    tenant = _tenant_of(firm)
    viewer, _vm = _add_member(
        tenant, "veli", "veli@firma.example", first_name="Veli", last_name="Can"
    )
    add_contact(operator, firm, "ali@firma.example", name="Ali Tan")
    by_addr = _by_address(firm)

    # 1) Earlier sent mail gives ali a refusal link; Cc refuses after planning -> held back.
    prior_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        prior_sub,
        [Addressee(by_addr["ali@firma.example"], RecipientRole.TO)],
        "Önceki",
        "Merhaba,\n\nÖnceki metin.",
    )
    (prior_mail,) = plan(operator, prior_sub, NOON)
    queue.send_outreach_mail(prior_mail.pk, LEAVES)
    Mailbox.reset()

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["ali@firma.example"], RecipientRole.CC),
            Addressee(by_addr[viewer.email], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)
    refusals.record_recipient_refusals(
        [prior_mail.recipients.get(address="ali@firma.example")], RefusalSource.LINK, NOON
    )
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    assert Mailbox.sent == []
    assert (planned.status, planned.held_back, planned.held_back_detail) == (
        OutreachStatus.DRAFT,
        HeldBack.REFUSED,
        "ali@firma.example",
    )

    # 2) Remove refused Cc, re-plan, unverify Bcc member -> NOT_OF_THE_FIRM naming Bcc.
    operations.update_recipients(
        Platform(operator),
        sub,
        planned.pk,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr[viewer.email], RecipientRole.BCC),
        ],
    )
    (planned2,) = plan(operator, sub, NOON)
    EmailAddress.objects.filter(user=viewer).update(verified=False)
    queue.send_outreach_mail(planned2.pk, LEAVES)
    planned2.refresh_from_db()
    assert Mailbox.sent == []
    assert (planned2.status, planned2.held_back, planned2.held_back_detail) == (
        OutreachStatus.DRAFT,
        HeldBack.NOT_OF_THE_FIRM,
        viewer.email,
    )


@pytest.mark.parametrize(
    ("addresses", "masks"),
    [
        (["info@firma.example"], ["in…@firma.example"]),
        (["ay@firma.example"], ["a…@firma.example"]),
        (["a@firma.example"], ["a…@firma.example"]),
        (["ali@firma.example", "alim@firma.example"], ["al…@firma.example", "al…m@firma.example"]),
        (["alp@firma.example", "alp@bir.example"], ["al…@firma.example", "al…@bir.example"]),
        (
            ["alpha1@firma.example", "alpha2@firma.example", "info@bir.example"],
            ["al…1@firma.example", "al…2@firma.example", "in…@bir.example"],
        ),
        (
            ["alpha1@firma.example", "alpha21@firma.example", "alpha3@firma.example"],
            ["al…1@firma.example (1)", "al…1@firma.example (2)", "al…3@firma.example"],
        ),
        # The last letter would show the whole name.
        (
            ["ay@firma.example", "az@firma.example", "ali@firma.example", "alp@firma.example"],
            [
                "a…@firma.example (1)",
                "a…@firma.example (2)",
                "al…@firma.example (1)",
                "al…@firma.example (2)",
            ],
        ),
    ],
)
def test_masks_tell_the_visible_recipients_apart(
    operator: User, addresses: list[str], masks: list[str]
) -> None:
    firm = Firm("Göl Enerji")
    for address in addresses:
        add_contact(operator, firm, address)
    with override_settings(**CONNECTED):
        planned = plan(operator, draft(operator, firm), NOON)[0]
        queue.send_outreach_mail(planned.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))
    shown = [offered.address for offered in refusals.refusal_page(token).addresses]
    assert sorted(shown) == sorted(masks)


@override_settings(**CONNECTED)
def test_refusal_link_hides_addresses_and_records_only_non_own_recipients_silently(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "mehmet@firma.example", name="Mehmet Demir")
    add_contact(operator, firm, "gizli@firma.example", name="Gizli Kişi")
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["mehmet@firma.example"], RecipientRole.CC),
            Addressee(by_addr["gizli@firma.example"], RecipientRole.BCC),
            Addressee(by_addr[operator.email], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))
    anon = Client()

    def ask(path: str = "", **body: object) -> Any:
        return anon.post(
            f"/api/email-refusals/{path}", {"token": token} | body, content_type="application/json"
        )

    # Only the masked To and Cc addresses of the company, never ours and never a hidden one.
    masks = [
        {"choice": 0, "address": refusals.masked(admin.email)},
        {"choice": 1, "address": refusals.masked("mehmet@firma.example")},
    ]
    preview = ask("preview/")
    assert (preview.status_code, preview.json()) == (200, {"addresses": masks, "refused_on": None})

    # Nobody is chosen for the reader.
    for wrong in (None, 2, -1):
        assert ask(choice=wrong).status_code == 400
    assert not MailRefusal.objects.exists()

    # A hidden recipient, one of ours, a stranger and a repeat get one and the same answer.
    hidden, stranger = "gizli@firma.example", "stranger@other.example"
    for address in (hidden.upper(), operator.email, stranger, hidden):
        answer = ask(address=address)
        assert (answer.status_code, answer.json()) == (200, {"addresses": [], "refused_on": None})
    # What was typed is refused as typed, and says so; our own address is left alone.
    recorded = MailRefusal.objects.order_by("pk").values_list("address", "source", "firm_name")
    assert list(recorded) == [
        (address, RefusalSource.TYPED, planned.firm_name) for address in (hidden, stranger)
    ]
    planned.refresh_from_db()
    assert planned.outcome == ""

    # The two visible recipients choose themselves: no more mail to this company. An older no by
    # phone does not show to whoever holds the link.
    today = timezone.localdate(NOON).isoformat()
    operations.add_refusals(
        Platform(operator),
        [admin.email],
        RefusalSource.PHONE,
        NOON - timedelta(days=3),
        "",
    )
    for choice, mask in enumerate(masks):
        answer = ask(choice=choice)
        assert answer.status_code == 200
        assert answer.json() == {"addresses": [mask], "refused_on": today}
    # A forwarded link does not tell who of several refused.
    assert ask("preview/").json() == {"addresses": masks, "refused_on": None}
    planned.refresh_from_db()
    assert refusals.mail_outcome(planned) == OutreachOutcome.NO_MORE_MAIL

    # Single company recipient + own Bcc: preview shows only the company address (never own Bcc),
    # and one press without typing an address stops it.
    solo_firm, solo_admin = firm_with_team("Tek Kişi Enerji")
    solo_by = _by_address(solo_firm)
    solo_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        solo_sub,
        [
            Addressee(solo_by[solo_admin.email], RecipientRole.TO),
            Addressee(solo_by[operator.email], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    Mailbox.reset()
    (solo_planned,) = plan(operator, solo_sub, NOON)
    queue.send_outreach_mail(solo_planned.pk, LEAVES)
    solo_token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))
    solo_preview = anon.post(
        "/api/email-refusals/preview/", {"token": solo_token}, content_type="application/json"
    )
    solo_mask = {"choice": 0, "address": refusals.masked(solo_admin.email)}
    assert solo_preview.json() == {"addresses": [solo_mask], "refused_on": None}
    assert operator.email not in solo_preview.content.decode()
    solo_done = anon.post(
        "/api/email-refusals/", {"token": solo_token}, content_type="application/json"
    )
    assert solo_done.json() == {"addresses": [solo_mask], "refused_on": today}
    solo_planned.refresh_from_db()
    assert refusals.mail_outcome(solo_planned) == OutreachOutcome.NO_MORE_MAIL


@override_settings(**CONNECTED)
def test_a_choice_means_the_address_that_the_page_showed(operator: User) -> None:
    firm = Firm("Göl Enerji")
    for address in ("bir@firma.example", "iki@firma.example"):
        add_contact(operator, firm, address)
    planned = plan(operator, draft(operator, firm), NOON)[0]
    queue.send_outreach_mail(planned.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))
    first, second = refusals.refusal_page(token).addresses
    assert (first.address, second.address) == ("bi…@firma.example", "ik…@firma.example")

    # The first one is ours now.
    User.objects.create_user("bir", "bir@firma.example", is_staff=True, is_superuser=True)
    assert refusals.refusal_page(token).addresses == [second]
    client = Client()

    def press(choice: int) -> Any:
        return client.post(
            "/api/email-refusals/",
            {"token": token, "choice": choice},
            content_type="application/json",
        )

    gone = press(first.choice)
    assert gone.status_code == 400
    assert "This address can no longer be chosen." in gone.content.decode()
    assert not MailRefusal.objects.exists()
    assert press(second.choice).status_code == 200
    assert MailRefusal.objects.get().address == "iki@firma.example"


@override_settings(**CONNECTED)
def test_partial_refusal_blocks_late_not_sent_revert_on_uncertain_mail(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "cc@firma.example", name="CC Kişi")
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)

    def refuse_during_send() -> None:
        # Mail reached SENDING; simulate partial refusal recorded before a late NotSentError.
        cc_row = planned.recipients.get(address="cc@firma.example")
        refusals.record_recipient_refusals([cc_row], RefusalSource.LINK, LEAVES)
        raise NotSentError("transient after partial refusal")

    Mailbox.on_send = refuse_during_send
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    # Because a MailRefusal exists for this mail, it must NOT revert to DRAFT or retry.
    assert planned.status == OutreachStatus.UNCERTAIN
    assert MailRefusal.objects.filter(
        recipient__mail=planned, address_digest=refusals.address_digest("cc@firma.example")
    ).exists()


@override_settings(**CONNECTED)
def test_console_no_more_mail_records_chosen_non_own_recipients(operator: User) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "cc@firma.example", name="CC Kişi")
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
            Addressee(by_addr[operator.email], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    cc_row = planned.recipients.get(address="cc@firma.example")
    to_row = planned.recipients.get(address=admin.email)
    own_row = planned.recipients.get(address=operator.email)

    client = _console(operator)
    # Only company recipients are offered in checkboxes, never own account.
    page = client.get(_url("email", planned.pk)).content.decode()
    assert f'value="{cc_row.pk}"' in page
    assert f'value="{to_row.pk}"' in page
    assert f'value="{own_row.pk}"' not in page

    # Mark only CC as refusing -> only CC recorded, mail.outcome remains "".
    client.post(
        _url("email", planned.pk),
        {
            "outcome": "no_more_mail",
            "refused_recipients": [str(cc_row.pk)],
            "refused_by": "reply",
            "note": "",
        },
    )
    planned.refresh_from_db()
    assert list(MailRefusal.objects.values_list("address_digest", flat=True)) == [
        refusals.address_digest("cc@firma.example")
    ]
    assert planned.outcome == ""

    # Mark remaining To as refusing -> mail.outcome becomes NO_MORE_MAIL.
    client.post(
        _url("email", planned.pk),
        {
            "outcome": "no_more_mail",
            "refused_recipients": [str(to_row.pk)],
            "refused_by": "reply",
            "note": "",
        },
    )
    planned.refresh_from_db()
    assert planned.outcome == OutreachOutcome.NO_MORE_MAIL


@override_settings(**CONNECTED)
@pytest.mark.parametrize("role", [RecipientRole.CC, RecipientRole.BCC])
def test_unpublished_comparison_blocks_non_member_and_own_in_to_cc_and_bcc(
    operator: User, role: RecipientRole
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    tenant = _tenant_of(firm)
    plant = _plant_for(tenant)
    add_contact(operator, firm, "dis@firma.example", name="Dis Kisi")
    by_addr = _by_address(firm)

    private_cmp = Comparison.objects.create(
        plant=plant,
        plant_name=plant.name,
        first_month=date(2026, 11, 1),
        last_month=date(2026, 11, 1),
        public=False,
        statement={"blocks": [{"title": "Kasim 2026"}]},
        table=b"t",
        table_name="ornek.xlsx",
        created_at=NOON,
    )

    # 1) External contact in Cc or Bcc is refused at write time.
    with pytest.raises(DomainError, match="not public"):
        operations.write_drafts(
            Platform(operator),
            uuid4(),
            [
                Addressee(by_addr[admin.email], RecipientRole.TO),
                Addressee(by_addr["dis@firma.example"], role),
            ],
            "Konu",
            "Merhaba,\n\nMetin.",
            kind=OutreachKind.COMPARISON,
            comparison=private_cmp,
        )

    # 2) Own platform account in Cc or Bcc is ALSO refused for unpublished production.
    with pytest.raises(DomainError, match="not public"):
        operations.write_drafts(
            Platform(operator),
            uuid4(),
            [
                Addressee(by_addr[admin.email], RecipientRole.TO),
                Addressee(by_addr[operator.email], role),
            ],
            "Konu",
            "Merhaba,\n\nMetin.",
            kind=OutreachKind.COMPARISON,
            comparison=private_cmp,
        )

    # 3) Verified workspace member in Cc/Bcc IS allowed.
    viewer, _vm = _add_member(
        tenant, "veli", "veli@firma.example", first_name="Veli", last_name="Can"
    )
    by_addr2 = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr2[admin.email], RecipientRole.TO),
            Addressee(by_addr2[viewer.email], role),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
        kind=OutreachKind.COMPARISON,
        comparison=private_cmp,
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    assert len(Mailbox.sent) == 1


@override_settings(**CONNECTED)
def test_offer_replaces_matches_company_to_and_cc_but_never_bcc_or_own(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    plant = _plant_for(_tenant_of(firm))
    add_contact(operator, firm, "cc@firma.example", name="CC")
    add_contact(operator, firm, "bcc@firma.example", name="BCC")
    add_contact(operator, firm, "other@firma.example", name="Other")
    by_addr = _by_address(firm)

    sub1 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub1,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.BCC),
            Addressee(by_addr[operator.email], RecipientRole.BCC),
        ],
        _terms(firm, plant=plant),
    )
    (planned1,) = plan(operator, sub1, NOON)
    queue.send_outreach_mail(planned1.pk, LEAVES)
    offer1 = Offer.objects.get(mail=planned1)

    # Draft 2 to CC address (even under a different legal name) matches offer1.
    sub2 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub2,
        [Addressee(by_addr["cc@firma.example"], RecipientRole.TO)],
        _terms(firm, plant=plant, legal_name="Farkli Unvan A.S."),
    )
    assert offer_to_replace(Offer.objects.get(mail__submission=sub2)) == offer1

    # Draft 3 to BCC address under another legal name does NOT match offer1 (Bcc is invisible).
    sub3 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub3,
        [Addressee(by_addr["bcc@firma.example"], RecipientRole.TO)],
        _terms(firm, plant=plant, legal_name="Farkli Unvan A.S."),
    )
    assert offer_to_replace(Offer.objects.get(mail__submission=sub3)) is None

    # Draft 4 to unrelated company person + same own BCC does NOT match offer1.
    sub4 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub4,
        [
            Addressee(by_addr["other@firma.example"], RecipientRole.TO),
            Addressee(by_addr[operator.email], RecipientRole.BCC),
        ],
        _terms(firm, plant=plant, legal_name="Farkli Unvan A.S."),
    )
    assert offer_to_replace(Offer.objects.get(mail__submission=sub4)) is None


@override_settings(**CONNECTED)
def test_reminder_reuses_thread_and_roles_minus_refused_and_stops_when_no_to_left(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    plant = _plant_for(_tenant_of(firm))
    add_contact(operator, firm, "to2@firma.example", name="İkinci")
    add_contact(operator, firm, "cc@firma.example", name="CC")
    add_contact(operator, firm, "bcc@firma.example", name="BCC")
    by_addr = _by_address(firm)

    sub = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["to2@firma.example"], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.BCC),
        ],
        _terms(firm, plant=plant),
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    offer = Offer.objects.get(mail=planned)

    # Second To refuses before reminder.
    refusals.record_recipient_refusals(
        [planned.recipients.get(address="to2@firma.example")], RefusalSource.LINK, NOON
    )
    week_later = LEAVES + timedelta(days=8)
    _at(monkeypatch, week_later)
    assert offer_operations.reminder_due(offer, week_later) is True

    rem_sub = offer_operations.write_reminder(Platform(operator), planned.pk)
    reminder = OutreachMail.objects.get(submission=rem_sub)
    assert list(reminder.recipients.order_by("pk").values_list("address", "role")) == [
        (admin.email, "to"),
        ("cc@firma.example", "cc"),
        ("bcc@firma.example", "bcc"),
    ]
    (rem_planned,) = plan(operator, rem_sub, week_later)
    queue.send_outreach_mail(rem_planned.pk, week_later + timedelta(minutes=6))
    sent_reminder = Mailbox.sent[-1]
    assert sent_reminder.to == [admin.email]
    assert sent_reminder.cc == ["cc@firma.example"]
    assert sent_reminder.bcc == ["bcc@firma.example"]
    assert sent_reminder.extra_headers["In-Reply-To"] == planned.message_id

    # If all To recipients refused before reminder is written, reminder_due is False.
    plant2 = _plant_for(_tenant_of(firm), "İkinci GES", latitude=39.0)
    sub2 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub2,
        [
            Addressee(by_addr["cc@firma.example"], RecipientRole.TO),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.CC),
        ],
        _terms(firm, plant=plant2),
    )
    (planned2,) = plan(operator, sub2, week_later)
    queue.send_outreach_mail(planned2.pk, week_later + timedelta(minutes=6))
    offer2 = Offer.objects.get(mail=planned2)
    refusals.record_recipient_refusals(
        [planned2.recipients.get(address="cc@firma.example")], RefusalSource.LINK, week_later
    )
    later2 = week_later + timedelta(days=8)
    _at(monkeypatch, later2)
    assert offer_operations.reminder_due(offer2, later2) is False
    with pytest.raises(DomainError):
        offer_operations.write_reminder(Platform(operator), planned2.pk)


@override_settings(**CONNECTED)
@pytest.mark.parametrize("withdrawal", ["none", "one", "manual", "both"])
def test_offer_reminder_after_recipient_refusals(
    operator: User, monkeypatch: pytest.MonkeyPatch, withdrawal: str
) -> None:
    firm, admin = firm_with_team()
    other_address = "other@firma.example"
    add_contact(operator, firm, other_address)
    people = _by_address(firm)
    recipients = [
        Addressee(people[admin.email], RecipientRole.TO),
        Addressee(people[other_address], RecipientRole.TO),
    ]
    access = Platform(operator)
    earlier_sub = uuid4()
    operations.write_drafts(access, earlier_sub, recipients, "Konu", "Bilgi notu.")
    (earlier,) = plan(operator, earlier_sub, NOON)
    queue.send_outreach_mail(earlier.pk, LEAVES)
    earlier_token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1]))

    sub = uuid4()
    offer_operations.write_offer(
        access, sub, recipients, _terms(firm, plant=_plant_for(_tenant_of(firm)))
    )
    (mail,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(mail.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1]))
    refusals.refuse_by_link(earlier_token, admin.email, LEAVES)
    refusals.refuse_by_link(token, other_address, LEAVES)
    refusals.refuse_by_link(earlier_token, other_address, LEAVES)
    mail.refresh_from_db()
    assert (
        offer_operations.answer_of(Offer.objects.get(mail=mail))
        == offer_operations.OfferAnswer.NO_MORE_MAIL
    )
    if withdrawal == "manual":
        offer_operations.record_answer(
            access, mail.pk, mail.revision, offer_operations.OfferAnswer.NO_MORE_MAIL, None, ""
        )

    first = MailRefusal.objects.get(recipient__address=admin.email)
    second = MailRefusal.objects.get(recipient__address=other_address)
    if withdrawal == "both":
        other_operator = User.objects.create_user(
            "second-operator", is_superuser=True, is_staff=True
        )
        start = threading.Barrier(2, timeout=10)

        def withdraw(actor: User, refusal: MailRefusal) -> None:
            try:
                start.wait()
                operations.withdraw_refusal(
                    Platform(actor),
                    refusal.pk,
                    "Asked for emails again.",
                    revision=refusal.revision,
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [
                pool.submit(withdraw, operator, first),
                pool.submit(withdraw, other_operator, second),
            ]
            for future in pending:
                future.result(timeout=10)
    elif withdrawal != "none":
        operations.withdraw_refusal(
            access, first.pk, "Asked for emails again.", revision=first.revision
        )

    later = LEAVES + timedelta(days=8)
    _at(monkeypatch, later)
    offer = Offer.objects.get(mail=mail)
    console = _console(operator)
    earlier_page = console.get(_url("email", earlier.pk), headers={"Accept-Language": "en"})
    assert earlier_page.context["row"].state.label == (
        "Wants no emails" if withdrawal == "none" else "Sent"
    )
    if withdrawal in {"none", "manual"}:
        assert offer_operations.answer_of(offer) == offer_operations.OfferAnswer.NO_MORE_MAIL
        assert not offer_operations.reminder_due(offer, later)
        with pytest.raises(DomainError):
            offer_operations.write_reminder(access, mail.pk)
        return

    assert offer_operations.answer_of(offer) == offer_operations.OfferAnswer.NONE
    assert offer_operations.reminder_due(offer, later)
    rem_sub = offer_operations.write_reminder(access, mail.pk)
    (reminder,) = plan(operator, rem_sub, later)
    queue.send_outreach_mail(reminder.pk, later + timedelta(minutes=6))
    reminder.refresh_from_db()
    assert reminder.status == OutreachStatus.SENT
    assert Mailbox.sent[-1].to == (
        [admin.email, other_address] if withdrawal == "both" else [admin.email]
    )


@override_settings(**CONNECTED)
def test_test_copy_goes_only_to_operator_and_address_source_ignores_bcc(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "bcc@firma.example", name="BCC Kişi")
    by_addr = _by_address(firm)
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    mail = OutreachMail.objects.get(submission=sub)
    # Bcc contact's source/request is never disclosed in address_source.
    assert address_source(mail) == ""

    copy = operations.send_copy(Platform(operator), sub, seen(sub, NOON))
    assert copy is not None
    queue.send_outreach_mail(copy.pk, LEAVES)
    assert len(Mailbox.sent) == 1
    assert Mailbox.sent[0].to == [operator.email]
    assert Mailbox.sent[0].cc == []
    assert Mailbox.sent[0].bcc == []


@override_settings(**CONNECTED)
def test_erasure_deletes_shared_unsent_draft_and_keeps_sent_shared_mail(
    operator: User,
) -> None:
    firm, _admin = firm_with_team("Örnek Enerji")
    tenant = _tenant_of(firm)
    viewer, _vm = _add_member(
        tenant, "veli", "veli@firma.example", first_name="Veli", last_name="Can"
    )
    add_contact(operator, firm, "cc@firma.example", name="CC Kişi")
    by_addr = _by_address(firm)

    # Unsent shared draft involving viewer.
    draft_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        draft_sub,
        [
            Addressee(by_addr[viewer.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
        ],
        "Taslak",
        "Merhaba,\n\nTaslak metin.",
    )
    # Sent shared mail involving viewer.
    sent_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sent_sub,
        [
            Addressee(by_addr[viewer.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
        ],
        "Gönderilen",
        "Merhaba,\n\nGönderilen metin.",
    )
    (sent_mail,) = plan(operator, sent_sub, NOON)
    queue.send_outreach_mail(sent_mail.pk, LEAVES)

    erasure.erase_account(viewer.pk, execute=True)

    # Shared unsent draft is deleted cleanly; sent shared mail survives while account is anonymized.
    assert not OutreachMail.objects.filter(submission=draft_sub).exists()
    assert OutreachMail.objects.filter(pk=sent_mail.pk).exists()
    assert erasure.is_erased(User.objects.get(pk=viewer.pk))
    kept_rows = [
        (row.address, row.role)
        for row in OutreachRecipient.objects.filter(mail=sent_mail).order_by("pk")
    ]
    assert kept_rows == [(viewer.email, "to"), ("cc@firma.example", "cc")]


@override_settings(**CONNECTED)
def test_restore_preserves_all_recipients_and_roles(operator: User) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "cc@firma.example", name="CC")
    add_contact(operator, firm, "bcc@firma.example", name="BCC")
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.BCC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (planned,) = plan(operator, sub, NOON)
    settle_after_restore(NOON)
    planned.refresh_from_db()
    assert (planned.status, planned.held_back) == (OutreachStatus.DRAFT, HeldBack.RESTORED)
    assert list(planned.recipients.order_by("pk").values_list("address", "role")) == [
        (admin.email, "to"),
        ("cc@firma.example", "cc"),
        ("bcc@firma.example", "bcc"),
    ]


class _FakeSMTPServer:
    """Minimal loopback SMTP server to exercise the real `pyracast.mail.smtp.EmailBackend`."""

    def __init__(self, reject: dict[str, bytes] | None = None) -> None:
        self.reject = reject or {}
        self.commands: list[str] = []
        self.data_payloads: list[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(5)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                self._handle(conn)

    def _handle(self, conn: socket.socket) -> None:
        file = conn.makefile("rwb", buffering=0)
        file.write(b"220 localhost ESMTP\r\n")
        while True:
            raw = file.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            cmd = line.split(" ", 1)[0].upper()
            self.commands.append(line)
            if cmd == "EHLO":
                file.write(b"250-localhost\r\n250 8BITMIME\r\n")
            elif cmd == "MAIL":
                file.write(b"250 OK\r\n")
            elif cmd == "RCPT":
                matched = next(
                    (reply for addr, reply in self.reject.items() if addr in line.lower()), None
                )
                file.write(matched or b"250 OK\r\n")
            elif cmd == "RSET":
                file.write(b"250 OK\r\n")
            elif cmd == "DATA":
                file.write(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                chunks: list[bytes] = []
                while True:
                    part = file.readline()
                    if not part or part == b".\r\n":
                        break
                    chunks.append(part)
                self.data_payloads.append(b"".join(chunks))
                file.write(b"250 Queued\r\n")
            elif cmd == "QUIT":
                file.write(b"221 Bye\r\n")
                break
            else:
                file.write(b"250 OK\r\n")

    def close(self) -> None:
        self._stop.set()
        self._sock.close()
        self._thread.join(timeout=2)


def _smtp_settings(port: int) -> dict[str, Any]:
    return {
        "PYRACAST_OUTREACH_FROM_EMAIL": "deniz@pyracast.example",
        "MAILERS": {
            "outreach": {
                "BACKEND": "pyracast.mail.smtp.EmailBackend",
                "OPTIONS": {
                    "host": "127.0.0.1",
                    "port": port,
                    "use_tls": False,
                    "timeout": 5,
                },
            }
        },
    }


def test_smtp_backend_all_or_nothing_on_partial_rcpt_rejection_and_strips_bcc(
    operator: User,
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    for addr in (
        "to2@firma.example",
        "cc1@firma.example",
        "bcc1@firma.example",
        "bcc2@firma.example",
    ):
        add_contact(operator, firm, addr, name=addr.split("@")[0].title())
    by_addr = _by_address(firm)
    five = [
        Addressee(by_addr[admin.email], RecipientRole.TO),
        Addressee(by_addr["to2@firma.example"], RecipientRole.TO),
        Addressee(by_addr["cc1@firma.example"], RecipientRole.CC),
        Addressee(by_addr["bcc1@firma.example"], RecipientRole.BCC),
        Addressee(by_addr["bcc2@firma.example"], RecipientRole.BCC),
    ]

    # 1) 1 of 5 rejected with 550 -> RSET, zero DATA, held back as DRAFT + ADDRESS_REJECTED.
    server_550 = _FakeSMTPServer(reject={"bcc1@firma.example": b"550 No such user\r\n"})
    try:
        with override_settings(**_smtp_settings(server_550.port)):
            sub1 = uuid4()
            operations.write_drafts(Platform(operator), sub1, five, "Konu", "Merhaba,\n\nMetin.")
            (planned1,) = plan(operator, sub1, NOON)
            queue.send_outreach_mail(planned1.pk, LEAVES)
    finally:
        server_550.close()
    planned1.refresh_from_db()
    assert (planned1.status, planned1.held_back) == (
        OutreachStatus.DRAFT,
        HeldBack.ADDRESS_REJECTED,
    )
    assert server_550.data_payloads == []
    assert any(cmd.upper() == "RSET" for cmd in server_550.commands)

    # 2) 1 of 5 rejected with 450 -> RSET, zero DATA, retried as PLANNED + NOT_SENT.
    server_450 = _FakeSMTPServer(reject={"cc1@firma.example": b"450 Try again later\r\n"})
    try:
        with override_settings(**_smtp_settings(server_450.port)):
            sub2 = uuid4()
            operations.write_drafts(Platform(operator), sub2, five, "Konu", "Merhaba,\n\nMetin.")
            (planned2,) = plan(operator, sub2, NOON)
            queue.send_outreach_mail(planned2.pk, LEAVES)
    finally:
        server_450.close()
    planned2.refresh_from_db()
    assert (planned2.status, planned2.held_back) == (
        OutreachStatus.PLANNED,
        HeldBack.NOT_SENT,
    )
    assert server_450.data_payloads == []
    assert any(cmd.upper() == "RSET" for cmd in server_450.commands)

    # 3) All 5 accepted -> single DATA with To and Cc headers and NO Bcc anywhere in headers.
    server_ok = _FakeSMTPServer()
    try:
        with override_settings(**_smtp_settings(server_ok.port)):
            sub3 = uuid4()
            operations.write_drafts(Platform(operator), sub3, five, "Konu", "Merhaba,\n\nMetin.")
            (planned3,) = plan(operator, sub3, NOON)
            queue.send_outreach_mail(planned3.pk, LEAVES)
    finally:
        server_ok.close()
    planned3.refresh_from_db()
    assert planned3.status == OutreachStatus.SENT
    assert len(server_ok.data_payloads) == 1
    raw_headers = server_ok.data_payloads[0].split(b"\r\n\r\n", 1)[0].decode("utf-8")
    assert f"To: {admin.email}, to2@firma.example" in raw_headers
    assert "Cc: cc1@firma.example" in raw_headers
    assert "bcc" not in raw_headers.lower()
    assert "bcc1@firma.example" not in raw_headers
    assert "bcc2@firma.example" not in raw_headers


@override_settings(**CONNECTED)
def test_step1_multi_firm_search_add_and_validation_and_draft_people_edges(
    operator: User,
) -> None:
    first, admin1 = firm_with_team("Örnek Enerji")
    second, _admin2 = firm_with_team("Bozkır Enerji")  # noqa: RUF001
    client = _console(operator)
    by1 = _by_address(first)
    admin1_key = by1[admin1.email].key
    own_key = by1[operator.email].key
    base_url = f"{_url('email_people')}?firm={first.tenant_id}"

    # Search for a second company from Step 1, then add it, then add a typed company.
    searched = client.post(
        base_url,
        {
            "action": "search",
            "company": f"0:firm:{first.tenant_id}",
            "pick-0": [admin1_key],
            f"role-0-{admin1_key}": "to",
            "q": "Bozkır",  # noqa: RUF001
        },
    )
    assert searched.status_code == 200
    assert "Bozkır Enerji" in searched.content.decode()  # noqa: RUF001

    added_ws = client.post(
        base_url,
        {
            "action": f"add_firm:firm:{second.tenant_id}",
            "company": f"0:firm:{first.tenant_id}",
            "pick-0": [admin1_key],
            f"role-0-{admin1_key}": "to",
        },
    )
    assert added_ws.status_code == 302
    assert f"firm={second.tenant_id}" in added_ws["Location"]

    bad_typed = client.post(
        base_url,
        {
            "action": "add_typed",
            "company": f"0:firm:{first.tenant_id}",
            "new_company": "   ",
        },
    )
    assert bad_typed.status_code == 400
    added_typed = client.post(
        base_url,
        {
            "action": "add_typed",
            "company": f"0:firm:{first.tenant_id}",
            "new_company": "Yeni Firma",
        },
    )
    assert added_typed.status_code == 302
    assert "name=Yeni+Firma" in added_typed["Location"]

    # Step 1 validation errors: nothing selected, own in To, only Cc.
    for payload, expected in (
        ({"action": "continue", "company": f"0:firm:{first.tenant_id}"}, "Choose at least one"),
        (
            {
                "action": "continue",
                "company": f"0:firm:{first.tenant_id}",
                "pick-0": [own_key],
                f"role-0-{own_key}": "to",
            },
            "Cc or Bcc",
        ),
        (
            {
                "action": "continue",
                "company": f"0:firm:{first.tenant_id}",
                "pick-0": [admin1_key],
                f"role-0-{admin1_key}": "cc",
            },
            "recipient in To",
        ),
    ):
        resp = client.post(base_url, payload)
        assert resp.status_code == 400
        assert expected in resp.content.decode()

    # Duplicate role in query string redirects cleanly with error across Step 1/2 pages.
    dup_q = f"?firm={first.tenant_id}&to={admin1_key}&cc={admin1_key}"
    for view_name in ("email_people", "email_text", "email_comparison", "email_offer"):
        dup = client.get(_url(view_name) + dup_q, follow=True)
        assert "two roles" in dup.content.decode()

    # Cc and Bcc appear in Step 2 header (_written_to).
    add_contact(operator, first, "cc@firma.example", name="CC Kişi")
    cc_key = _by_address(first)["cc@firma.example"].key
    step2 = client.get(
        f"{_url('email_text')}?firm={first.tenant_id}&to={admin1_key}&cc={cc_key}&bcc={own_key}"
    )
    assert "Cc: CC Kişi" in step2.content.decode()
    assert "Bcc:" in step2.content.decode()

    # Draft people editor: inline add, invalid save, wrong id 404, sent redirect.
    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by1[admin1.email], RecipientRole.TO),
            Addressee(_by_address(first)["cc@firma.example"], RecipientRole.CC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    mail = OutreachMail.objects.get(submission=sub)
    assert str(mail.recipients.first()).startswith("Outreach recipient ")
    assert client.get(_url("email_draft_people", sub, mail.pk + 999)).status_code == 404

    inline_bad = client.post(
        _url("email_draft_people", sub, mail.pk),
        {
            "action": "add:0",
            "company": f"0:firm:{first.tenant_id}",
            "pick-0": [admin1_key],
            f"role-0-{admin1_key}": "to",
            "add_address-0": "yeni@baska.example",
            "add_name-0": "Yeni Kişi",
        },
    )
    assert inline_bad.status_code == 400
    inline_ok = client.post(
        _url("email_draft_people", sub, mail.pk),
        {
            "action": "add:0",
            "company": f"0:firm:{first.tenant_id}",
            "pick-0": [admin1_key],
            f"role-0-{admin1_key}": "to",
            "add_address-0": "yeni@baska.example",
            "add_name-0": "Yeni Kişi",
            "add_domain-0": "on",
        },
    )
    assert inline_ok.status_code == 200
    assert Contact.objects.filter(address="yeni@baska.example").exists()

    # Empty save on draft_people returns 400.
    empty_save = client.post(
        _url("email_draft_people", sub, mail.pk),
        {"action": "save", "company": f"0:firm:{first.tenant_id}"},
    )
    assert empty_save.status_code == 400

    # Once sent, draft_people redirects to the mail detail page.
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    redirected = client.get(_url("email_draft_people", sub, mail.pk))
    assert redirected.status_code == 302

    # Submitting NO_MORE_MAIL without picking any recipient fails validation.
    missing_pick = client.post(
        _url("email", planned.pk),
        {"outcome": "no_more_mail", "note": ""},
    )
    assert missing_pick.status_code == 400
    assert "Choose who does not want our emails." in missing_pick.content.decode()
    assert "Choose how they said so." in missing_pick.content.decode()


@override_settings(**CONNECTED)
def test_safety_guards_offer_no_more_mail_form_and_carries_exactly(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    other, _admin2 = firm_with_team("Bozkır Enerji")  # noqa: RUF001
    plant = _plant_for(_tenant_of(firm))
    add_contact(operator, firm, "cc@firma.example", name="CC")
    by_addr = _by_address(firm)

    # Offer NO_MORE_MAIL without picking recipient fails form validation.
    sub = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
        ],
        _terms(firm, plant=plant),
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)
    planned.refresh_from_db()
    client = _console(operator)
    resp = client.post(
        _url("email_offer_answer", planned.pk),
        {"revision": planned.revision, "answer": "no_more_mail", "note": ""},
    )
    assert resp.status_code == 400
    assert "Choose who does not want our emails." in resp.content.decode()
    assert "Choose how they said so." in resp.content.decode()

    # Backfill blank contact name on duplicate add_contact, and check mixed address_source.
    blank_c = operations.add_contact(
        Platform(operator),
        firm,
        operations.NewContact(
            address="bos@firma.example",
            name="",
            domain_confirmed=True,
            source="Web sitesi",
        ),
    )
    filled_c = operations.add_contact(
        Platform(operator),
        firm,
        operations.NewContact(address="bos@firma.example", name="Dolu Ad", domain_confirmed=True),
    )
    assert filled_c.pk == blank_c.pk
    assert filled_c.name == "Dolu Ad"

    # Mixed visible sources -> address_source returns "".
    by_addr2 = _by_address(firm)
    mixed_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        mixed_sub,
        [
            Addressee(by_addr2[admin.email], RecipientRole.TO),
            Addressee(by_addr2["bos@firma.example"], RecipientRole.CC),
        ],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    assert address_source(OutreachMail.objects.get(submission=mixed_sub)) == ""

    # validate_addressees rejects empty list and cross-company person.
    with pytest.raises(DomainError):
        operations.validate_addressees(firm, [])
    with pytest.raises(DomainError):
        operations.validate_addressees(
            firm,
            [
                Addressee(
                    _by_address(other)[_by_address(other).__iter__().__next__()], RecipientRole.TO
                )
            ],
        )
    with pytest.raises(DomainError):
        operations.write_letters(Platform(operator), uuid4(), [], kind=OutreachKind.OWN_TEXT)

    # carries_exactly guard in queue._authorize holds mail back if message headers drift.
    guard_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        guard_sub,
        [Addressee(by_addr2[admin.email], RecipientRole.TO)],
        "Konu",
        "Merhaba,\n\nMetin.",
    )
    (guard_mail,) = plan(operator, guard_sub, NOON)
    Mailbox.reset()
    monkeypatch.setattr(queue, "carries_exactly", lambda *_args: False)
    queue.send_outreach_mail(guard_mail.pk, LEAVES)
    guard_mail.refresh_from_db()
    assert Mailbox.sent == []
    assert (guard_mail.status, guard_mail.held_back) == (
        OutreachStatus.DRAFT,
        HeldBack.NOT_OF_THE_FIRM,
    )


@override_settings(**CONNECTED)
def test_greeting_is_composed_from_current_to_never_leaking_bcc_or_departed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    firm, ayse = firm_with_team()
    mehmet, _ = _add_member(
        _tenant_of(firm), "mehmet", "mehmet@ornek.example", first_name="Mehmet", last_name="Demir"
    )
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[ayse.email], RecipientRole.TO),
            Addressee(by_addr[mehmet.email], RecipientRole.CC),
        ],
        "Konu",
        "Santral ile ilgili bir not.",
    )
    mail = OutreachMail.objects.get(submission=sub)
    # Initial preview greets Ayşe, without storing the greeting in mail.message.
    initial = operations.offer([mail], SenderDetails.objects.get(pk=1), NOON).composed
    assert "Sayın Ayşe Gök," in initial.text  # noqa: RUF001
    assert "Sayın Ayşe" not in mail.message  # noqa: RUF001

    # Move Ayşe to Bcc and Mehmet to To: preview and sent mail must greet Mehmet only.
    operations.update_recipients(
        Platform(operator),
        sub,
        mail.pk,
        [
            Addressee(by_addr[mehmet.email], RecipientRole.TO),
            Addressee(by_addr[ayse.email], RecipientRole.BCC),
        ],
    )
    mail.refresh_from_db()
    updated = operations.offer([mail], SenderDetails.objects.get(pk=1), NOON).composed
    assert "Sayın Mehmet Demir," in updated.text  # noqa: RUF001
    assert "Ayşe" not in updated.text
    assert "Ayşe" not in updated.html

    (planned,) = plan(operator, sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(planned.pk, LEAVES)
    assert len(Mailbox.sent) == 1
    assert "Sayın Mehmet Demir," in Mailbox.sent[0].body  # noqa: RUF001
    assert "Ayşe" not in Mailbox.sent[0].body


@override_settings(**CONNECTED)
def test_console_refusal_race_records_remaining_person_and_shows_partial_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    firm, ayse = firm_with_team()
    mehmet, _ = _add_member(
        _tenant_of(firm), "mehmet", "mehmet@ornek.example", first_name="Mehmet", last_name="Demir"
    )
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[ayse.email], RecipientRole.TO),
            Addressee(by_addr[mehmet.email], RecipientRole.CC),
        ],
        "Konu",
        "Bilgi notu.",
    )
    waiting = uuid4()
    operations.write_drafts(
        Platform(operator),
        waiting,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        "Yeni konu",
        "Bilgi notu.",
    )
    draft_mail = operations.drafts(waiting).get()
    (planned,) = plan(operator, sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(planned.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))
    ayse_row = OutreachRecipient.objects.get(mail=planned, address=ayse.email)
    mehmet_row = OutreachRecipient.objects.get(mail=planned, address=mehmet.email)

    console = _console(operator)
    # Operator opens page while both are unrefused, then Ayşe refuses via link before POST.
    before = console.get(_url("email", planned.pk))
    assert before.status_code == 200
    refusals.refuse_by_link(token, ayse.email, LEAVES + timedelta(minutes=1))

    edit = console.get(_url("email_draft_people", waiting, draft_mail.pk))
    assert edit.context["dropped_notes"] == [f"{ayse.email} does not want our emails."]
    assert all(not option.checked for option in edit.context["group"].team)

    # Partial refusal must be visible beside Ayşe on the mail page even while outcome is blank.
    partial_html = console.get(_url("email", planned.pk), headers=TURKISH).content.decode()
    assert "Yazmamızı istemiyor" in partial_html or "E-posta istemiyor" in partial_html  # noqa: RUF001

    # Submitting both [Ayşe, Mehmet] from the earlier GET must succeed and record Mehmet.
    resp = console.post(
        _url("email", planned.pk),
        {
            "outcome": OutreachOutcome.NO_MORE_MAIL,
            "refused_recipients": [str(ayse_row.pk), str(mehmet_row.pk)],
            "refused_by": "phone",
            "note": "İkisi de istedi",
        },
    )
    assert resp.status_code == 302, resp.content.decode()[:400]
    assert refusals.refused(ayse.email)
    assert refusals.refused(mehmet.email)
    planned.refresh_from_db()
    assert planned.outcome == OutreachOutcome.NO_MORE_MAIL


@override_settings(**CONNECTED)
def test_deleted_workspace_deleted_plant_missing_people_and_departed_reminder_to(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    console = _console(operator)

    # (a) Deleted workspace must never offer or save an unrelated typed firm's contacts.
    firm, ayse = firm_with_team("Ayni Firma")
    unrelated = Firm("Ayni Firma")
    typed_contact = operations.add_contact(
        Platform(operator),
        unrelated,
        operations.NewContact(
            address="yabanci@baska.example", name="Baska Kisi", domain_confirmed=True
        ),
    )
    plant_del = _plant_for(_tenant_of(firm), "Silinecek GES")
    sub = uuid4()
    by_addr = _by_address(firm)
    offer_operations.write_offer(
        Platform(operator),
        sub,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        _terms(firm, plant=plant_del),
    )
    mail = OutreachMail.objects.get(submission=sub)
    seen_before_del = seen(sub, NOON)
    assert firm.tenant_id is not None
    # Also seed a sent comparison mail for this workspace to test write_table after deletion.
    comp_del = Comparison.objects.create(
        plant=plant_del,
        plant_name=plant_del.name,
        first_month=date(2026, 10, 1),
        last_month=date(2026, 10, 1),
        public=True,
        statement={"blocks": [{"title": "Ekim 2026", "rows": []}]},
        table=b"xlsx",
        table_name="ekim.xlsx",
        created_at=NOON,
    )
    comp_del_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        comp_del_sub,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        "Ekim",
        "Not.",
        kind=OutreachKind.COMPARISON,
        comparison=comp_del,
    )
    (sent_del,) = plan(operator, comp_del_sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(sent_del.pk, LEAVES)

    # Delete workspace (cascade/set_null on tenant).
    Offer.objects.filter(mail=mail).update(plant=None)
    Comparison.objects.filter(pk=comp_del.pk).update(plant=None)
    Plant.objects.filter(pk=plant_del.pk).delete()
    Region.objects.filter(pk=plant_del.region_id).delete()
    Tenant.objects.filter(pk=firm.tenant_id).delete()
    mail.refresh_from_db()
    assert mail.workspace_deleted
    edit_get = console.get(_url("email_draft_people", sub, mail.pk), follow=True)
    assert typed_contact.address not in edit_get.content.decode()
    edit_offer_get = console.get(_url("email_offer_edit", sub), follow=True)
    assert edit_offer_get.status_code == 200
    assert console.post(_url("email_table", sent_del.pk)).status_code == 302
    with pytest.raises(DomainError):
        operations.update_recipients(
            Platform(operator),
            sub,
            mail.pk,
            [Addressee(_by_address(unrelated)[typed_contact.address], RecipientRole.TO)],
        )
    with pytest.raises(DomainError):
        offer_operations.rewrite_offer(Platform(operator), sub, _terms(unrelated))
    with pytest.raises(DomainError):
        operations.plan_mails(Platform(operator), sub, seen_before_del, operations.When.SOON)

    # (b) Soft-deleted plant on COMPARISON draft is rejected at plan_mails press, not queued.
    firm2, admin2 = firm_with_team("İkinci Firma")
    plant2 = _plant_for(_tenant_of(firm2), "İkinci GES")
    comp = Comparison.objects.create(
        plant=plant2,
        plant_name=plant2.name,
        first_month=date(2026, 11, 1),
        last_month=date(2026, 11, 1),
        public=True,
        statement={"blocks": [{"title": "Kasim 2026", "rows": []}]},
        table=b"xlsx",
        table_name="tablo.xlsx",
        created_at=NOON,
    )
    comp_sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        comp_sub,
        [Addressee(_by_address(firm2)[admin2.email], RecipientRole.TO)],
        "Karsilastirma",
        "Karsilastirdim.",
        kind=OutreachKind.COMPARISON,
        comparison=comp,
    )
    seen_digest = seen(comp_sub, NOON)
    Region.objects.filter(pk=plant2.region_id).update(deleted_at=NOON)
    with pytest.raises(DomainError):
        operations.plan_mails(Platform(operator), comp_sub, seen_digest, operations.When.SOON)
    assert OutreachMail.objects.get(submission=comp_sub).status == OutreachStatus.DRAFT

    # (c) Missing `people` field on new_offer is rejected (400), never bypasses people_shown.
    firm3, admin3 = firm_with_team("Üçüncü Firma")
    plant3 = _plant_for(_tenant_of(firm3), "Üçüncü GES")
    offer_url = f"{_url('email_offer')}?firm={firm3.tenant_id}&to=member-{admin3.pk}"
    missing_people = console.post(
        offer_url,
        {
            "submission": str(uuid4()),
            "plant": str(plant3.pk),
            "legal_name": "Üçüncü Firma A.Ş.",
            "price": "84.000",
            "starts_on": "2027-01-01",
            "ends_on": "2027-12-31",
            "valid_until": "2027-01-31",
        },
    )
    assert missing_people.status_code == 400
    assert not Offer.objects.filter(plant=plant3).exists()

    # (d) Departed To recipient on sent offer: stops reminder_due and explains why on offer page;
    # when one of two To recipients departs, reminder goes to the remaining one.
    mehmet3, _ = _add_member(
        _tenant_of(firm3),
        "mehmet3",
        "mehmet3@ucuncu.example",
        first_name="Mehmet",
        last_name="Demir",
    )
    by3 = _by_address(firm3)
    offer_sub = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        offer_sub,
        [
            Addressee(by3[admin3.email], RecipientRole.TO),
            Addressee(by3[mehmet3.email], RecipientRole.CC),
        ],
        _terms(firm3, plant=plant3),
    )
    (offer_mail,) = plan(operator, offer_sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(offer_mail.pk, LEAVES)
    offer_obj = Offer.objects.get(mail=offer_mail)
    # Remove admin3 from the workspace before day 7.
    week_later = LEAVES + timedelta(days=8)
    _at(monkeypatch, week_later)
    assert offer_operations.reminder_blocked_reason(offer_obj, week_later) == ""
    assert firm3.tenant_id is not None
    Membership.objects.filter(tenant_id=firm3.tenant_id, user=admin3).delete()
    assert not offer_operations.reminder_due(offer_obj, week_later)
    with pytest.raises(DomainError):
        offer_operations.write_reminder(Platform(operator), offer_mail.pk)
    offer_html = console.get(_url("email_offer_answer", offer_mail.pk)).content.decode()
    assert "reminder" in offer_html.lower()

    # When 1 of 2 To recipients departs, reminder goes to the remaining To recipient only.
    firm4, admin4 = firm_with_team("Dorduncu Firma")
    plant4 = _plant_for(_tenant_of(firm4), "Dorduncu GES")
    second4, _ = _add_member(
        _tenant_of(firm4),
        "ikinci4",
        "ikinci4@dorduncu.example",
        first_name="Ikinci",
        last_name="Kisi",
    )
    by4 = _by_address(firm4)
    _at(monkeypatch, NOON)
    sub4 = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub4,
        [
            Addressee(by4[admin4.email], RecipientRole.TO),
            Addressee(by4[second4.email], RecipientRole.TO),
        ],
        _terms(firm4, plant=plant4),
    )
    (mail4,) = plan(operator, sub4, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(mail4.pk, LEAVES)
    assert firm4.tenant_id is not None
    Membership.objects.filter(tenant_id=firm4.tenant_id, user=admin4).delete()
    _at(monkeypatch, week_later)
    rem_sub = offer_operations.write_reminder(Platform(operator), mail4.pk)
    rem_mail = OutreachMail.objects.get(submission=rem_sub)
    assert [r.address for r in rem_mail.recipients.all()] == [second4.email]


@override_settings(**CONNECTED)
def test_smtp_rejected_address_is_named_to_the_operator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import smtplib

    from tests.support.smtp import SMTP

    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    firm, ayse = firm_with_team()
    bad = operations.add_contact(
        Platform(operator),
        firm,
        operations.NewContact(
            address="bad@ornek.example", name="Bozuk Adres", domain_confirmed=True
        ),
    )
    good = operations.add_contact(
        Platform(operator),
        firm,
        operations.NewContact(
            address="good@ornek.example", name="İyi Adres", domain_confirmed=True
        ),
    )
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[ayse.email], RecipientRole.TO),
            Addressee(by_addr[bad.address], RecipientRole.CC),
            Addressee(by_addr[good.address], RecipientRole.BCC),
        ],
        "Konu",
        "Metin.",
    )
    (planned,) = plan(operator, sub, NOON)

    fake_smtp = SMTP()
    fake_smtp.recipient_responses = {bad.address: (550, b"5.1.1 user unknown")}
    monkeypatch.setattr(smtplib, "SMTP", lambda *args, **kwargs: fake_smtp)
    with override_settings(
        MAILERS={
            "default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"},
            "outreach": {
                "BACKEND": "pyracast.mail.smtp.EmailBackend",
                "OPTIONS": {"host": "127.0.0.1"},
            },
        }
    ):
        queue.send_outreach_mail(planned.pk, LEAVES)

    planned.refresh_from_db()
    assert planned.status == OutreachStatus.DRAFT
    assert planned.held_back == HeldBack.ADDRESS_REJECTED
    assert planned.held_back_detail == bad.address
    look_html = _console(operator).get(_url("email_look", sub)).content.decode()
    assert bad.address in look_html


@override_settings(**CONNECTED)
def test_refusal_page_masks_address_hides_bcc_and_accepts_other_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    firm, ayse = firm_with_team()
    mehmet, _ = _add_member(
        _tenant_of(firm), "mehmet", "mehmet@ornek.example", first_name="Mehmet", last_name="Demir"
    )
    by_addr = _by_address(firm)

    sub_a, sub_b = uuid4(), uuid4()
    operations.write_drafts(
        Platform(operator),
        sub_a,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        "Tek kişi",
        "Metin.",
    )
    operations.write_drafts(
        Platform(operator),
        sub_b,
        [
            Addressee(by_addr[ayse.email], RecipientRole.TO),
            Addressee(by_addr[mehmet.email], RecipientRole.BCC),
        ],
        "Gizli ile",
        "Metin.",
    )
    (mail_a,) = plan(operator, sub_a, NOON)
    (mail_b,) = plan(operator, sub_b, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(mail_a.pk, LEAVES)
    token_a = token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1]))
    queue.send_outreach_mail(mail_b.pk, LEAVES)
    token_b = token_of(cast(EmailMultiAlternatives, Mailbox.sent[-1]))

    # A mail with a hidden recipient looks like one without.
    mask = refusals.ShownAddress(0, refusals.masked(ayse.email))
    page_a, page_b = refusals.refusal_page(token_a), refusals.refusal_page(token_b)
    assert page_a == page_b == refusals.RefusalPage([mask])

    # One press refuses the visible person alone.
    today = timezone.localdate(LEAVES)
    assert refusals.refuse_by_link(token_b, "", LEAVES) == refusals.RefusalPage([mask], today)
    assert refusals.refused(ayse.email)
    assert not refusals.refused(mehmet.email)
    mail_b.refresh_from_db()
    assert refusals.mail_outcome(mail_b) == ""

    # The hidden one types the address; the answer is that of any other address.
    assert refusals.refuse_by_link(token_b, "stranger@other.example", LEAVES) == (
        refusals.RefusalPage([])
    )
    assert refusals.refuse_by_link(token_b, mehmet.email, LEAVES) == refusals.RefusalPage([])
    assert refusals.refused(mehmet.email)
    mail_b.refresh_from_db()
    assert refusals.mail_outcome(mail_b) == OutreachOutcome.NO_MORE_MAIL
    # Once both addresses are our own, no company is left that could have refused.
    ours = {ayse.email, mehmet.email}
    assert refusals.mail_outcome(mail_b, ours=ours) == ""


@override_settings(**CONNECTED)
def test_console_refusal_withdrawal_keeps_history_and_allows_re_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _at(monkeypatch, NOON)
    operator = platform_operator()
    sender(operator)
    firm, ayse = firm_with_team()
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        "Konu",
        "Metin.",
    )
    (mail,) = plan(operator, sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(mail.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))

    refusals.refuse_by_link(token, "", LEAVES)
    refusal = MailRefusal.objects.get()
    assert refusals.refused(ayse.email)

    console = _console(operator)
    withdraw_url = _url("email_refusal_withdraw", refusal.pk)
    # Blank note is refused (both via view and direct operation call).
    assert (
        console.post(withdraw_url, {"revision": refusal.revision, "note": "   "}).status_code == 400
    )
    with pytest.raises(DomainError):
        operations.withdraw_refusal(
            Platform(operator), refusal.pk, "   ", revision=refusal.revision
        )
    assert refusals.refused(ayse.email)

    # Valid note withdraws the refusal while keeping the row in history; second call is idempotent.
    note_text = "Ayşe telefonda istedi, 26 Aralik"
    ok = console.post(withdraw_url, {"revision": refusal.revision, "note": note_text})
    assert ok.status_code == 302
    operations.withdraw_refusal(
        Platform(operator), refusal.pk, "second note ignored", revision=refusal.revision
    )
    assert MailRefusal.objects.count() == 1
    refusal.refresh_from_db()
    assert refusal.withdrawn_at is not None
    assert refusal.withdrawn_by_id == operator.pk
    assert refusal.withdrawal_note == note_text
    assert not refusals.refused(ayse.email)

    # Own-only recipient list, nonexistent told-refusal id, and >MAX_RECIPIENTS are guarded.
    assert refusals.record_recipient_refusals([], RefusalSource.TOLD, LEAVES) == 0
    with pytest.raises(DomainError):
        refusals.record_told_refusals(mail, [999999], LEAVES, operator.pk)
    extra_mail = OutreachMail.objects.create(
        submission=uuid4(),
        firm_name=firm.name,
        tenant_id=firm.tenant_id,
        of_workspace=True,
        subject="Cok",
        message="Not.",
        author=operator,
        created_at=NOON,
    )
    OutreachRecipient.objects.bulk_create(
        OutreachRecipient(
            mail=extra_mail,
            role=RecipientRole.TO,
            address=f"p{idx}@firma.example",
        )
        for idx in range(16)
    )
    assert queue.invalid_recipients(extra_mail) == ["p15@firma.example"]

    # History page shows withdrawn row; new press on link refuses again.
    page_html = console.get(_url("email_refusals"), headers=TURKISH).content.decode()
    assert note_text in page_html
    refusals.refuse_by_link(token, "", LEAVES + timedelta(hours=1))
    assert refusals.refused(ayse.email)
    reopened = MailRefusal.objects.get(pk=refusal.pk)
    assert reopened.withdrawn_at is None
    assert reopened.withdrawal_note == ""


@override_settings(**CONNECTED)
def test_stale_refusal_withdrawal_page_cannot_clear_a_newer_refusal(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _at(monkeypatch, NOON)
    firm, ayse = firm_with_team()
    by_addr = _by_address(firm)

    sub = uuid4()
    operations.write_drafts(
        Platform(operator),
        sub,
        [Addressee(by_addr[ayse.email], RecipientRole.TO)],
        "Konu",
        "Metin.",
    )
    (mail,) = plan(operator, sub, NOON)
    Mailbox.reset()
    queue.send_outreach_mail(mail.pk, LEAVES)
    token = token_of(cast(EmailMultiAlternatives, Mailbox.sent[0]))

    refusals.refuse_by_link(token, "", LEAVES)
    refusal = MailRefusal.objects.get()
    console = _console(operator)
    withdraw_url = _url("email_refusal_withdraw", refusal.pk)

    # Two pages opened for the first refusal both carry its revision.
    first_page = console.get(_url("email_refusals")).content.decode()
    assert f'name="revision" value="{refusal.revision}"' in first_page
    stale_post = {"revision": refusal.revision, "note": "Asked on phone"}

    # First page withdraws the refusal, then the recipient refuses again.
    assert console.post(withdraw_url, stale_post).status_code == 302
    refusals.refuse_by_link(token, "", LEAVES + timedelta(hours=1))
    refusal.refresh_from_db()
    assert refusals.refused(ayse.email)

    # Second old page is refused and leaves the newer refusal in place.
    stale_resp = console.post(withdraw_url, stale_post)
    assert stale_resp.status_code == 400
    assert "The refusal changed after you opened this page." in stale_resp.content.decode()
    assert refusals.refused(ayse.email)

    # A fresh page carrying the newer revision withdraws it.
    fresh = console.post(
        withdraw_url,
        {"revision": refusal.revision, "note": "Asked again later"},
    )
    assert fresh.status_code == 302
    assert not refusals.refused(ayse.email)


def test_inline_contact_form_keeps_the_valid_company_among_malformed_rows(operator: User) -> None:
    firm, member = firm_with_team()
    client = _console(operator)
    url = _url("email_people")
    company = f"firm:{firm.tenant_id}"
    member_key = f"member-{member.pk}"
    form = {
        "company": ["broken", "4:unknown:123", f"0:{company}", f"1:{company}"],
        "pick-0": member_key,
        "pick-1": "member-999",
    }
    invalid_address = client.post(
        url, form | {"action": "add:0", "add_address-0": "missing-domain"}
    )
    assert invalid_address.status_code == 400
    (group,) = invalid_address.context["groups"]
    assert group.firm == firm
    assert [option.person.key for option in group.team if option.checked] == [member_key]
    assert "Enter a valid email address." in invalid_address.content.decode()
    assert not Contact.objects.exists()

    duplicate = client.post(url, form | {"action": f"add_firm:{company}"}, follow=True)
    (group,) = duplicate.context["groups"]
    assert group.firm == firm
    assert [option.person.key for option in group.team if option.checked] == [member_key]


@override_settings(**CONNECTED)
def test_a_current_forecast_address_receives_company_mail(operator: User) -> None:
    firm, _member = firm_with_team()
    plant = _plant_for(_tenant_of(firm))
    schedule = ReminderSchedule.objects.create(region=plant.region, effective_from=NOON)
    address = "control@firm.example"
    ReminderRecipient.objects.create(schedule=schedule, address=address, key=recipient_key(address))
    submission = uuid4()
    operations.write_drafts(
        Platform(operator),
        submission,
        [Addressee(_by_address(firm)[address], RecipientRole.TO)],
        "Company update",
        "Here is the update.",
    )
    (mail,) = plan(operator, submission, NOON)
    queue.send_outreach_mail(mail.pk, LEAVES)
    mail.refresh_from_db()
    assert mail.status == OutreachStatus.SENT
    assert [message.to for message in Mailbox.sent] == [[address]]


@override_settings(**CONNECTED)
def test_reminder_recipients_stay_within_the_offer_and_its_roles(
    operator: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    plant = _plant_for(_tenant_of(firm))
    add_contact(operator, firm, "cc@firma.example", name="CC")
    add_contact(operator, firm, "bcc@firma.example", name="BCC")
    add_contact(operator, firm, "extra@firma.example", name="Extra")
    by_addr = _by_address(firm)

    sub = uuid4()
    offer_operations.write_offer(
        Platform(operator),
        sub,
        [
            Addressee(by_addr[admin.email], RecipientRole.TO),
            Addressee(by_addr["cc@firma.example"], RecipientRole.CC),
            Addressee(by_addr["bcc@firma.example"], RecipientRole.BCC),
        ],
        _terms(firm, plant=plant),
    )
    (planned,) = plan(operator, sub, NOON)
    queue.send_outreach_mail(planned.pk, LEAVES)

    week_later = LEAVES + timedelta(days=8)
    _at(monkeypatch, week_later)
    rem_sub = offer_operations.write_reminder(Platform(operator), planned.pk)
    reminder = OutreachMail.objects.get(submission=rem_sub)

    console = _console(operator)
    edit_url = _url("email_draft_people", rem_sub, reminder.pk)
    page = console.get(edit_url).content.decode()
    admin_key = by_addr[admin.email].key
    bcc_key = by_addr["bcc@firma.example"].key
    extra_key = by_addr["extra@firma.example"].key
    assert "extra@firma.example" not in page
    assert 'name="add_address-0"' not in page
    assert f'name="role-0-{bcc_key}" value="bcc"' in page
    assert f'name="role-0-{bcc_key}" value="to"' not in page
    assert f'name="role-0-{bcc_key}" value="cc"' not in page
    assert f'name="role-0-{admin_key}" value="to"' in page
    assert f'name="role-0-{admin_key}" value="cc"' not in page

    company = f"0:firm:{firm.tenant_id}"
    # Inline adding on a reminder is refused.
    add_resp = console.post(
        edit_url,
        {
            "company": company,
            "action": "add:0",
            "add_address-0": "new@firma.example",
            "pick-0": [admin_key],
            f"role-0-{admin_key}": "to",
        },
    )
    assert add_resp.status_code == 400
    assert not Contact.objects.filter(address="new@firma.example").exists()

    # Promoting Bcc to To or adding another contact is refused on save.
    promote_resp = console.post(
        edit_url,
        {
            "company": company,
            "action": "save",
            "pick-0": [admin_key, bcc_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{bcc_key}": "to",
        },
    )
    assert promote_resp.status_code == 400
    extra_resp = console.post(
        edit_url,
        {
            "company": company,
            "action": "save",
            "pick-0": [admin_key, extra_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{extra_key}": "to",
        },
    )
    assert extra_resp.status_code == 400

    # Dropping Cc while keeping To and Bcc in their original roles is allowed.
    drop_cc = console.post(
        edit_url,
        {
            "company": company,
            "action": "save",
            "pick-0": [admin_key, bcc_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{bcc_key}": "bcc",
        },
    )
    assert drop_cc.status_code == 302
    assert list(reminder.recipients.order_by("pk").values_list("address", "role")) == [
        (admin.email, "to"),
        ("bcc@firma.example", "bcc"),
    ]

    # Planning also refuses a reminder whose recipients or roles diverged from its offer.
    reminder.recipients.filter(address="bcc@firma.example").update(role=RecipientRole.TO)
    with pytest.raises(DomainError, match="recipients of its offer"):
        plan(operator, rem_sub, week_later)
    reminder.recipients.filter(address="bcc@firma.example").update(role=RecipientRole.BCC)
    OutreachRecipient.objects.create(
        mail=reminder,
        role=RecipientRole.CC,
        contact=by_addr["extra@firma.example"].contact,
        name="Extra",
        address="extra@firma.example",
    )
    with pytest.raises(DomainError, match="recipients of its offer"):
        plan(operator, rem_sub, week_later)


@override_settings(**CONNECTED)
def test_adding_an_already_chosen_contact_keeps_its_role(operator: User) -> None:
    firm, admin = firm_with_team("Örnek Enerji")
    add_contact(operator, firm, "bcc@firma.example", name="Gizli")
    plant = _plant_for(_tenant_of(firm))
    schedule = ReminderSchedule.objects.create(region=plant.region, effective_from=NOON)
    forecast_addr = "plan@firma.example"
    ReminderRecipient.objects.create(
        schedule=schedule, address=forecast_addr, key=recipient_key(forecast_addr)
    )
    by_addr = _by_address(firm)
    admin_key = by_addr[admin.email].key
    bcc_key = by_addr["bcc@firma.example"].key
    forecast_key = by_addr[forecast_addr].key

    console = _console(operator)
    company = f"0:firm:{firm.tenant_id}"
    # Re-adding an already-selected Bcc contact preserves its Bcc role.
    added = console.post(
        _url("email_people"),
        {
            "company": company,
            "action": "add:0",
            "add_address-0": "bcc@firma.example",
            "pick-0": [admin_key, bcc_key, forecast_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{bcc_key}": "bcc",
            f"role-0-{forecast_key}": "bcc",
        },
        follow=True,
    )
    (group,) = added.context["groups"]
    by_key = {opt.person.key: opt for opt in group.all_options}
    assert (by_key[bcc_key].checked, by_key[bcc_key].role) == (True, "bcc")

    # Promoting a selected Bcc forecast recipient to a contact also preserves Bcc.
    promoted = console.post(
        _url("email_people"),
        {
            "company": company,
            "action": "add:0",
            "add_address-0": forecast_addr,
            "pick-0": [admin_key, bcc_key, forecast_key],
            f"role-0-{admin_key}": "to",
            f"role-0-{bcc_key}": "bcc",
            f"role-0-{forecast_key}": "bcc",
        },
        follow=True,
    )
    (group,) = promoted.context["groups"]
    by_email = {opt.person.address: opt for opt in group.all_options}
    assert (by_email[forecast_addr].checked, by_email[forecast_addr].role) == (True, "bcc")
    assert (by_email["bcc@firma.example"].checked, by_email["bcc@firma.example"].role) == (
        True,
        "bcc",
    )
