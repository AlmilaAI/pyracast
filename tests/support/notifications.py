import re
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage as ParsedMessage
from email.parser import BytesParser
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.mail import EmailMessage
from django.db import connection, transaction
from django.test import Client, override_settings
from openpyxl import Workbook, load_workbook
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.calculation import calculate
from pyracast.connections.contracts import ProviderData
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastResult,
    ForecastSnapshot,
)
from pyracast.intervals import NormalizedInterval
from pyracast.notifications.models import (
    DeliveryRecipient,
    NotificationDelivery,
    RecipientRole,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
)
from pyracast.notifications.operations import AddressChoice, MemberChoice, configure_reminders
from pyracast.notifications.overview import reminder_overview
from pyracast.notifications.preparation import defer_for_morning_forecast, prepare_delivery
from pyracast.notifications.recipients import (
    effective_recipients,
    freeze_recipients,
    member_set_digest,
    recipient_key,
    workspace,
)
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.send_window import PREPARATION_GRACE
from pyracast.notifications.serializers import ReminderOutput
from tests.smtp_server import Script, loopback_smtp
from tests.support.auth_lifecycle import PASSWORD, mailed_code, submit
from tests.support.domain import NOW, ProviderSystem, System, make_system

SLOT = NOW + timedelta(days=1) - timedelta(hours=6, minutes=30)
SENDER = "Pyracast <reminders@example.com>"


def schedule_addresses(schedule: ReminderSchedule) -> list[str]:
    return list(
        ReminderRecipient.objects.filter(schedule=schedule)
        .order_by("pk")
        .values_list("address", flat=True)
    )


def ties(schedule: ReminderSchedule) -> dict[str, list[int]]:
    tied: dict[str, list[int]] = {}
    for key, membership_id in (
        ReminderRecipientTie.objects.filter(recipient__schedule=schedule)
        .order_by("recipient_id", "membership_id")
        .values_list("recipient__key", "membership_id")
    ):
        tied.setdefault(key, []).append(membership_id)
    return tied


def store(
    schedule: ReminderSchedule, stored: list[str], tied: dict[str, list[int]] | None = None
) -> None:
    ReminderRecipient.objects.filter(schedule=schedule).delete()
    for address in stored:
        row = ReminderRecipient.objects.create(
            schedule=schedule, address=address, key=recipient_key(address)
        )
        for membership_id in (tied or {}).get(row.key, []):
            ReminderRecipientTie.objects.create(recipient=row, membership_id=membership_id)


def moved(account: User, address: str) -> None:
    account.email = address
    account.save(update_fields=["email"])
    EmailAddress.objects.filter(user=account).update(email=address)


def chosen(schedule: ReminderSchedule, user: User, role: RecipientRole) -> ReminderMemberRole:
    return ReminderMemberRole.objects.create(
        schedule=schedule,
        membership=Membership.objects.get(tenant_id=schedule.region.tenant_id, user=user),
        role=role,
    )


def candidates(delivery: NotificationDelivery) -> list[str]:
    return list(
        DeliveryRecipient.objects.filter(delivery=delivery)
        .order_by("pk")
        .values_list("address", flat=True)
    )


def delivery_envelope(delivery: NotificationDelivery) -> list[tuple[int, str, str, bool]]:
    return list(delivery.recipient_rows.values_list("pk", "address", "role", "revoked"))


def queue_forecast_slot(schedule: ReminderSchedule, day: int) -> NotificationDelivery:
    scheduled_for = SLOT + timedelta(days=day)
    return NotificationDelivery.objects.get(
        pk__in=enqueue_due(scheduled_for), schedule=schedule, scheduled_for=scheduled_for
    )


def delivery_at(schedule: ReminderSchedule, at: datetime) -> NotificationDelivery:
    """An open regular delivery at any time, for the states one mail a day cannot stage."""
    revision = schedule.region.approved_revision
    assert revision is not None
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=at,
        available_at=at,
        preparation_deadline=at + PREPARATION_GRACE,
        language=schedule.language,
        region_revision=revision,
    )
    freeze_recipients(delivery, effective_recipients(schedule))
    return delivery


def revoked(delivery: NotificationDelivery) -> list[str]:
    return list(
        DeliveryRecipient.objects.filter(delivery=delivery, revoked=True)
        .order_by("pk")
        .values_list("key", flat=True)
    )


def freeze(delivery: NotificationDelivery, stored: list[str]) -> None:
    DeliveryRecipient.objects.filter(delivery=delivery).delete()
    DeliveryRecipient.objects.bulk_create(
        DeliveryRecipient(delivery=delivery, address=address, key=recipient_key(address))
        for address in stored
    )


def attached_workbook(message: EmailMessage) -> Workbook:
    assert len(message.attachments) == 1
    filename, content, mimetype = message.attachments[0]
    assert isinstance(filename, str)
    assert filename.endswith(".xlsx")
    assert mimetype == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert isinstance(content, bytes)
    return load_workbook(BytesIO(content), data_only=True)


def attached_sheet(message: EmailMessage) -> Worksheet:
    sheet = attached_workbook(message).active
    assert isinstance(sheet, Worksheet)
    return sheet


def configured(
    recipients: Sequence[str] = ("default@example.com",),
) -> tuple[System, ReminderSchedule]:
    system = make_system(approved=True)
    system.member.email = "default@example.com"
    system.member.save()
    schedule = configure_reminders(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        expected_member_set=member_set(system.tenant.pk),
        language="en",
        enabled=True,
        recipients=list(recipients),
        now=NOW,
    )
    return system, schedule


def saved(
    system: ProviderSystem, when: datetime = NOW, *, intervals: list[dict[str, Any]] | None = None
) -> ForecastSnapshot:
    job = CollectionJob.objects.create(
        binding=system.binding,
        scheduled_for=when - timedelta(minutes=1),
        target_date=when.date() + timedelta(days=1),
        available_at=when,
        status="succeeded",
    )
    snapshot = ForecastSnapshot.objects.create(
        job=job,
        binding=system.binding,
        raw_payload={},
        normalized_intervals=[
            {
                "start": (SLOT + timedelta(days=offset)).isoformat(),
                "end": (SLOT + timedelta(days=offset, minutes=30)).isoformat(),
                "power_kw": 0.3,
                "sunlight": "day",
            }
            for offset in (0, 1)
        ]
        if intervals is None
        else intervals,
        collected_at=when,
        available_at=when,
        source_kind="forecast",
    )
    cache_saved_days(snapshot, when)
    return snapshot


def cache_saved_days(snapshot: ForecastSnapshot, when: datetime = NOW) -> None:
    data = ProviderData(
        snapshot.raw_payload,
        NormalizedInterval.from_rows(snapshot.normalized_intervals),
        snapshot.issued_at,
        snapshot.collected_at,
        source_kind="forecast",
    )
    days = (
        SLOT.astimezone(ZoneInfo(snapshot.binding.timezone)).date() + timedelta(days=offset)
        for offset in (0, 1)
    )
    payloads = {day.isoformat(): calculate(snapshot.binding, day, data) for day in days}
    ForecastResult.objects.update_or_create(
        snapshot=snapshot,
        defaults={"payload": {}, "daily_payloads": payloads, "published_at": when},
    )


def ready(recipients: Sequence[str] = ("default@example.com",)) -> NotificationDelivery:
    _system, _ = configured(recipients)
    ids = enqueue_due(SLOT)
    assert len(ids) == 1
    return NotificationDelivery.objects.get(pk=ids[0])


def prepare_without_wait(delivery: NotificationDelivery, now: datetime) -> None:
    assert not defer_for_morning_forecast(delivery, now)
    prepare_delivery(delivery, now)


def member_set(tenant_id: int) -> str:
    """The member token an administrator's read of the workspace's reminders answers now, for a
    direct `configure_reminders` call that stands for a form opened just before it."""
    return member_set_digest(workspace(tenant_id))


def member_bound(client: Client, url: str, body: dict[str, Any]) -> dict[str, Any]:
    """`body` with the member token of a fresh read of the reminders `url`, as the form sends
    it after opening; a token already in `body` is kept."""
    if "expected_member_set" in body:
        return body
    token = client.get(url.removesuffix("preview/")).json().get("member_set")
    return body if token is None else body | {"expected_member_set": token}


def confirmed_put(client: Client, url: str, body: dict[str, Any]) -> Any:
    """The screen's save: the draft is previewed and saved with the preview's `disclosure`."""
    body = member_bound(client, url, body)
    if "disclosure" not in body:
        preview = client.post(f"{url}preview/", body, content_type="application/json")
        if preview.status_code == 200:
            body = body | {"disclosure": preview.json()["disclosure"]}
    return client.put(url, body, content_type="application/json")


