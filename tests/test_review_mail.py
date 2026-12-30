import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from datetime import timedelta
from itertools import pairwise
from typing import ClassVar, cast

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.mail.backends.base import BaseEmailBackend
from django.db import connection, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import (
    accept_workspace_invitation,
    invitation_digest,
    invite_workspace_member,
)
from pyracast.accounts.models import (
    Membership,
    OutboundMail,
    Tenant,
    UserLanguagePreference,
    WorkspaceAdminChange,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.accounts.operations import reassign_workspace_admin, remove_workspace_member
from pyracast.background.retry_policy import MAIL
from pyracast.mail.errors import DeliveryUncertainError, NotSentError
from pyracast.notifications import event_messages, outbox
from pyracast.notifications.models import ReminderSchedule
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.plants.approval import ReviewDecision
from pyracast.plants.models import Plant, PlantSubmission
from pyracast.regions.models import AuditAction, AuditEvent, Region
from pyracast.regions.operations import submit_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.customer_ranks import mail_to
from tests.support.domain import System, make_system, plant_today
from tests.support.notifications import ABSENT_HEADERS, links
from tests.support.outbox import after_the_quiet, deliver_mail

pytestmark = pytest.mark.django_db(transaction=True)

ORIGIN = "https://pyracast.example"
REASON = "The declared capacity does not match the grid licence."
ADMIN_ADDRESS = "plant-admin@example.com"


class Recorder(BaseEmailBackend):
    sent: ClassVar[list[EmailMessage]] = []

    def send_messages(self, email_messages: Sequence[EmailMessage] | None) -> int:
        assert email_messages is not None
        self.sent.extend(email_messages)
        return len(email_messages)


@pytest.fixture(autouse=True)
def recorder() -> Iterator[type[Recorder]]:
    Recorder.sent = []
    with override_settings(
        MAILERS={"default": {"BACKEND": "tests.test_review_mail.Recorder"}},
        PYRACAST_PUBLIC_ORIGIN=ORIGIN,
    ):
        yield Recorder


def addressed(user: User, address: str, language: str | None = None) -> User:
    user.email = address
    user.save(update_fields=["email"])
    EmailAddress.objects.create(user=user, email=address, verified=True, primary=True)
    if language is not None:
        UserLanguagePreference.objects.create(user=user, language=language)
    return user


def plant_system(*, language: str | None = None, approved: bool = False) -> System:
    system = make_system()
    addressed(system.member, ADMIN_ADDRESS, language)
    plant = Plant.objects.create(region=system.region, name="Kayseri solar park")
    PlantSubmission.objects.create(
        production_start=plant_today(),
        plant=plant,
        submitted_by=system.member,
    )
    if approved:
        approve(system)
        OutboundMail.objects.all().delete()
    return system


def approve(system: System) -> bool:
    return approve_region(
        system.admin,
        system.region.pk,
        timezone.now(),
        verified_market_code=False,
    )


def decide(system: System, decision: str, reason: str = REASON) -> bool:
    from pyracast.plants.approval import decide_review

    return decide_review(system.admin, system.region.pk, decision, reason=reason)


def another_workspace(name: str, address: str, language: str | None = None) -> Region:
    tenant = Tenant.objects.create(name=f"{name} workspace")
    administrator = addressed(User.objects.create_user(username=address), address, language)
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)
    return submit_region(
        Member(administrator),
        tenant.pk,
        name=name,
        latitude=41,
        longitude=30,
    )


def reject(system: System, region: Region, reason: str = REASON) -> bool:
    from pyracast.plants.approval import decide_review

    return decide_review(system.admin, region.pk, ReviewDecision.REJECT, reason=reason)


TRIGGERS: dict[str, tuple[bool, Callable[[System], bool], str]] = {
    "approved": (False, lambda system: approve(system), AuditAction.REGION_APPROVED),
    "rejected": (
        False,
        lambda system: decide(system, ReviewDecision.REJECT),
        AuditAction.REGION_REJECTED,
    ),
    "suspended": (
        True,
        lambda system: decide(system, ReviewDecision.SUSPEND),
        AuditAction.REGION_SUSPENDED,
    ),
}


def intents() -> list[tuple[str, str, str, dict[str, str]]]:
    return list(
        OutboundMail.objects.order_by("pk").values_list("kind", "recipient", "language", "context")
    )


def tables_holding(text: str) -> list[str]:
    found = []
    with connection.cursor() as cursor:
        for table in connection.introspection.table_names():
            cursor.execute(
                sql.SQL(
                    "SELECT count(*) FROM {} AS stored"
                    " WHERE strpos(row_to_json(stored)::text, %s) > 0"
                ).format(sql.Identifier(table)),
                [text],
            )
            if cursor.fetchone() != (0,):
                found.append(table)
    return found


def test_an_invitation_writes_one_intent_naming_only_its_invitation() -> None:
    tenant = Tenant.objects.create(name="Solar workspace")
    administrator = User.objects.create_user(username="workspace-admin", email="admin@example.com")
    Membership.objects.create(tenant=tenant, user=administrator, role=WorkspaceRole.ADMIN)

    invitation = invite_workspace_member(Member(administrator), tenant.pk, "guest@example.com")

    mail = OutboundMail.objects.get()
    assert (mail.kind, mail.recipient, mail.context, mail.invitation_id) == (
        "workspace_invitation",
        "guest@example.com",
        {},
        invitation.pk,
    )


@pytest.mark.parametrize("decision", sorted(TRIGGERS))
def test_a_review_decision_writes_one_intent_for_the_administrator_in_its_transaction(
    decision: str,
) -> None:
    approved, trigger, action = TRIGGERS[decision]
    system = plant_system(language="tr", approved=approved)

    with transaction.atomic():
        assert trigger(system) is True
        inside = intents()

    event = AuditEvent.objects.filter(action=action).latest("pk")
    notice = OutboundMail.objects.get()
    assert (notice.audit_event_id, notice.plant_id, notice.tenant_id, notice.recipient_user_id) == (
        event.pk,
        Plant.objects.get(region=system.region).pk,
        system.tenant.pk,
        system.member.pk,
    )
    assert inside == intents() == [(f"plant_{decision}", ADMIN_ADDRESS, "tr", {})]


@pytest.mark.parametrize("decision", sorted(TRIGGERS))
def test_a_rolled_back_review_decision_leaves_no_intent(decision: str) -> None:
    approved, trigger, _ = TRIGGERS[decision]
    system = plant_system(approved=approved)

    with pytest.raises(RuntimeError):
        rolled_back(lambda: trigger(system))

    assert intents() == []


def rolled_back(action: Callable[[], object]) -> None:
    with transaction.atomic():
        action()
        raise RuntimeError


def test_a_repeated_decision_writes_no_second_intent() -> None:
    system = plant_system()

    decide(system, ReviewDecision.REJECT)
    decide(system, ReviewDecision.REJECT)

    assert [kind for kind, *_ in intents()] == ["plant_rejected"]


