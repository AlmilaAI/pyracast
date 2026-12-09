import io
import json
import uuid
from datetime import datetime, timedelta

import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from pyracast.accounts.models import OutboundMail, OutboundMailKind
from pyracast.background.deadlines import ACTORS, MAIL_EXCHANGE
from pyracast.notifications.cancellation import cancel_open_deliveries
from pyracast.notifications.models import NotificationDelivery, NotificationDeliveryError
from tests.support.notifications import ready

pytestmark = pytest.mark.django_db(transaction=True)
NOW = datetime.fromisoformat("2026-12-09T06:00:00+00:00")
SECOND = timedelta(seconds=1)
MARKED = NOW - timedelta(minutes=1)
LONG_AGO = NOW - MAIL_EXCHANGE - SECOND
MARKED_LONG_AGO = LONG_AGO - timedelta(minutes=1)


def printed_at(now: datetime, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    monkeypatch.setattr(timezone, "now", lambda: now)
    printed = io.StringIO()
    call_command("transmitting_mail", stdout=printed)
    answer: dict[str, object] = json.loads(printed.getvalue())
    return answer


def lease(status: str, ends: datetime | None, marker: datetime | None) -> dict[str, object]:
    return {
        "status": status,
        "lease_token": None if ends is None else uuid.uuid4(),
        "lease_expires_at": ends,
        "transmit_started_at": marker,
    }


def claimed(actor: str, ago: timedelta) -> datetime:
    """The end of a lease taken this long ago."""
    return NOW - ago + ACTORS[actor].lease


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
ACTOR = {"reminder": "send_forecast_reminder", "outbound_mail": "send_outbound_mail"}


@pytest.mark.parametrize("table", sorted(TABLES))
@pytest.mark.parametrize(
    ("fields", "counted"),
    [
        (lease("sending", NOW + SECOND, None), 1),
        (lease("sending", NOW + SECOND, MARKED), 1),
        (lease("sending", LONG_AGO, MARKED_LONG_AGO), 1),
        (lease("sending", NOW, None), 0),
        (lease("sending", NOW - MAIL_EXCHANGE + SECOND, None), 0),
        (lease("uncertain", NOW + SECOND, MARKED), 0),
        (lease("uncertain", LONG_AGO, MARKED_LONG_AGO), 0),
        (lease("sent", None, MARKED), 0),
        (lease("retry", None, None), 0),
        (lease("uncertain", None, MARKED), 0),
    ],
)
def test_a_mail_counts_while_it_is_marked_sending_or_its_sender_may_still_mark_it(
    table: str, fields: dict[str, object], counted: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    TABLES[table](fields)

    assert printed_at(NOW, monkeypatch)["transmitting"] == counted


def test_a_reminder_the_trash_made_uncertain_mid_exchange_no_longer_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reminder(lease("sending", NOW + SECOND, MARKED))
    with transaction.atomic():
        cancel_open_deliveries(
            NotificationDelivery.objects.all(), NotificationDeliveryError.DEFINITION_TRASHED, NOW
        )

    assert NotificationDelivery.objects.get().status == "uncertain"
    assert printed_at(NOW, monkeypatch)["transmitting"] == 0


@pytest.mark.parametrize(
    ("marked", "unmarked"), [("reminder", "outbound_mail"), ("outbound_mail", "reminder")]
)
def test_the_oldest_counted_marker_says_how_long_mail_has_been_in_flight(
    marked: str, unmarked: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    TABLES[marked](lease("sending", LONG_AGO, NOW - timedelta(minutes=20)))
    TABLES[unmarked](lease("sending", claimed(ACTOR[unmarked], timedelta(minutes=1)), None))

    assert printed_at(NOW, monkeypatch) == {"transmitting": 2, "oldest_seconds": 1200}


@pytest.mark.parametrize("table", sorted(TABLES))
def test_an_unmarked_mail_has_been_in_flight_since_its_claim(
    table: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    TABLES[table](lease("sending", claimed(ACTOR[table], timedelta(seconds=90)), None))

    assert printed_at(NOW, monkeypatch) == {"transmitting": 1, "oldest_seconds": 90}


def test_the_command_prints_the_count_and_changes_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    reminder(lease("sending", NOW + timedelta(minutes=1), None))
    outbound_mail(lease("retry", None, None))
    before = (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )

    assert printed_at(NOW, monkeypatch) == {"transmitting": 1, "oldest_seconds": 240}
    assert before == (
        list(NotificationDelivery.objects.order_by("pk").values()),
        list(OutboundMail.objects.order_by("pk").values()),
    )


def test_no_mail_in_flight_prints_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    outbound_mail(lease("sent", None, MARKED))

    assert printed_at(NOW, monkeypatch) == {"transmitting": 0, "oldest_seconds": 0}