def _member_bound(tenant_id: int, settings: dict[str, Any]) -> dict[str, Any]:
    return {"expected_member_set": member_set(tenant_id)} | settings


def disclosed(actor: User, tenant_id: int, region_id: int, **settings: Any) -> str:
    """The `disclosure` the preview of these settings answers."""
    with transaction.atomic():
        schedule = configure_reminders(
            Member(actor), tenant_id, region_id, preview=True, **_member_bound(tenant_id, settings)
        )
        digest = reminder_overview(schedule, settings["now"], administrator=True).disclosure
        transaction.set_rollback(True)
    assert digest is not None
    return digest


def confirmed_save(
    actor: User, tenant_id: int, region_id: int, **settings: Any
) -> ReminderSchedule:
    """`configure_reminders` with the `disclosure` its preview answers."""
    digest = disclosed(actor, tenant_id, region_id, **settings)
    return configure_reminders(
        Member(actor), tenant_id, region_id, disclosure=digest, **_member_bound(tenant_id, settings)
    )


def save_forecast_schedule(
    system: System,
    addresses: list[str],
    *,
    include: bool = False,
    hidden: bool = True,
    enabled: bool = True,
    address_roles: tuple[AddressChoice, ...] = (),
    member_roles: tuple[MemberChoice, ...] = (),
) -> ReminderSchedule:
    return confirmed_save(
        system.member,
        system.tenant.pk,
        system.region.pk,
        enabled=enabled,
        recipients=addresses,
        include_workspace_members=include,
        hide_recipients=hidden,
        language="en",
        now=NOW,
        address_roles=address_roles,
        member_roles=member_roles,
    )


def reminder_schedule_payload(
    schedule: ReminderSchedule, now: datetime, *, administrator: bool = True
) -> dict[str, Any]:
    return dict(ReminderOutput(reminder_overview(schedule, now, administrator=administrator)).data)


@contextmanager
def smtp_wire() -> Iterator[Script]:
    script = Script()
    with (
        loopback_smtp(script) as port,
        override_settings(
            DEFAULT_FROM_EMAIL=SENDER,
            MAILERS={
                "default": {
                    "BACKEND": "pyracast.mail.smtp.EmailBackend",
                    "OPTIONS": {"host": "127.0.0.1", "port": port, "use_tls": False, "timeout": 5},
                }
            },
        ),
    ):
        yield script


def parsed(raw: bytes) -> ParsedMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    assert isinstance(message, ParsedMessage)
    return message


def mailboxes(message: ParsedMessage, name: str) -> list[str]:
    """The addr-spec of every mailbox the standard library's parser reads in the header."""
    header = message[name]
    return [] if header is None else [address.addr_spec for address in header.addresses]


ABSENT_HEADERS = ("List-Unsubscribe", "List-Unsubscribe-Post", "List-Id", "Precedence", "Reply-To")


def links(html: str) -> list[str]:
    return re.findall(r'href="([^"]*)"', html)


LOCAL_MAIL = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}


def pending_address_change(user: User, address: str) -> Callable[[], None]:
    """Requests the change over HTTP; the returned call confirms it at the verification endpoint."""
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    client = Client(enforce_csrf_checks=True)
    with override_settings(MAILERS=LOCAL_MAIL):
        login = {"email": user.email, "password": PASSWORD}
        assert submit(client, "auth/login", login).status_code == 200
        assert submit(client, "auth/reauthenticate", {"password": PASSWORD}).status_code == 200
        assert submit(client, "account/email", {"email": address}).status_code == 200
        key = mailed_code()

    def confirm() -> None:
        assert submit(client, "auth/email/verify", {"key": key}).status_code == 200

    return confirm


@dataclass
class StatementHook:
    """Runs `action` once, after the first armed statement naming `table`, past `skip` of them."""

    table: str
    action: Callable[[], object]
    armed: bool = True
    skip: int = 0
    fired: bool = False


@contextmanager
def after_statement(hook: StatementHook) -> Iterator[StatementHook]:
    def run(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        result = execute(sql, *args)
        if hook.armed and not hook.fired and f'"{hook.table}"' in sql:
            if hook.skip:
                hook.skip -= 1
            else:
                hook.fired = True
                hook.action()
        return result

    with connection.execute_wrapper(run):
        yield hook
