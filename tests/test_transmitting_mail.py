import importlib
import io
import json
import uuid
from datetime import datetime, timedelta

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.background.deadlines import MAIL_EXCHANGE
from pyracast.notifications.cancellation import cancel_open_deliveries
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryError
from tests.support.notifications import ready

pytestmark = pytest.mark.django_db(transaction=True)
NOW = datetime.fromisoformat("2026-12-09T06:00:00+00:00")
SECOND = timedelta(seconds=1)
MARKED = NOW - timedelta(minutes=1)


def transmitting_mail(now: datetime) -> int:
    module = importlib.import_module("pyracast.notifications.transmitting")
    return int(module.transmitting_mail(now))


def lease(status: str, ends: datetime | None, marker: datetime | None) -> dict[str, object]:
    return {
        "status": status,
        "lease_token": None if ends is None else uuid.uuid4(),
        "lease_expires_at": ends,
        "transmit_started_at": marker,
    }


def reminder(fields: dict[str, object]) -> None:
    prepared: dict[str, object] = {"prepared_message": {}} if fields["transmit_started_at"] else {}
    NotificationDelivery.objects.filter(pk=ready().pk).update(**fields, **prepared)


def outbound_mail(fields: dict[str, object]) -> None:
    OutboundMail.objects.create(
        kind=OutboundMailKind.PASSWORD_CHANGED,
        recipient="member@example.com",
        language="en",
        created_at=NOW - timedelta(hours=1),
        available_at=NOW - timedelta(hours=1),
        expires_at=NOW + timedelta(days=1),
        **fields,
    )


TABLES = {"reminder": reminder, "outbound_mail": outbound_mail}


@pytest.mark.parametrize("table", sorted(TABLES))
@pytest.mark.parametrize(
    ("fields", "counted"),
    [
        (lease("sending", NOW + SECOND, None), 1),
        (lease("sending", NOW + SECOND, MARKED), 1),
        (lease("sending", NOW - MAIL_EXCHANGE + SECOND, None), 1),
        (lease("sending", NOW - MAIL_EXCHANGE + SECOND, MARKED), 1),
        (lease("uncertain", NOW + SECOND, MARKED), 1),
        (lease("sending", NOW - MAIL_EXCHANGE - SECOND, MARKED), 0),
        (lease("uncertain", NOW - MAIL_EXCHANGE - SECOND, MARKED), 0),
        (lease("sent", None, MARKED), 0),
        (lease("retry", None, None), 0),
        (lease("uncertain", None, MARKED), 0),
    ],
)
def test_a_mail_counts_as_transmitting_while_its_sender_may_still_finish_the_exchange(
    table: str, fields: dict[str, object], counted: int
) -> None:
    TABLES[table](fields)

    assert transmitting_mail(NOW) == counted


def test_a_reminder_the_trash_made_uncertain_mid_exchange_still_counts() -> None:
    reminder(lease("sending", NOW + SECOND, MARKED))
    with transaction.atomic():
        cancel_open_deliveries(
            NotificationDelivery.objects.all(), NotificationDeliveryError.DEFINITION_TRASHED, NOW
        )

    assert NotificationDelivery.objects.get().status == "uncertain"
    assert transmitting_mail(NOW) == 1


def test_the_command_prints_the_count_and_changes_no_row() -> None:
    reminder(lease("sending", timezone.now() + timedelta(minutes=1), None))
    outbound_mail(lease("retry", None, None))
    before = (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )
    printed = io.StringIO()

    call_command("transmitting_mail", stdout=printed)

    assert json.loads(printed.getvalue()) == {"transmitting": 1}
    assert before == (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )
