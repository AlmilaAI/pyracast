from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.core.mail import EmailMessage
from django.db import DatabaseError

from pyracast.accounts.authorization import Member
from pyracast.background.failures import ItemsFailedError
from pyracast.incidents.models import (
    ContradictionResolution,
    OutageEffect,
    PartialLossContradiction,
)
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.notifications import preparation
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Row
from pyracast.plants.models import Plant
from tests.support.method_email import TODAY
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import enrol_capacity
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.updated_forecast_mail import MINUTE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

ISTANBUL = ZoneInfo("Europe/Istanbul")
TABLE = "incidents_partiallosscontradiction"
ISSUED = SLOT - 15 * MINUTE


def _at(clock: str) -> datetime:
    hour, minute = map(int, clock.split(":"))
    return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=ISTANBUL)


def _dispatch(m: Morning, first: datetime, last: datetime, step: timedelta = MINUTE) -> list[str]:
    left: list[str] = []
    while first <= last:
        m.at(first)
        try:
            due = enqueue_due(first)
        except ItemsFailedError, DatabaseError:
            due = []
        for pk in dict.fromkeys((*due, *pending_notification_ids(first))):
            try:
                sent = process_notification(pk, first)
            except DatabaseError:
                sent = False
            if sent:
                left.append(f"{first.astimezone(ISTANBUL):%H:%M}")
        first += step
    return left


def _seed_contradiction(m: Morning, *, language: str = "tr") -> None:
    plant = Plant.objects.get(pk=m.facts.plant_id)
    start_day = TODAY - timedelta(days=5)
    enrol_capacity(
        plant,
        m.system.member,
        ISSUED - timedelta(days=10),
        (
            Row(
                entry=1,
                first_day=start_day - timedelta(days=30),
                export_limit_mw=11.3,
                dc_capacity_mw=14.6,
                inverter_station_count=10,
                inverter_capacity_mw=11.3,
            ),
        ),
    )
    m.configure(ISSUED, language=language)
    m.publish(ISSUED, 50)
    yesterday = TODAY - timedelta(days=1)
    m.at(ISSUED - timedelta(days=5))
    outage = save_incident(
        Member(m.system.member),
        m.system.tenant.pk,
        m.system.region.pk,
        plant.pk,
        kind="inverter",
        title="Stations fault",
        notes="",
        starts_at=local_day_bounds(start_day, "Europe/Istanbul")[0],
        ends_at=None,
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[1, 2, 3, 4],
        available_dc_mw=None,
    )
    PartialLossContradiction.objects.create(
        plant=outage.plant,
        incident=outage,
        revision=outage.revisions.get(revision=outage.revision),
        starts_at=datetime(yesterday.year, yesterday.month, yesterday.day, 12, 0, tzinfo=ISTANBUL),
        ends_at=datetime(yesterday.year, yesterday.month, yesterday.day, 14, 0, tzinfo=ISTANBUL),
        peak_mw=9.8,
        remaining_cap_mw=6.78,
        recorded_stations_out_count=4,
        detected_at=ISSUED,
    )


def test_daily_mail_includes_contradiction_in_turkish(morning: Morning) -> None:
    _seed_contradiction(morning, language="tr")
    assert _dispatch(morning, SLOT, _at("09:05")) == ["09:00"]
    (message,) = mail.outbox
    body = str(message.body)
    assert (
        "Dün 12:00–14:00 arasında 9,8 MW üretildi. "  # noqa: RUF001 -- Turkish copy.
        "4 istasyon devre dışıyken bu olamaz. Hangileri döndü?" in body  # noqa: RUF001 -- Turkish copy.
    )


@pytest.mark.usefixtures("application_role")
@pytest.mark.parametrize("fault", [revoked, locked])
def test_daily_mail_leaves_on_time_when_contradiction_table_is_revoked_or_locked(
    morning: Morning,
    caplog: pytest.LogCaptureFixture,
    fault: Callable[[str], AbstractContextManager[None]],
) -> None:
    _seed_contradiction(morning, language="tr")
    morning.patch.setattr(preparation, "CONTRADICTION_LIMIT", timedelta(milliseconds=200))

    with fault(TABLE):
        assert _dispatch(morning, SLOT, _at("09:05")) == ["09:00"]

    (message,) = mail.outbox
    body = str(message.body)
    assert "100,00 MWh" in body
    assert "Hangileri döndü?" not in body
    errors = [rec.getMessage() for rec in caplog.records if rec.levelname == "ERROR"]
    assert any(msg.startswith("partial_loss_contradictions_read_failed") for msg in errors)


@pytest.mark.usefixtures("application_role")
@pytest.mark.parametrize("fault", [revoked, locked])
def test_a_retry_leaves_as_drawn_up_when_the_contradictions_cannot_be_read(
    morning: Morning, fault: Callable[[str], AbstractContextManager[None]]
) -> None:
    _seed_contradiction(morning)
    sent: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        sent.append(message)
        if len(sent) == 1:
            raise NotSentError

    with replying(refuse_first):
        assert _dispatch(morning, SLOT, SLOT) == []
        with fault(TABLE):
            assert len(_dispatch(morning, _at("09:01"), _at("09:10"))) == 1

    assert "Hangileri döndü?" in str(sent[1].body)


def test_a_retry_no_longer_asks_what_was_answered_meanwhile(morning: Morning) -> None:
    _seed_contradiction(morning)
    sent: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        sent.append(message)
        if len(sent) == 1:
            raise NotSentError

    with replying(refuse_first):
        assert _dispatch(morning, SLOT, SLOT) == []
        PartialLossContradiction.objects.update(
            resolved_at=SLOT, resolution=ContradictionResolution.RETRACTED
        )
        assert len(_dispatch(morning, _at("09:01"), _at("09:10"))) == 1

    assert ["Hangileri döndü?" in str(message.body) for message in sent] == [True, False]


def test_limited_contradictions_short_circuits_failed_read_and_missing_plant(
    morning: Morning,
) -> None:
    from pyracast.notifications.models import NotificationDelivery
    from pyracast.notifications.preparation import ContradictionRead, limited_contradictions
    from pyracast.plants.models import Plant

    enqueue_due(SLOT)
    delivery = NotificationDelivery.objects.get(schedule=morning.schedule)
    failed = ContradictionRead(read=False)
    assert limited_contradictions(delivery, SLOT, failed) is failed

    morning.patch.setattr(
        "pyracast.notifications.preparation.Plant.objects.filter",
        lambda **_kwargs: Plant.objects.none(),
    )
    result = limited_contradictions(delivery, SLOT, None)
    assert result.read is True
    assert result.items == {}
