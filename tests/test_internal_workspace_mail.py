from datetime import timedelta

import pytest
from allauth.account.models import EmailAddress
from django.core import mail
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.mail_intents import enqueue_mail
from pyracast.accounts.models import Membership, OutboundMail, OutboundMailKind, Tenant
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.outbox import send_outbound_mail
from tests.support.api import verified_admin
from tests.support.notifications import SLOT, candidates, ready

pytestmark = pytest.mark.django_db(transaction=True)


def test_internal_workspace_mail_intersection_at_transmit_and_personal_security_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    delivery = ready(("outside@example.com", "operator@example.com"))
    _, operator = verified_admin()
    EmailAddress.objects.create(
        user=operator, email="operator@example.com", verified=True, primary=True
    )
    member = Membership.objects.get(role="admin")
    invitation = invite_workspace_member(
        Member(member.user), member.tenant_id, "invited@example.com"
    )
    intent = OutboundMail.objects.get(invitation=invitation)
    Tenant.objects.filter(pk=member.tenant_id).update(is_internal=True)
    enqueue_mail(
        OutboundMailKind.LOGIN_CODE,
        member.user.email,
        code="123456",
        now=SLOT,
        expires_at=SLOT + timedelta(minutes=5),
        language="en",
    )
    assert send_outbound_mail(OutboundMail.objects.get(kind=OutboundMailKind.LOGIN_CODE).pk, SLOT)
    assert mail.outbox[0].to == [member.user.email]
    assert not send_outbound_mail(intent.pk, SLOT)
    invitation.refresh_from_db()
    assert invitation.token_hash is None
    assert invitation.delivery_status == "failed"
    assert process_notification(delivery.pk, SLOT)
    assert len(mail.outbox) == 2
    assert mail.outbox[-1].recipients() == ["operator@example.com"]
    assert candidates(delivery) == ["operator@example.com"]