def test_review_mail_goes_only_to_an_active_administrator_with_a_verified_address() -> None:
    system = plant_system()
    viewer = addressed(User.objects.create_user(username="viewer"), "viewer@example.com")
    Membership.objects.create(tenant=system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    unverified = another_workspace("Unverified", "unverified@example.com")
    EmailAddress.objects.filter(email="unverified@example.com").update(verified=False)
    inactive = another_workspace("Inactive", "inactive@example.com")
    User.objects.filter(username="inactive@example.com").update(is_active=False)

    for region in (system.region, unverified, inactive):
        reject(system, region)

    assert [recipient for _, recipient, *_ in intents()] == [ADMIN_ADDRESS]


def test_the_language_follows_each_recipient() -> None:
    english = plant_system(language="en")
    turkish = another_workspace("Turkish", "tr-admin@example.com", "tr")
    default = another_workspace("Default", "default-admin@example.com")

    for region in (english.region, turkish, default):
        reject(english, region)

    assert [(recipient, language) for _, recipient, language, _ in intents()] == [
        (ADMIN_ADDRESS, "en"),
        ("tr-admin@example.com", "tr"),
        ("default-admin@example.com", "en"),
    ]


def test_the_rejection_mail_names_the_plant_reason_and_a_link_from_the_configured_origin(
    recorder: type[Recorder],
) -> None:
    system = plant_system()
    operator, _ = verified_admin()

    operator.post(
        reverse("admin:workspace_decision", args=(system.region.pk,)),
        {
            "expected_revision": system.region.revision,
            "expected_status": "pending",
            "action": "reject",
            "decision_reason": REASON,
        },
        HTTP_X_FORWARDED_HOST="attacker.example",
        HTTP_X_FORWARDED_PROTO="http",
    )
    assert deliver_mail() == 1

    (message,) = recorder.sent
    link = (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/settings/?view=configuration"
    )
    assert message.to == [ADMIN_ADDRESS]
    assert message.subject == "Kayseri solar park was not approved"
    assert REASON in message.body
    assert link in message.body
    html = str(cast(EmailMultiAlternatives, message).alternatives[0][0])
    assert REASON in html
    assert link in html
    assert "attacker" not in message.body + html
    assert OutboundMail.objects.get().status == "sent"


@pytest.mark.parametrize(
    ("decision", "language", "subject", "sentence"),
    [
        ("approved", "en", "Kayseri solar park is approved", "Set up the forecast email"),
        (
            "approved",
            "tr",
            "Kayseri solar park onayland\u0131",
            "Tahmin e-postas\u0131n\u0131 ayarla",
        ),
        ("rejected", "en", "Kayseri solar park was not approved", "Reason"),
        ("rejected", "tr", "Kayseri solar park onaylanmad\u0131", "Gerekçe"),
        ("suspended", "en", "Kayseri solar park is suspended", "Reason"),
        ("suspended", "tr", "Kayseri solar park ask\u0131ya al\u0131nd\u0131", "Gerekçe"),
    ],
)
def test_the_decision_mail_is_rendered_in_the_recipient_language(
    recorder: type[Recorder], decision: str, language: str, subject: str, sentence: str
) -> None:
    approved, trigger, _ = TRIGGERS[decision]
    system = plant_system(language=language, approved=approved)
    trigger(system)

    assert deliver_mail(after_the_quiet()) == 1

    (message,) = recorder.sent
    assert message.subject == subject
    assert sentence in message.body
    assert system.tenant.name in message.body


def test_no_reason_of_another_workspace_reaches_a_mail(recorder: type[Recorder]) -> None:
    first = plant_system()
    second = another_workspace("Second", "second-admin@example.com")

    reject(first, first.region, "First workspace reason")
    reject(first, second, "Second workspace reason")
    deliver_mail()

    bodies = {message.to[0]: str(message.body) for message in recorder.sent}
    assert "First workspace reason" in bodies[ADMIN_ADDRESS]
    assert "Second workspace reason" not in bodies[ADMIN_ADDRESS]
    assert "Second workspace reason" in bodies["second-admin@example.com"]
    assert "First workspace reason" not in bodies["second-admin@example.com"]


def test_no_outbox_row_holds_the_reason_a_link_or_another_address() -> None:
    system = plant_system()
    decide(system, ReviewDecision.REJECT)

    assert "notifications_outboundmail" not in tables_holding(REASON)
    assert "notifications_outboundmail" not in tables_holding("/app/")
    assert OutboundMail.objects.get().context == {}


@pytest.mark.parametrize("change", ["removed", "deactivated"])
def test_a_member_who_left_before_sending_gets_no_mail(
    recorder: type[Recorder], change: str
) -> None:
    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    if change == "removed":
        Membership.objects.filter(user=system.member).delete()
    else:
        User.objects.filter(pk=system.member.pk).update(is_active=False)

    assert deliver_mail() == 0

    assert recorder.sent == []
    assert OutboundMail.objects.values_list("status", "last_error").get() == (
        "skipped",
        "recipient_unavailable",
    )


def test_a_decision_mail_for_a_plant_in_the_trash_is_not_sent(recorder: type[Recorder]) -> None:
    from pyracast.trash import trash_region

    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    trash_region(Member(system.member), system.tenant.pk, system.region.pk)

    assert deliver_mail() == 0
    assert OutboundMail.objects.values_list("status", "last_error").get() == (
        "skipped",
        "subject_unavailable",
    )


def role_system() -> tuple[Tenant, User, User, User]:
    platform = User.objects.create_user(username="platform", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name="Role workspace")
    former = addressed(User.objects.create_user(username="former"), "former@example.com", "tr")
    chosen = addressed(User.objects.create_user(username="chosen"), "chosen@example.com")
    Membership.objects.create(tenant=tenant, user=former, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=tenant, user=chosen, role=WorkspaceRole.VIEWER)
    return tenant, platform, former, chosen


def test_a_moved_administrator_role_mails_the_new_and_the_former_administrator(
    recorder: type[Recorder],
) -> None:
    tenant, platform, former, chosen = role_system()

    with transaction.atomic():
        assert reassign_workspace_admin(platform, tenant.pk, chosen.pk, expected_admin_id=former.pk)
        inside = intents()
    assert deliver_mail() == 2

    assert {(kind, recipient, language) for kind, recipient, language, _ in inside} == {
        ("workspace_admin_assigned", "chosen@example.com", "en"),
        ("workspace_admin_released", "former@example.com", "tr"),
    }
    messages = {message.to[0]: message for message in recorder.sent}
    assert f"{ORIGIN}/app/w/{tenant.pk}/members/" in str(messages["chosen@example.com"].body)
    assert f"{ORIGIN}/app/w/{tenant.pk}/" in str(messages["former@example.com"].body)
    assert "Role workspace" in str(messages["former@example.com"].body)
    assert "chosen@example.com" not in str(messages["former@example.com"].body)


def test_an_unchanged_or_rolled_back_role_change_writes_no_mail() -> None:
    tenant, platform, former, chosen = role_system()

    assert not reassign_workspace_admin(platform, tenant.pk, former.pk, expected_admin_id=None)
    with pytest.raises(RuntimeError):
        rolled_back(
            lambda: reassign_workspace_admin(
                platform, tenant.pk, chosen.pk, expected_admin_id=former.pk
            )
        )

    assert intents() == []


def test_a_role_moved_to_a_member_of_a_workspace_without_an_administrator_mails_only_them() -> None:
    platform = User.objects.create_user(username="platform", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name="Unadministered")
    chosen = addressed(User.objects.create_user(username="chosen"), "chosen@example.com")
    Membership.objects.create(tenant=tenant, user=chosen, role=WorkspaceRole.VIEWER)

    reassign_workspace_admin(platform, tenant.pk, chosen.pk, expected_admin_id=None)

    assert [(kind, recipient) for kind, recipient, *_ in intents()] == [
        ("workspace_admin_assigned", "chosen@example.com")
    ]


def test_each_plant_reaches_only_its_own_workspace() -> None:
    first = plant_system()
    other_tenant = Tenant.objects.create(name="Other")
    other_admin = addressed(User.objects.create_user(username="other"), "other@example.com")
    Membership.objects.create(tenant=other_tenant, user=other_admin, role=WorkspaceRole.ADMIN)
    submit_region(
        Member(other_admin),
        other_tenant.pk,
        name="O",
        latitude=41,
        longitude=30,
    )

    decide(first, ReviewDecision.REJECT)

    assert [recipient for _, recipient, *_ in intents()] == [ADMIN_ADDRESS]


def test_a_role_mail_whose_change_record_is_gone_is_not_sent(recorder: type[Recorder]) -> None:
    tenant, platform, former, chosen = role_system()
    reassign_workspace_admin(platform, tenant.pk, chosen.pk, expected_admin_id=former.pk)
    WorkspaceAdminChange.objects.all().delete()

    assert deliver_mail() == 0

    assert recorder.sent == []
    assert set(OutboundMail.objects.values_list("status", "last_error")) == {
        ("skipped", "subject_unavailable")
    }


DECISION_TEXT: dict[tuple[str, str], tuple[str, str, tuple[str, ...], str, str]] = {
    ("approved", "en"): (
        "Kayseri solar park is approved",
        "",
        ("Workspace: Tenant",),
        "Choose who receives the forecast email.",
        "Set up the forecast email",
    ),
    ("approved", "tr"): (
        "Kayseri solar park onayland\u0131",
        "",
        ("Çal\u0131şma alan\u0131: Tenant",),
        "Tahmin e-postas\u0131n\u0131n al\u0131c\u0131lar\u0131n\u0131 belirleyin.",
        "Tahmin e-postas\u0131n\u0131 ayarla",
    ),
    ("rejected", "en"): (
        "Kayseri solar park was not approved",
        "",
        ("Workspace: Tenant", f"Reason: {REASON}"),
        "Correct the details and send the plant for approval again.",
        "Correct the details",
    ),
    ("rejected", "tr"): (
        "Kayseri solar park onaylanmad\u0131",
        "",
        ("Çal\u0131şma alan\u0131: Tenant", f"Gerekçe: {REASON}"),
        "\u0130stenen bilgileri düzeltip santrali yeniden onaya gönderin.",
        "Bilgileri düzelt",
    ),
    ("suspended", "en"): (
        "Kayseri solar park is suspended",
        "Forecasts and forecast emails for the plant are stopped.",
        ("Workspace: Tenant", f"Reason: {REASON}"),
        "",
        "Open plant",
    ),
    ("suspended", "tr"): (
        "Kayseri solar park ask\u0131ya al\u0131nd\u0131",
        "Santralin tahminleri ve tahmin e-postalar\u0131 durduruldu.",
        ("Çal\u0131şma alan\u0131: Tenant", f"Gerekçe: {REASON}"),
        "",
        "Santrali aç",
    ),
}


def assert_in_order(html: str, parts: Sequence[str]) -> None:
    position = 0
    for part in parts:
        found = html.find(part, position)
        assert found >= 0, part
        position = found + len(part)


@pytest.mark.parametrize(("decision", "language"), sorted(DECISION_TEXT))
def test_a_decision_mail_lists_the_plant_its_workspace_and_the_plant_time_in_both_parts(
    recorder: type[Recorder], decision: str, language: str
) -> None:
    approved, trigger, _action = TRIGGERS[decision]
    system = plant_system(language=language, approved=approved)
    trigger(system)
    assert deliver_mail(after_the_quiet()) == 1

    (message,) = recorder.sent
    heading, sentence, lines, next_step, label = DECISION_TEXT[(decision, language)]
    path = {
        "approved": "settings/?view=reminders",
        "rejected": "settings/?view=configuration",
        "suspended": "forecast/",
    }[decision]
    link = f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/{path}"
    parts = [
        heading,
        *([sentence] if sentence else []),
        "\n".join(lines),
        *([next_step] if next_step else []),
    ]
    assert message.body == "\n\n".join(["Pyracast", *parts, f"{label}: {link}"])
    html = str(cast(EmailMultiAlternatives, message).alternatives[0][0])
    approval_link = (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/forecast/?from=approval"
    )
    expected_h1 = (
        f'<a href="{approval_link}" style="color:#172b36;text-decoration:underline;">'
        f"{escape(heading)}</a>"
        if decision == "approved"
        else escape(heading)
    )
    assert re.findall(r"<h1[^>]*>(.*?)</h1>", html) == [expected_h1]
    shown = [escape(line).replace(": ", ":</strong> ", 1) for line in lines]
    assert_in_order(
        html,
        [
            f">{expected_h1}</h1>",
            *([escape(sentence)] if sentence else []),
            *shown,
            *([escape(next_step)] if next_step else []),
            escape(label),
        ],
    )


def test_a_decision_mail_carries_no_list_header_and_links_the_plant_once_as_text(
    recorder: type[Recorder],
) -> None:
    system = plant_system()
    approve(system)
    assert deliver_mail(after_the_quiet()) == 1

    (message,) = recorder.sent
    wire = message.message()
    assert [name for name in ABSENT_HEADERS if wire[name] is not None] == []
    html = str(cast(EmailMultiAlternatives, message).alternatives[0][0])
    approval_link = (
        f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/forecast/?from=approval"
    )
    target = f"{ORIGIN}/app/w/{system.tenant.pk}/plants/{system.region.pk}/settings/?view=reminders"
    assert links(html) == [approval_link, target]
    assert 'class="mail-button"' not in html


def test_the_role_mails_say_which_role_each_person_now_has(recorder: type[Recorder]) -> None:
    tenant, platform, former, chosen = role_system()
    reassign_workspace_admin(platform, tenant.pk, chosen.pk, expected_admin_id=former.pk)
    assert deliver_mail() == 2

    messages = {message.to[0]: message for message in recorder.sent}
    assert messages["chosen@example.com"].body == "\n\n".join(
        [
            "Pyracast",
            "You are now the workspace administrator of Role workspace",
            "Pyracast made you the workspace administrator and withdrew the pending invitations. "
            "Check the members and invite again where needed.",
            f"Open members: {ORIGIN}/app/w/{tenant.pk}/members/",
        ]
    )
    assert messages["former@example.com"].body == "\n\n".join(
        [
            "Pyracast",
            "Art\u0131k Role workspace çal\u0131şma alan\u0131n\u0131n yöneticisi değilsiniz",
            "Pyracast çal\u0131şma alan\u0131 yöneticisi rolünü başka bir üyeye devretti. "
            "Art\u0131k çal\u0131şma alan\u0131nda üyesiniz.",
            f"Çal\u0131şma alan\u0131n\u0131 aç: {ORIGIN}/app/w/{tenant.pk}/",
        ]
    )


def test_demoted_administrator_does_not_receive_review_mail(recorder: type[Recorder]) -> None:
    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    chosen = addressed(User.objects.create_user(username="new"), "new@example.com")
    Membership.objects.create(tenant=system.tenant, user=chosen, role=WorkspaceRole.VIEWER)
    assert reassign_workspace_admin(
        system.admin, system.tenant.pk, chosen.pk, expected_admin_id=system.member.pk
    )
    assert deliver_mail() == 2
    assert {m.extra_headers["X-Pyracast-Mail"] for m in recorder.sent} == {
        "workspace_admin_released",
        "workspace_admin_assigned",
    }
    notice = OutboundMail.objects.get(kind="plant_rejected")
    assert (notice.status, notice.last_error, notice.transmit_started_at) == (
        "skipped",
        "recipient_unavailable",
        None,
    )


@pytest.mark.parametrize("change", ["unverified", "reused"])
def test_notice_requires_original_verified_active_administrator(
    recorder: type[Recorder], change: str
) -> None:
    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    EmailAddress.objects.filter(user=system.member).update(verified=False)
    if change == "reused":
        User.objects.filter(pk=system.member.pk).update(email="other@example.com")
        Membership.objects.filter(user=system.member).delete()
        replacement = addressed(User.objects.create_user(username="other"), ADMIN_ADDRESS)
        Membership.objects.create(tenant=system.tenant, user=replacement, role=WorkspaceRole.ADMIN)
    assert deliver_mail() == 0
    assert recorder.sent == []
    notice = OutboundMail.objects.get()
    assert (notice.recipient_user_id, notice.recipient, notice.status, notice.last_error) == (
        system.member.pk,
        ADMIN_ADDRESS,
        "skipped",
        "recipient_unavailable",
    )


@pytest.mark.parametrize("change", ["resubmit", "later", "restore", "scope"])
def test_superseded_review_decision_is_suppressed_and_rename_renders_current_name(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from pyracast.plants.approval import resubmit_region
    from pyracast.trash import restore_region, trash_region

    now = timezone.now()
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = plant_system()
    region = system.region
    if change == "scope":
        region = another_workspace("Bare", "bare@example.com")
    assert reject(system, region)
    original = OutboundMail.objects.get()
    if change == "scope":
        Plant.objects.create(region=region, name="New scope")
    elif change == "restore":
        trash_region(Member(system.member), region.tenant_id, region.pk)
        restore_region(Member(system.member), region.tenant_id, region.pk)
    else:
        assert resubmit_region(
            Member(system.member), region.tenant_id, region.pk, expected_revision=region.revision
        )
        if change == "later":
            assert reject(system, region, "Another reason")
            Plant.objects.filter(region=region).update(name="New name")
            Tenant.objects.filter(pk=region.tenant_id).update(name="Current workspace")
    assert deliver_mail(now) == int(change == "later")
    original.refresh_from_db()
    assert (original.status, original.last_error) == ("skipped", "subject_unavailable")
    if change == "later":
        (message,) = recorder.sent
        assert "New name" in message.subject
        assert "Current workspace" in message.body
        assert "Another reason" in message.body
        assert REASON not in message.body
    else:
        assert recorder.sent == []


@pytest.mark.parametrize("outcome", ["before", "sent", "failed", "uncertain"])
def test_review_mail_cancels_on_bin_and_preserves_late_outcomes_across_marker(
    monkeypatch: pytest.MonkeyPatch, recorder: type[Recorder], outcome: str
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from pyracast.mail.errors import DeliveryUncertainError, NotSentError
    from pyracast.trash import restore_region, trash_region

    system = plant_system()
    assert reject(system, system.region)
    reached, resume = Event(), Event()

    def pause(_backend: Recorder, messages: Sequence[EmailMessage] | None = None) -> int:
        reached.set()
        assert resume.wait(timeout=20)
        if messages is None:
            return 1
        if outcome == "failed":
            raise NotSentError()
        if outcome == "uncertain":
            raise DeliveryUncertainError()
        recorder.sent.extend(messages)
        return 1

    def dispatch() -> int:
        try:
            return deliver_mail()
        finally:
            connections.close_all()

    monkeypatch.setattr(recorder, "open" if outcome == "before" else "send_messages", pause)
    with ThreadPoolExecutor(1) as pool:
        sending = pool.submit(dispatch)
        try:
            assert reached.wait(timeout=20)
            notice = OutboundMail.objects.get()
            token = notice.lease_token
            assert token is not None
            assert (notice.transmit_started_at is None) == (outcome == "before")
            trash_region(Member(system.member), system.tenant.pk, system.region.pk)
            notice.refresh_from_db()
            assert (notice.status, notice.lease_token) == (
                ("skipped", None) if outcome == "before" else ("uncertain", token)
            )
            restore_region(Member(system.member), system.tenant.pk, system.region.pk)
        finally:
            resume.set()
    assert sending.result() == int(outcome == "sent")
    notice.refresh_from_db()
    assert notice.status == ("skipped" if outcome == "before" else outcome)
    assert deliver_mail() == 0
    assert len(recorder.sent) == int(outcome == "sent")


@pytest.mark.parametrize("change", ["address", "workspace", "status", "revision", "kind", "erased"])
def test_review_mail_requires_the_bound_scope_current_revision_and_address(
    change: str, recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    mail = OutboundMail.objects.get()
    if change == "address":
        User.objects.filter(pk=system.member.pk).update(email="new@example.com")
    elif change == "workspace":
        OutboundMail.objects.update(tenant_id=Tenant.objects.create(name="Other").pk)
    elif change == "status":
        Region.objects.filter(pk=system.region.pk).update(status="pending")
    elif change == "revision":
        Region.objects.filter(pk=system.region.pk).update(revision=system.region.revision + 1)
    elif change == "kind":
        OutboundMail.objects.update(kind="plant_approved")
    else:
        monkeypatch.setattr(
            recorder, "open", lambda _backend: OutboundMail.objects.filter(pk=mail.pk).delete()
        )
    assert deliver_mail() == 0
    assert recorder.sent == []
    if change == "erased":
        assert not OutboundMail.objects.exists()
    else:
        mail.refresh_from_db()
        assert mail.status == "skipped"
        assert mail.last_error == (
            "recipient_unavailable" if change == "address" else "subject_unavailable"
        )


def approvable_plant(system: System, tenant: Tenant, name: str, latitude: float) -> Region:
    region = submit_region(
        Member(system.member), tenant.pk, name=name, latitude=latitude, longitude=30
    )
    plant = Plant.objects.create(region=region, name=name)
    PlantSubmission.objects.create(
        production_start=plant_today(), plant=plant, submitted_by=system.member
    )
    return region


def approve_each(system: System, regions: Sequence[Region]) -> None:
    for region in regions:
        assert approve_region(system.admin, region.pk, timezone.now(), verified_market_code=False)


def test_plants_approved_in_a_row_are_told_in_one_mail(recorder: type[Recorder]) -> None:
    system = plant_system()
    other = Tenant.objects.create(name="Second workspace")
    Membership.objects.create(tenant=other, user=system.member, role=WorkspaceRole.ADMIN)
    left = Tenant.objects.create(name="Left workspace")
    membership = Membership.objects.create(
        tenant=left, user=system.member, role=WorkspaceRole.ADMIN
    )
    colleague = Tenant.objects.create(name="Colleague workspace")
    theirs = addressed(User.objects.create_user(username="theirs"), "theirs@example.com")
    Membership.objects.create(tenant=colleague, user=theirs, role=WorkspaceRole.ADMIN)
    regions = [
        system.region,
        approvable_plant(system, system.tenant, "Konya field", 38),
        approvable_plant(system, other, "Izmir roof", 39),
        approvable_plant(system, left, "Adana field", 37),
    ]
    elsewhere = approvable_plant(replace(system, member=theirs), colleague, "Van field", 36)
    approve_each(system, [*regions, elsewhere])
    membership.delete()

    assert deliver_mail() == 0
    assert deliver_mail(after_the_quiet()) == 2

    bodies = {message.to[0]: (message.subject, str(message.body)) for message in recorder.sent}
    assert len(recorder.sent) == 2
    subject, body = bodies[ADMIN_ADDRESS]
    assert subject == "3 plants are approved"
    for name in ("Kayseri solar park", "Konya field", "Izmir roof"):
        assert name in body
    assert "Adana" not in body
    assert "Van field" not in body
    assert bodies["theirs@example.com"][0] == "Van field is approved"
    assert sorted(OutboundMail.objects.values_list("recipient", "status", "last_error")) == sorted(
        [(ADMIN_ADDRESS, "sent", "")] * 3
        + [(ADMIN_ADDRESS, "skipped", "recipient_unavailable"), ("theirs@example.com", "sent", "")]
    )


def test_approvals_that_keep_coming_leave_within_an_hour_of_the_first(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    system = plant_system()
    later = [
        approvable_plant(system, system.tenant, f"Field {step}", 37 + step / 4)
        for step in range(1, 7)
    ]
    start = timezone.now()
    for step, region in enumerate([system.region, *later]):
        monkeypatch.setattr(timezone, "now", lambda step=step: start + timedelta(minutes=9 * step))
        approve_each(system, [region])

    assert deliver_mail(start + timedelta(minutes=59)) == 0
    assert deliver_mail(start + timedelta(minutes=60)) == 1
    assert [message.subject for message in recorder.sent] == ["7 plants are approved"]


def test_approvals_that_share_a_message_share_its_outcome(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    system = plant_system()
    approve_each(
        system, [system.region, approvable_plant(system, system.tenant, "Konya field", 38)]
    )
    send = Recorder.send_messages

    def unreachable(backend: Recorder, email_messages: Sequence[EmailMessage] | None) -> int:
        raise NotSentError("relay refused the connection")

    monkeypatch.setattr(Recorder, "send_messages", unreachable)
    assert deliver_mail(after_the_quiet()) == 0
    assert list(OutboundMail.objects.values_list("status", "attempts")) == [("retry", 1)] * 2

    monkeypatch.setattr(Recorder, "send_messages", send)
    assert deliver_mail(after_the_quiet() + timedelta(hours=1)) == 1
    assert len(recorder.sent) == 1
    assert list(OutboundMail.objects.values_list("status", "attempts")) == [("sent", 2)] * 2


def test_one_mail_for_plants_that_ask_nothing_says_the_forecast_email_is_on(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(event_messages, "plant_forecast_reasons", lambda plant: ())
    system = plant_system()
    approve_each(
        system, [system.region, approvable_plant(system, system.tenant, "Konya field", 38)]
    )
    ReminderSchedule.objects.all().delete()
    for plant in Plant.objects.all():
        mail_to(plant)

    assert deliver_mail(after_the_quiet()) == 1

    (message,) = recorder.sent
    assert "The forecast email is switched on for each plant." in message.body
    assert message.body.endswith(f"Open workspace: {ORIGIN}/app/w/{system.tenant.pk}/")


def test_a_retry_that_waits_its_turn_is_not_drawn_into_a_newer_approval(
    recorder: type[Recorder],
) -> None:
    system = plant_system()
    approve_each(system, [system.region])
    OutboundMail.objects.update(
        status="retry", attempts=3, available_at=timezone.now() + timedelta(hours=2)
    )
    approve_each(system, [approvable_plant(system, system.tenant, "Konya field", 38)])

    assert deliver_mail(after_the_quiet()) == 1

    assert [message.subject for message in recorder.sent] == ["Konya field is approved"]
    assert list(OutboundMail.objects.order_by("pk").values_list("status", "attempts")) == [
        ("retry", 3),
        ("sent", 1),
    ]


def test_an_approval_mail_another_worker_has_claimed_still_travels_in_the_one_message(
    recorder: type[Recorder],
) -> None:
    system = plant_system()
    approve_each(
        system, [system.region, approvable_plant(system, system.tenant, "Konya field", 38)]
    )
    due = after_the_quiet()
    first, second = OutboundMail.objects.order_by("pk").values_list("pk", flat=True)
    assert outbox._claim(second, due) is not None

    assert send_outbound_mail(first, due)

    assert [message.subject for message in recorder.sent] == ["2 plants are approved"]
    assert list(OutboundMail.objects.values_list("status", "attempts")) == [("sent", 1)] * 2


def test_approval_notice_requires_the_approved_revision_at_transmission(
    recorder: type[Recorder],
) -> None:
    system = plant_system()
    assert approve(system)
    Region.objects.filter(pk=system.region.pk).update(approved_revision=system.region.revision + 1)
    assert deliver_mail(after_the_quiet()) == 0
    assert recorder.sent == []
    assert OutboundMail.objects.values_list("status", "last_error").get() == (
        "skipped",
        "subject_unavailable",
    )


@pytest.mark.parametrize("missing", ["tenant_id", "audit_event_id", "recipient_user_id"])
def test_composition_refuses_a_notice_without_its_complete_authority(missing: str) -> None:
    from pyracast.notifications.event_messages import compose_event_mail

    system = plant_system()
    decide(system, ReviewDecision.REJECT)
    notice = OutboundMail.objects.get()
    setattr(notice, missing, None)
    assert compose_event_mail(notice) == (
        "recipient_unavailable" if missing == "recipient_user_id" else "subject_unavailable"
    )


ASSIGNED, RELEASED = "workspace_admin_assigned", "workspace_admin_released"


def move_role(platform: User, tenant: Tenant, *administrators: User) -> None:
    """Hands the role from the first person to each next one."""
    for current, following in pairwise(administrators):
        assert reassign_workspace_admin(
            platform, tenant.pk, following.pk, expected_admin_id=current.pk
        )


def role_mails(recorder: type[Recorder]) -> list[tuple[str, str]]:
    return [(mail.to[0], mail.extra_headers["X-Pyracast-Mail"]) for mail in recorder.sent]


def join(tenant: Tenant, inviter: User, person: User, role: WorkspaceRole) -> None:
    token = f"join-{person.pk}"
    WorkspaceInvitation.objects.create(
        tenant=tenant,
        email=person.email,
        role=role,
        created_by=inviter,
        token_hash=invitation_digest(token),
        expires_at=timezone.now() + timedelta(days=1),
    )
    accept_workspace_invitation(person, token)


def fail_sends(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def refuse(self: Recorder, messages: object) -> int:
        raise error

    monkeypatch.setattr(Recorder, "send_messages", refuse)


def test_a_role_mail_overtaken_by_a_third_administrator_is_not_sent(
    recorder: type[Recorder],
) -> None:
    tenant, platform, former, chosen = role_system()
    third = addressed(User.objects.create_user(username="third"), "third@example.com")
    Membership.objects.create(tenant=tenant, user=third)
    move_role(platform, tenant, former, chosen, third)

    deliver_mail()

    assert sorted(role_mails(recorder)) == [(former.email, RELEASED), (third.email, ASSIGNED)]
    assert (
        OutboundMail.objects.filter(
            status="skipped", last_error="subject_unavailable", recipient=chosen.email
        ).count()
        == 2
    )


def test_nobody_hears_of_a_role_change_undone_while_the_mail_server_was_down(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, platform, former, chosen = role_system()
    now = timezone.now()
    move_role(platform, tenant, former, chosen)
    fail_sends(monkeypatch, NotSentError("connection refused"))
    deliver_mail(now + timedelta(seconds=1))
    assert set(OutboundMail.objects.values_list("status", flat=True)) == {"retry"}
    OutboundMail.objects.update(attempts=MAIL.max_attempts - 1)
    move_role(platform, tenant, chosen, former)

    deliver_mail(now + timedelta(days=1))

    assert recorder.sent == []
    assert set(OutboundMail.objects.values_list("status", "last_error")) == {
        ("skipped", "subject_unavailable")
    }


def test_a_role_change_undone_while_the_worker_connects_is_not_told(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    connections: list[Recorder] = []

    def undo_while_connecting(self: Recorder) -> None:
        connections.append(self)
        move_role(platform, tenant, chosen, former)

    monkeypatch.setattr(Recorder, "open", undo_while_connecting)

    assert deliver_mail() == 0
    assert deliver_mail() == 0

    assert len(connections) == 1
    assert set(OutboundMail.objects.values_list("status", "last_error")) == {
        ("skipped", "subject_unavailable")
    }


@pytest.mark.parametrize("uncertain", [False, True])
def test_a_role_change_undone_after_its_mail_left_is_told(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch, uncertain: bool
) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    with monkeypatch.context() as unanswered:
        if uncertain:
            fail_sends(unanswered, DeliveryUncertainError("no answer"))
        deliver_mail()
    recorder.sent.clear()
    move_role(platform, tenant, chosen, former)

    deliver_mail()

    assert sorted(role_mails(recorder)) == [(chosen.email, RELEASED), (former.email, ASSIGNED)]


def test_a_role_already_told_is_not_told_again_after_an_unsent_detour(
    recorder: type[Recorder],
) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    deliver_mail()
    recorder.sent.clear()
    move_role(platform, tenant, chosen, former, chosen)

    deliver_mail()

    assert recorder.sent == []


def test_a_role_changed_three_times_before_sending_is_told_once(recorder: type[Recorder]) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen, former, chosen)

    deliver_mail()

    assert sorted(role_mails(recorder)) == [(chosen.email, ASSIGNED), (former.email, RELEASED)]


@pytest.mark.parametrize("came_back", [False, True])
def test_a_removed_members_role_mail_ends_without_a_connection(
    recorder: type[Recorder], monkeypatch: pytest.MonkeyPatch, came_back: bool
) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    remove_workspace_member(Member(chosen), tenant.pk, former.pk)
    if came_back:
        join(tenant, chosen, former, WorkspaceRole.VIEWER)
    connections: list[Recorder] = []
    monkeypatch.setattr(Recorder, "open", lambda backend: connections.append(backend))

    deliver_mail()

    assert role_mails(recorder) == [(chosen.email, ASSIGNED)]
    assert len(connections) == 1
    released = OutboundMail.objects.get(kind=RELEASED)
    assert (released.status, released.last_error) == ("skipped", "subject_unavailable")


def test_a_member_who_came_back_and_became_administrator_is_told(
    recorder: type[Recorder],
) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    remove_workspace_member(Member(chosen), tenant.pk, former.pk)
    join(tenant, chosen, former, WorkspaceRole.VIEWER)
    move_role(platform, tenant, chosen, former)

    deliver_mail()

    assert role_mails(recorder) == [(former.email, ASSIGNED)]


def test_an_administrator_by_invitation_is_told_when_the_role_moves_on(
    recorder: type[Recorder],
) -> None:
    platform = User.objects.create_user(username="platform", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name="Unadministered")
    invited = addressed(User.objects.create_user(username="invited"), "invited@example.com")
    chosen = addressed(User.objects.create_user(username="chosen"), "chosen@example.com")
    Membership.objects.create(tenant=tenant, user=chosen)
    join(tenant, platform, invited, WorkspaceRole.ADMIN)
    move_role(platform, tenant, invited, chosen)

    deliver_mail()

    assert sorted(role_mails(recorder)) == [(chosen.email, ASSIGNED), (invited.email, RELEASED)]


def test_a_role_change_in_another_workspace_overtakes_no_role_mail(
    recorder: type[Recorder],
) -> None:
    tenant, platform, former, chosen = role_system()
    other = Tenant.objects.create(name="Other workspace")
    Membership.objects.create(tenant=other, user=chosen, role=WorkspaceRole.ADMIN)
    Membership.objects.create(tenant=other, user=former)
    move_role(platform, tenant, former, chosen)
    move_role(platform, other, chosen, former)

    deliver_mail()

    told = {
        (mail.to[0], mail.extra_headers["X-Pyracast-Mail"], f"/w/{tenant.pk}/" in str(mail.body))
        for mail in recorder.sent
    }
    assert told == {
        (chosen.email, ASSIGNED, True),
        (former.email, RELEASED, True),
        (former.email, ASSIGNED, False),
        (chosen.email, RELEASED, False),
    }


def test_a_role_mail_of_a_deleted_workspace_is_not_sent(recorder: type[Recorder]) -> None:
    tenant, platform, former, chosen = role_system()
    move_role(platform, tenant, former, chosen)
    WorkspaceAdminChange.objects.filter(tenant=tenant).delete()
    tenant.delete()

    assert deliver_mail() == 0

    assert set(OutboundMail.objects.values_list("status", "last_error")) == {
        ("skipped", "subject_unavailable")
    }
