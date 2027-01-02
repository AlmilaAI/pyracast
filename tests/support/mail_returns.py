from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.utils import timezone

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.invitations import accept_workspace_invitation, invitation_digest
from pyracast.accounts.models import (
    OPEN_MAIL,
    OutboundMail,
    OutboundMailKind,
    WorkspaceInvitation,
    WorkspaceRole,
)
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail_returns import record_return
from pyracast.notifications.models import (
    NotificationDelivery,
    ReminderSchedule,
    ReturnKind,
    UnreachableAddress,
    UnreachableState,
)
from pyracast.notifications.outbox import send_outbound_mail
from pyracast.plants.capacity import local_day
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import set_review_status
from tests.support.domain import NOW, System, make_system
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, queue_forecast_slot
from tests.support.workspaces import signed_in

ADMINISTRATOR = "administrator@firm.example"


def mailed_system(label: str = "") -> System:
    """An approved plant whose administrator receives our mails."""
    system = make_system(approved=True, label=label)
    system.member.email = f"{label}{ADMINISTRATOR}"
    system.member.save(update_fields=["email"])
    EmailAddress.objects.create(
        user=system.member, email=system.member.email, primary=True, verified=True
    )
    return system


def another_plant(system: System, name: str = "Another") -> System:
    longitude = 29 + Region.objects.filter(tenant=system.tenant).count()
    region = submit_region(
        Member(system.member), system.tenant.pk, name=name, latitude=41, longitude=longitude
    )
    set_review_status(region, RegionStatus.APPROVED, now=NOW)
    region.refresh_from_db()
    return replace(system, region=region)


def envelope(message: EmailMessage) -> set[str]:
    return {*message.to, *message.cc, *message.bcc}


def leave(delivery: NotificationDelivery) -> set[str]:
    """Sends the forecast email; the addresses it went to."""
    delivery.refresh_from_db()
    with replying(lambda _: None) as sent:
        assert process_notification(delivery.pk, delivery.available_at)
    (message,) = sent
    return envelope(message)


def sent_on_day(schedule: ReminderSchedule, day: int) -> NotificationDelivery:
    delivery = queue_forecast_slot(schedule, day)
    leave(delivery)
    return delivery


def came_back(
    operator: User,
    delivery: NotificationDelivery,
    address: str,
    kind: ReturnKind = ReturnKind.GONE,
    *,
    after: timedelta = timedelta(hours=1),
) -> datetime:
    """Records the return an hour after the email left; the moment of the record."""
    now = delivery.scheduled_for + after
    record_return(
        Platform(operator),
        delivery.pk,
        address,
        kind=kind,
        returned_on=local_day(now, delivery.schedule.region.timezone),
        now=now,
    )
    return now


def paused(system: System, address: str) -> UnreachableAddress:
    """As after two days of returns, without the emails they belong to."""
    today = local_day(SLOT, system.region.timezone)
    return UnreachableAddress.objects.create(
        tenant=system.tenant,
        address=address,
        key=address,
        state=UnreachableState.PAUSED,
        returned_on=today,
        first_gone_on=today - timedelta(days=2),
        last_gone_on=today - timedelta(days=1),
        opened_at=NOW,
    )


def accepted(system: System, address: str, role: WorkspaceRole) -> User:
    """Accepts an invitation with an account that verified the address before."""
    user = User.objects.create(username=address, email=address)
    EmailAddress.objects.create(user=user, email=address, verified=True, primary=True)
    token = f"{address} {role}"
    WorkspaceInvitation.objects.create(
        tenant=system.tenant,
        email=address,
        role=role,
        token_hash=invitation_digest(token),
        created_by=system.admin,
        expires_at=timezone.now() + timedelta(days=1),
    )
    accept_workspace_invitation(user, token)
    return user


def entry_of(address: str) -> UnreachableAddress:
    return UnreachableAddress.objects.get(key=address, closed_at=None)


def cards(system: System, reader: User | None = None) -> list[dict[str, Any]]:
    path = f"/api/tenants/{system.tenant.pk}/unreachable-addresses/"
    response = signed_in(reader or system.member).get(path)
    assert response.status_code == 200
    found: list[dict[str, Any]] = response.json()["addresses"]
    return found


def decide_over_http(
    system: System, entry_id: int, decision: str, reader: User | None = None
) -> Any:
    return signed_in(reader or system.member).post(
        f"/api/tenants/{system.tenant.pk}/unreachable-addresses/{entry_id}/",
        {"decision": decision},
        content_type="application/json",
    )


def waiting_notice() -> OutboundMail | None:
    return OutboundMail.objects.filter(
        kind=OutboundMailKind.ADDRESS_UNREACHABLE, status__in=OPEN_MAIL
    ).first()


def told() -> EmailMessage:
    """Sends the administrator's waiting mail at its time."""
    notice = waiting_notice()
    assert notice is not None
    with replying(lambda _: None) as sent:
        assert send_outbound_mail(notice.pk, notice.available_at)
    return sent[0]
