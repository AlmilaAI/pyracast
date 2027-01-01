from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from html import unescape
from io import StringIO
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from allauth.account.models import EmailAddress
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client
from django.urls import reverse
from psycopg import sql

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.errors import ConflictError, DomainError, ForbiddenError
from pyracast.notifications import jobs, preparation
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.models import NotificationDeliveryStatus, ReminderSchedule
from pyracast.notifications.retention import trim_rendered_mail
from pyracast.outreach.departure import last_day_from, may_be_last
from pyracast.outreach.forecast_delivery import turn_off_tonight, turn_on_again
from pyracast.outreach.last_mail import close, close_after_restore, last_mail_line
from pyracast.outreach.last_mail_letters import end_letter
from pyracast.outreach.last_mail_operations import (
    LONGEST,
    first_told_day,
    give_more_time,
    give_trial,
    stop_as_told,
    tell,
    withdraw,
)
from pyracast.outreach.models import LastMailDay, LastMailDayEnd, Offer, OfferState
from pyracast.outreach.offer_operations import OfferAnswer
from pyracast.outreach.waiting import Task, WaitingLine, waiting, waiting_lines
from pyracast.plants import api
from pyracast.regions.models import AuditAction, AuditEvent, Region
from tests.support.api import verified_admin
from tests.support.concurrency import behind_open_transaction
from tests.support.last_mail import named_day
from tests.support.mail_day import DAY, at, day_of, look
from tests.support.method_email import TODAY, TOMORROW, finished_morning, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notifications import SLOT
from tests.support.offers import answer, sent_offer
from tests.support.updated_forecast_mail import MINUTE, Morning, mail_plant
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
READER = "plan@santral.example"
OURS = "deniz@operator.example"
WEEK = 7 * DAY
ENDS = (
    "The last forecast email comes on Tuesday 10 November and covers Wednesday 11 November. From "
    "then on you need a forecast of your own. Questions: info@pyracast.app"
)
LAST = (
    "This is the last forecast email; it covers Wednesday 11 November. From then on you need a "
    "forecast of your own. Questions: info@pyracast.app"
)
NOTICE_STYLE = (
    ' style="margin:0 0 24px;padding:12px 16px;border-left:3px solid #b45309;'
    "background-color:#fdf6e7;font-family:Arial,Helvetica,sans-serif;font-size:14px;"
    'line-height:1.5;color:#172b36;">'
)
GOES_ON = "The forecast emails will keep coming after Tuesday 10 November."


@pytest.fixture
def plant(morning: Morning) -> Morning:
    morning.configure(SLOT - DAY, addresses=(READER,))
    morning.publish(SLOT - 20 * MINUTE)
    return morning


def region_of(m: Morning) -> Region:
    return Region.objects.select_related("tenant").get(pk=m.system.region.pk)


def operator(m: Morning) -> Platform:
    return Platform(m.system.admin)


def named(m: Morning, day: date = TODAY, *, told: bool = True) -> LastMailDay:
    return named_day(m.facts.plant, m.system.admin, day, told=told)


def page_of(m: Morning) -> str:
    return reverse("admin:workspace_plant_last_mail", args=(m.system.region.pk,))


def bodies() -> list[tuple[str, str]]:
    found = []
    for message in mail.outbox:
        assert isinstance(message, EmailMultiAlternatives)
        found.append((str(message.body), unescape(str(message.alternatives[0][0]))))
    return found


@pytest.mark.parametrize(
    ("asked", "taken"),
    [
        pytest.param("2026-12-30", "2027-01-04", id="new-year"),
        pytest.param("2027-01-07", "2027-01-11", id="thursday"),
        pytest.param("2027-01-10", "2027-01-11", id="sunday"),
        pytest.param("2027-03-05", "2027-03-15", id="religious-holiday"),
        pytest.param("2027-02-01", "2027-02-01", id="monday"),
    ],
)
def test_somebody_is_here_on_the_last_day_and_the_two_after_it(asked: str, taken: str) -> None:
    day = date.fromisoformat(asked)
    assert last_day_from(day) == date.fromisoformat(taken)
    assert may_be_last(day) == (asked == taken)


def test_the_email_and_the_page_carry_the_last_day_once_the_firm_was_told(plant: Morning) -> None:
    other = mail_plant(plant.patch, label="other")
    other.configure(SLOT - DAY, addresses=(READER,))
    other.publish(SLOT - 20 * MINUTE)
    named(plant)
    named(other, told=False)

    look(plant, SLOT)

    told, untold = sorted(bodies(), key=lambda body: LAST not in body[0])
    assert all(LAST in part for part in told)
    assert not any("last forecast email" in part.lower() for part in untold)
    assert "100.00 MWh" in told[0]


@pytest.mark.parametrize(
    ("day", "line"),
    [
        pytest.param(
            TOMORROW,
            "Son tahmin e-postası 11 Kasım Çarşamba günü gelir ve 12 Kasım Perşembe gününü "  # noqa: RUF001
            "kapsar.",
            id="day-before",
        ),
        pytest.param(
            TODAY,
            "Bu son tahmin e-postasıdır; 11 Kasım Çarşamba gününü kapsar.",  # noqa: RUF001
            id="last-mail",
        ),
    ],
)
def test_the_line_is_in_the_language_of_the_emails(plant: Morning, day: date, line: str) -> None:
    plant.configure(SLOT - DAY, addresses=(READER,), language="tr")
    named(plant, day)

    look(plant, SLOT)

    ((text, html),) = bodies()
    own = (
        "Sonraki günlerin tahminini sizin hazırlamanız gerekir. Sorularınız için: "  # noqa: RUF001
        "info@pyracast.app"
    )
    assert f"{line} {own}" in text
    assert f'<p class="mail-notice"{NOTICE_STYLE}{line} {own}</p>' in html


def fell_away(m: Morning, day: date, closed_at: datetime) -> LastMailDay:
    row = named(m, day)
    close(row, LastMailDayEnd.WITHDRAWN, closed_at)
    return row


def left(m: Morning, slot: datetime, last_mail: dict[str, str] | None) -> Delivery:
    return Delivery.objects.create(
        schedule=m.schedule,
        scheduled_for=slot,
        language="en",
        region_revision=m.schedule.region.revision,
        preparation_deadline=slot + 5 * MINUTE,
        available_at=slot,
        status=NotificationDeliveryStatus.SENT,
        sent_at=slot,
        transmit_started_at=slot,
        attempts=1,
        prepared_message={"report_context": {"last_mail": last_mail} if last_mail else {}},
    )


SAID = {"state": "goes_on", "day": (TODAY + 20 * DAY).isoformat()}


@pytest.mark.parametrize(
    ("closed_on", "earlier", "says"),
    [
        pytest.param(TODAY - 3 * DAY, SAID, True, id="third-day"),
        pytest.param(TODAY - 4 * DAY, SAID, False, id="fourth-day"),
        pytest.param(TODAY - 4 * DAY, {}, True, id="said-by-none"),
        pytest.param(TODAY - 4 * DAY, None, True, id="no-mail-in-between"),
    ],
)
def test_the_first_emails_say_that_they_go_on(
    plant: Morning, closed_on: date, earlier: dict[str, str] | None, says: bool
) -> None:
    plant.configure(SLOT - DAY, addresses=(READER,), language="tr")
    fell_away(plant, TODAY + 20 * DAY, at("00:30", closed_on))
    if earlier is not None:
        left(plant, SLOT - 2 * DAY, earlier)

    look(plant, SLOT)
    finished_morning(plant.facts.plant, SLOT + DAY)
    look(plant, SLOT + DAY)

    first, second = bodies()
    line = "Tahmin e-postaları 30 Kasım Pazartesi gününden sonra da gelmeye devam edecek."  # noqa: RUF001
    assert (line in first[0], line in first[1]) == (says, says)
    assert "mail-notice" not in first[1].partition(line)[0].rpartition("<p ")[2]
    assert ("30 Kasım" in first[0], "30 Kasım" in second[0]) == (says, False)  # noqa: RUF001


def test_an_email_whose_text_was_cleared_counts_as_said(plant: Morning) -> None:
    fell_away(plant, TODAY + 20 * DAY, SLOT - 93 * DAY)
    left(plant, SLOT - 92 * DAY, SAID)
    assert trim_rendered_mail(SLOT - 90 * DAY, 10) == 1

    look(plant, SLOT)

    ((text, _html),) = bodies()
    assert "will keep coming" not in text


@pytest.mark.parametrize("newest_end", ["withdrawn", "open"])
def test_an_earlier_told_day_never_comes_back(plant: Morning, newest_end: str) -> None:
    fell_away(plant, TODAY + 40 * DAY, SLOT - 9 * DAY)
    newest = named(plant, TODAY)
    if newest_end == "withdrawn":
        close(newest, LastMailDayEnd.WITHDRAWN, SLOT - 7 * DAY)

    assert last_mail_line(plant.system.region.pk, TODAY + DAY) is None


def test_the_day_that_fell_away_last_is_the_news(plant: Morning) -> None:
    fell_away(plant, TODAY + 20 * DAY, SLOT - 6 * DAY)
    fell_away(plant, TODAY, at("08:00"))

    look(plant, SLOT)

    ((text, _html),) = bodies()
    assert GOES_ON in text


def test_a_mail_without_any_forecast_carries_the_line_too(morning: Morning) -> None:
    morning.configure(SLOT - DAY, addresses=(READER,))
    issue(morning.facts, TODAY, SLOT - DAY, 50)
    named(morning)

    look(morning, SLOT)

    ((text, html),) = bodies()
    assert "This email has no forecast for tomorrow." in text
    assert ENDS in text
    assert ENDS in html


@contextmanager
def _revoked() -> Iterator[None]:
    role = sql.Identifier(f"last_mail_{uuid4().hex}")
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE ROLE {}").format(role))
        for objects in ("TABLES", "SEQUENCES"):
            grant = f"GRANT ALL ON ALL {objects} IN SCHEMA public TO {{}}"
            cursor.execute(sql.SQL(grant).format(role))
        cursor.execute(sql.SQL("REVOKE ALL ON outreach_lastmailday FROM {}").format(role))
        cursor.execute(sql.SQL("SET ROLE {}").format(role))
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")
            cursor.execute(sql.SQL("DROP OWNED BY {}").format(role))
            cursor.execute(sql.SQL("DROP ROLE {}").format(role))


@contextmanager
def _locked() -> Iterator[None]:
    with psycopg.connect(**connection.get_connection_params()) as other:
        other.execute("LOCK TABLE outreach_lastmailday IN ACCESS EXCLUSIVE MODE")
        yield


@pytest.mark.parametrize("fault", [_revoked, _locked])
def test_an_unreadable_last_day_costs_the_line_not_the_mail(
    plant: Morning, caplog: pytest.LogCaptureFixture, fault: Any
) -> None:
    named(plant)
    plant.patch.setattr(preparation, "LAST_MAIL_LIMIT", timedelta(milliseconds=200))

    with fault():
        assert look(plant, SLOT) == ["09:00"]

    ((text, _html),) = bodies()
    assert "100.00 MWh" in text
    assert "last forecast email" not in text
    failures = [
        row.msg.get("event") if isinstance(row.msg, dict) else row.getMessage().partition(" ")[0]
        for row in caplog.records
        if row.levelname == "ERROR"
    ]
    assert failures == ["last_mail_day_read_failed"]
    plant.at(at("14:00"))
    with pytest.raises(DomainError, match="has not left with this day in it"):
        stop_as_told(operator(plant), plant.system.region.pk)
    assert region_of(plant).delivery_ends_at is None


def prepared(m: Morning) -> Delivery:
    """An email that is composed and waits for its next try."""
    waits = m.regular()
    preparation.prepare_delivery(
        waits,
        SLOT,
        preparation.precompute_production(
            waits,
            SLOT,
            preparation.ProductionDays({}, last_mail=preparation.limited_last_mail(waits, None)),
        ),
    )
    waits.refresh_from_db()
    assert waits.prepared_message is not None
    assert waits.prepared_message["report_context"]["last_mail"]["state"] == "ends"
    return waits


def test_a_yes_while_the_email_waits_turns_its_line(plant: Morning) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT - DAY)
    row = named(plant)
    prepared(plant)

    answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TODAY)
    look(plant, SLOT + MINUTE)

    row.refresh_from_db()
    assert row.closed_as == "accepted"
    ((text, html),) = bodies()
    assert LAST not in text + html
    assert GOES_ON in text
    assert GOES_ON in html


def test_a_waiting_email_keeps_its_line_while_the_day_cannot_be_read(plant: Morning) -> None:
    named(plant)
    waits = prepared(plant)
    unread = preparation.LastMailRead(read=False)
    assert preparation.limited_last_mail(waits, unread) is unread
    plant.patch.setattr(preparation, "LAST_MAIL_LIMIT", timedelta(milliseconds=200))

    with _locked():
        look(plant, SLOT + MINUTE)

    ((text, _html),) = bodies()
    assert LAST in text


def test_a_rebuilt_email_keeps_its_line_while_the_day_cannot_be_read(plant: Morning) -> None:
    named(plant)
    prepared(plant)
    plant.publish(SLOT - 10 * MINUTE, 60)
    plant.patch.setattr(preparation, "LAST_MAIL_LIMIT", timedelta(milliseconds=200))

    with _locked():
        look(plant, SLOT + MINUTE)

    ((text, html),) = bodies()
    assert "120.00 MWh" in text
    assert LAST in text
    assert LAST in html


@pytest.mark.parametrize(
    ("meanwhile", "line"), [pytest.param("yes", GOES_ON), pytest.param("unreadable", LAST)]
)
def test_what_happens_between_the_last_read_and_the_lock(
    plant: Morning, meanwhile: str, line: str
) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT - DAY)
    named(plant)
    plant.patch.setattr(preparation, "LAST_MAIL_LIMIT", timedelta(milliseconds=200))
    read, reads = jobs._read_before_locks, []

    with psycopg.connect(**connection.get_connection_params()) as other:

        def then_something_happens(*args: Any) -> preparation.ProductionDays:
            reads.append(read(*args))
            if len(reads) == 2 and meanwhile == "yes":
                answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TODAY)
            elif len(reads) == 2:
                other.execute("LOCK TABLE outreach_lastmailday IN ACCESS EXCLUSIVE MODE")
            return reads[-1]

        plant.patch.setattr(jobs, "_read_before_locks", then_something_happens)
        assert look(plant, SLOT) == ["09:00"]

    assert len(reads) == 2
    ((text, _html),) = bodies()
    assert line in text


def test_a_line_that_cannot_be_written_is_left_out(plant: Morning) -> None:
    named(plant)

    def fail(_line: object, *, in_last_mail: bool) -> str:
        raise ValueError("private detail")

    plant.patch.setattr(preparation, "last_mail_text", fail)
    look(plant, SLOT)

    ((text, _html),) = bodies()
    assert "100.00 MWh" in text
    assert LAST not in text


def test_a_yes_after_the_last_email_is_news_in_the_next(plant: Morning) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT - DAY)
    named(plant)

    def accept() -> None:
        answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TODAY)

    assert day_of(plant, steps={"17:00": accept}) == ["09:00"]
    assert day_of(plant, day=TOMORROW) == ["09:00"]
    today, tomorrow = bodies()
    assert LAST in today[0]
    assert GOES_ON in tomorrow[0]
    region = plant.system.region.pk
    assert last_mail_line(region, TODAY + 3 * DAY) is not None
    assert last_mail_line(region, TODAY + 4 * DAY) is None


def test_the_forecasts_end_the_night_after_the_mail_that_said_so(plant: Morning) -> None:
    row = named(plant)
    region = plant.system.region.pk
    # Yesterday's email is missing; then none was due yet.
    for since in (SLOT - DAY, at("08:45")):
        plant.schedule.effective_from = since
        plant.schedule.save()
        plant.at(at("08:50"))
        with pytest.raises(DomainError, match="has not left with this day in it"):
            stop_as_told(operator(plant), region)

    assert look(plant, SLOT) == ["09:00"]
    plant.at(at("14:00"))
    stop_as_told(operator(plant), region)
    stop_as_told(operator(plant), region)

    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)
    row.refresh_from_db()
    assert row.closed_as == "stopped"
    assert day_of(plant, day=TOMORROW) == []
    assert api._last_mail(region, "Europe/Istanbul") is None
    event = AuditEvent.objects.get(action=AuditAction.DELIVERY_ENDED)
    assert event.details == {"asked_by": ""}


def test_a_new_send_time_does_not_undo_the_mail_that_said_so(plant: Morning) -> None:
    named(plant)
    ReminderSchedule.objects.update(send_time=time(10))
    assert look(plant, at("10:00")) == ["10:00"]
    ReminderSchedule.objects.update(send_time=time(9), effective_from=at("10:02"))

    plant.at(at("10:05"))
    stop_as_told(operator(plant), plant.system.region.pk)

    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)


@pytest.mark.parametrize("more_time_on", [TODAY, TOMORROW])
def test_more_time_takes_back_a_told_stop_until_midnight(
    plant: Morning, more_time_on: date
) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT - 25 * DAY)
    named(plant)
    look(plant, SLOT)
    plant.at(at("14:00"))
    stop_as_told(operator(plant), plant.system.region.pk)
    plant.at(at("15:00", more_time_on))

    answer(plant.system.admin, offer.mail, OfferAnswer.TALKING, open_until=offer.starts_on - DAY)

    if more_time_on == TOMORROW:
        assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)
        assert not LastMailDay.objects.filter(closed_as="").exists()
        return
    assert region_of(plant).delivery_ends_at is None
    row = LastMailDay.objects.get(closed_as="")
    assert (row.day, row.trial, row.told_on) == (last_day_from(offer.starts_on), True, None)
    assert api._last_mail(plant.system.region.pk, "Europe/Istanbul") == {
        "state": "goes_on",
        "day": TODAY.isoformat(),
    }


def test_a_later_day_that_fell_away_does_not_hide_the_told_one(plant: Morning) -> None:
    withdrawn = named(plant, TODAY + 5 * DAY)
    close(withdrawn, LastMailDayEnd.WITHDRAWN, SLOT - 8 * DAY)
    named(plant)
    look(plant, SLOT)
    plant.at(at("14:00"))
    stop_as_told(operator(plant), plant.system.region.pk)

    assert api._last_mail(plant.system.region.pk, "Europe/Istanbul") == {
        "state": "ends",
        "day": TODAY.isoformat(),
    }


@pytest.mark.parametrize("day", [TODAY + DAY, TODAY - DAY])
def test_the_forecasts_end_only_on_the_told_day(plant: Morning, day: date) -> None:
    named(plant, day)
    look(plant, SLOT)

    with pytest.raises(DomainError, match="only on the day the company was told"):
        stop_as_told(operator(plant), plant.system.region.pk)
    LastMailDay.objects.update(told_on=None, told_by=None, day=TODAY)
    with pytest.raises(DomainError, match="only on the day the company was told"):
        stop_as_told(operator(plant), plant.system.region.pk)


def test_a_plant_mailed_in_the_evening_stops_on_the_mail_of_the_day_before(plant: Morning) -> None:
    plant.schedule.send_time = datetime(2026, 1, 1, 18).time()
    plant.schedule.save()
    named(plant)
    evening = at("18:00", TODAY - DAY)
    earlier = left(plant, evening, {"state": "ends", "day": TODAY.isoformat()})
    plant.at(at("10:00"))
    stop_as_told(operator(plant), plant.system.region.pk)
    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)

    turn_on_again(operator(plant), plant.system.region.pk)
    named(plant)
    Delivery.objects.filter(pk=earlier.pk).update(prepared_message=None)
    with pytest.raises(DomainError, match="has not left with this day in it"):
        stop_as_told(operator(plant), plant.system.region.pk)


def test_where_the_emails_are_off_the_told_text_is_enough(plant: Morning) -> None:
    named(plant)
    plant.configure(at("08:00"), addresses=(READER,), enabled=False)
    person = User.objects.create(username="ayse", email="ayse@santral.example")
    EmailAddress.objects.create(user=person, email=person.email, primary=True, verified=True)
    Membership.objects.create(tenant=plant.system.tenant, user=person, role=WorkspaceRole.VIEWER)

    plant.at(at("14:00"))
    stop_as_told(operator(plant), plant.system.region.pk)

    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)


def test_an_accepted_offer_refuses_the_told_stop_too(plant: Morning) -> None:
    named(plant)
    look(plant, SLOT)
    sent_offer(plant.facts.plant, plant.system.admin, SLOT, state=OfferState.ACCEPTED)
    plant.at(at("14:00"))

    with pytest.raises(ConflictError, match="record its end on the offer's page first"):
        stop_as_told(operator(plant), plant.system.region.pk)


@pytest.mark.parametrize("first", ["stop", "yes"])
def test_a_told_stop_and_a_yes_in_two_tabs_leave_the_forecasts_on(
    plant: Morning, first: str
) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT - DAY)
    named(plant)
    look(plant, SLOT)
    plant.at(at("14:00"))

    def press() -> None:
        stop_as_told(operator(plant), plant.system.region.pk)

    def accept() -> None:
        answer(plant.system.admin, offer.mail, OfferAnswer.ACCEPTED, TODAY)

    if first == "stop":
        behind_open_transaction(press, accept, expect_waiter="blocks")
    else:
        with pytest.raises(ConflictError):
            behind_open_transaction(accept, press, expect_waiter="blocks")

    assert region_of(plant).delivery_ends_at is None
    assert not LastMailDay.objects.filter(closed_as="").exists()


def test_a_trial_is_told_moved_and_taken_away(plant: Morning) -> None:
    region = plant.system.region.pk
    plant.at(at("10:00"))
    day = date(2026, 12, 14)
    row = give_trial(operator(plant), region, day)
    assert (row.day, row.trial, row.told_on) == (day, True, None)
    assert str(row) == "Last mail day 2026-12-14"

    told = tell(operator(plant), region, day, day)
    assert (told.pk, told.told_on, told.told_by) == (row.pk, TODAY, plant.system.admin)
    assert tell(operator(plant), region, day, day) == told

    moved = give_more_time(operator(plant), region, day, day + WEEK)
    row.refresh_from_db()
    assert (row.closed_as, moved.trial, moved.told_on) == ("moved", True, None)
    withdraw(operator(plant), region, moved.day)
    moved.refresh_from_db()
    assert moved.closed_as == "withdrawn"
    plant.at(at("11:00"))
    assert api._last_mail(region, "Europe/Istanbul") == {
        "state": "goes_on",
        "day": day.isoformat(),
    }


def test_the_firm_is_told_at_least_a_week_before(plant: Morning) -> None:
    region = region_of(plant)
    plant.at(at("10:00"))
    row = give_trial(operator(plant), region.pk, TODAY + WEEK)
    now = at("10:00", TODAY + 3 * DAY)
    plant.at(now)
    shown = first_told_day(region, row, now)
    assert shown == date(2026, 11, 23)

    with pytest.raises(ConflictError):
        tell(operator(plant), region.pk, row.day, shown - DAY)
    told = tell(operator(plant), region.pk, row.day, shown)

    row.refresh_from_db()
    assert row.closed_as == "moved"
    assert (told.day, told.trial, told.told_on) == (shown, True, TODAY + 3 * DAY)


def test_a_plant_without_a_trial_is_told_too(plant: Morning) -> None:
    plant.at(at("10:00"))
    region = region_of(plant)
    shown = first_told_day(region, None, at("10:00"))

    told = tell(operator(plant), region.pk, None, shown)

    assert (told.day, told.trial) == (TODAY + WEEK, False)
    with pytest.raises(ConflictError):
        tell(operator(plant), region.pk, None, shown)


@pytest.mark.parametrize("days", [6, LONGEST.days + 1])
def test_a_day_too_near_or_too_far_is_refused(plant: Morning, days: int) -> None:
    plant.at(at("10:00"))
    region = plant.system.region.pk
    with pytest.raises(DomainError, match="Choose a day between"):
        give_trial(operator(plant), region, TODAY + days * DAY)
    row = give_trial(operator(plant), region, TODAY + 2 * WEEK)
    with pytest.raises(DomainError, match="Choose a day after"):
        give_more_time(operator(plant), region, row.day, row.day)
    with pytest.raises(ConflictError):
        give_more_time(operator(plant), region, row.day - DAY, row.day + WEEK)
    with pytest.raises(DomainError, match="already has a last mail day"):
        give_trial(operator(plant), region, TODAY + 3 * WEEK)


def refusal(m: Morning, *, telling: bool = False) -> str:
    access, region = operator(m), m.system.region.pk

    def press() -> LastMailDay:
        if telling:
            return tell(access, region, None, TODAY + WEEK)
        return give_trial(access, region, TODAY + 30 * DAY)

    with pytest.raises(DomainError) as refused:
        press()
    return str(refused.value.message)


def test_a_trial_is_refused_with_its_reason(plant: Morning) -> None:
    plant.at(at("10:00"))
    accepted = sent_offer(plant.facts.plant, plant.system.admin, SLOT, state=OfferState.ACCEPTED)
    assert f"Offer {accepted.number} is accepted" in refusal(plant)
    assert "accepted offer until" in refusal(plant, telling=True)
    Offer.objects.all().delete()

    User.objects.filter(pk=plant.system.admin.pk).update(email=OURS)
    plant.configure(at("10:00"), addresses=(OURS,))
    assert "Only we receive" in refusal(plant)
    assert "Only we receive" in refusal(plant, telling=True)
    person = User.objects.create(username="ayse", email="ayse@santral.example")
    EmailAddress.objects.create(user=person, email=person.email, primary=True, verified=True)
    Membership.objects.create(tenant=plant.system.tenant, user=person, role=WorkspaceRole.VIEWER)
    plant.configure(at("10:00"), addresses=(READER,), enabled=False)
    assert "emails of this plant are off" in refusal(plant)

    plant.configure(at("10:00"), addresses=(READER,))
    turn_off_tonight(operator(plant), plant.system.region.pk, "Ms Demir")
    assert "off or end tonight" in refusal(plant)
    assert "off or end tonight" in refusal(plant, telling=True)
    assert not LastMailDay.objects.exists()


def test_a_plant_without_a_forecast_gets_no_trial(morning: Morning) -> None:
    morning.configure(at("10:00"), addresses=(READER,))
    assert "has no forecast yet" in refusal(morning)


def test_only_a_platform_administrator_names_a_day(plant: Morning) -> None:
    with pytest.raises(ForbiddenError):
        give_trial(Platform(plant.system.member), plant.system.region.pk, TODAY + 30 * DAY)


def test_the_database_holds_one_open_day_told_a_week_before(plant: Morning) -> None:
    named(plant)
    with pytest.raises(IntegrityError), transaction.atomic():
        named(plant, TOMORROW)
    with pytest.raises(IntegrityError), transaction.atomic():
        LastMailDay.objects.update(told_on=TODAY - 6 * DAY)


def test_a_stop_that_was_asked_for_closes_the_day(plant: Morning) -> None:
    row = named(plant, TODAY + WEEK)
    plant.at(at("14:00"))
    turn_off_tonight(operator(plant), plant.system.region.pk, "Ms Demir")
    row.refresh_from_db()
    assert row.closed_as == "stopped"
    # The told day is not the last one any more.
    assert api._last_mail(plant.system.region.pk, "Europe/Istanbul") is None


@pytest.mark.parametrize("fault", [None, _locked])
def test_the_forecast_page_reads_the_day_and_stands_without_it(plant: Morning, fault: Any) -> None:
    named(plant, told=False)
    client = Client()
    client.force_login(plant.system.member)
    tenant, region = plant.system.tenant.pk, plant.system.region.pk
    path = f"/api/tenants/{tenant}/regions/{region}/plants/{plant.facts.plant_id}/forecast/"
    plant.patch.setattr(api, "LAST_MAIL_LIMIT", timedelta(milliseconds=200))
    plant.at(at("10:00"))

    def shown() -> object:
        answered = client.get(f"{path}?date={TOMORROW}")
        assert answered.status_code == 200
        assert answered.json()["result"]
        return answered.json()["last_mail"]

    if fault is not None:
        with fault():
            assert shown() is None
        return
    assert shown() == {"state": "trial", "day": TODAY.isoformat()}
    LastMailDay.objects.update(trial=False)
    assert shown() is None
    LastMailDay.objects.update(told_on=TODAY - WEEK, told_by=plant.system.admin)
    assert shown() == {"state": "ends", "day": TODAY.isoformat()}
    stop_day = at("00:00", TOMORROW)
    LastMailDay.objects.update(closed_as="stopped", closed_at=at("10:00"))
    Region.objects.update(delivery_ends_at=stop_day)
    assert shown() == {"state": "ends", "day": TODAY.isoformat()}
    Region.objects.update(delivery_ends_at=None)
    assert shown() == {"state": "goes_on", "day": TODAY.isoformat()}


def after_restore(now: datetime) -> list[WaitingLine]:
    return [line for line in waiting_lines(now) if line.task == Task.AFTER_RESTORE]


def test_a_restore_does_not_bring_an_earlier_told_day_back(plant: Morning) -> None:
    close(named(plant, TODAY + 10 * DAY), LastMailDayEnd.MOVED, SLOT - DAY)
    named(plant, TODAY + 20 * DAY)

    close_after_restore(SLOT)

    assert last_mail_line(plant.system.region.pk, TODAY) is None


def test_a_restore_closes_every_day_and_names_the_plants_for_a_week(plant: Morning) -> None:
    named(plant)
    now = at("10:00")
    plant.at(now)

    call_command("hold_after_restore", archive="recovery", stdout=StringIO())

    assert LastMailDay.objects.get().closed_as == "restored"
    (line,) = after_restore(now + MINUTE)
    assert list(line.last_days_gone) == [plant.facts.plant]
    client, _operator = verified_admin()
    overview = client.get(reverse("admin:index")).content.decode()
    assert "The last mail day of 1 plant fell away." in overview
    assert api._last_mail(plant.system.region.pk, "Europe/Istanbul") is None
    named(plant, TODAY + 60 * DAY, told=False)
    LastMailDay.objects.filter(closed_as="").update(set_at=now + MINUTE)
    (line,) = after_restore(now + 2 * MINUTE)
    assert not line.last_days_gone
    LastMailDay.objects.filter(closed_as="").delete()
    assert after_restore(now + 8 * DAY) == []


def test_the_list_follows_a_day_from_its_warning_to_the_inbox(plant: Morning) -> None:
    row = named(plant, TODAY + 14 * DAY, told=False)

    def lines(day: date) -> list[str]:
        return [line.text for line in waiting(at("10:00", day)).lines if line.plant is not None]

    assert lines(TODAY - DAY) == []
    assert lines(TODAY) == [
        "The trial ends on 24 November 2026: send an offer, or tell the company"
    ]
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT)
    assert "The last forecast email comes on 24 November 2026: tell the company" in lines(TODAY)
    offer.delete()
    LastMailDay.objects.update(told_on=TODAY, told_by=plant.system.admin)
    assert lines(TODAY) == []
    assert lines(row.day) == ["Today is the last forecast email: stop, or give more time"]
    assert lines(row.day + DAY) == [
        "The last mail day 24 November 2026 has passed; the emails go on. Name a new day."
    ]

    LastMailDay.objects.update(closed_as="stopped", closed_at=at("10:00", row.day))
    friday = date(2026, 11, 27)
    Region.objects.update(delivery_ends_at=at("00:00", friday + DAY))
    assert lines(friday) == []
    inbox = ["Stopped last night: look in the inbox"]
    assert [lines(friday + n * DAY) for n in (1, 2, 3, 4)] == [inbox, inbox, inbox, []]
    assert waiting(at("10:00", friday + 10 * DAY)).stopped == [plant.facts.plant]
    stopped = f"stopped:plant-{plant.facts.plant_id}:2026-11-28"
    assert (stopped,) in {line.keys for line in waiting(at("10:00", friday + DAY)).lines}


def test_the_page_gives_a_trial_tells_the_firm_and_stops(plant: Morning) -> None:
    client, _operator = verified_admin()
    page = page_of(plant)
    plant.at(at("08:50"))

    def shown() -> str:
        return unescape(client.get(page).content.decode())

    assert "Not every plant needs one." in shown()
    assert client.post(page, {"action": "give_trial", "day": "soon"}).status_code == 400
    sunday = client.post(page, {"action": "give_trial", "day": "2026-12-06"}, follow=True)
    assert "6 December Sunday cannot be the last day" in unescape(sunday.content.decode())
    row = LastMailDay.objects.get()
    assert row.day == date(2026, 12, 7)
    trial = shown()
    assert "The free trial for Site has started." in trial
    assert "The last forecast email for Site comes on Monday 7 December and covers" in trial
    assert "If you want to go on, write and we will send our offer." in trial

    seen = {"seen": "2026-12-07", "told": "2026-12-07"}
    assert client.post(page, {"action": "tell", **seen}).status_code == 400
    client.post(page, {"action": "tell", **seen, "inbox_checked": "on"})
    row.refresh_from_db()
    assert row.told_on == TODAY
    assert "Told on 10 November" in shown()

    LastMailDay.objects.update(day=TODAY, told_on=TODAY - WEEK)
    assert "has not left with this day in it" in shown()
    look(plant, SLOT)
    plant.at(at("14:00"))
    assert "Turn off tonight" in shown()
    client.post(page, {"action": "stop", "inbox_checked": "on"})
    assert region_of(plant).delivery_ends_at == at("00:00", TOMORROW)
    details = client.get(reverse("admin:workspace_plant", args=(plant.system.region.pk,)))
    assert "On the last mail day the company was told." in details.content.decode()
    assert "Answer to send" not in details.content.decode()


def test_the_page_gives_more_time_and_takes_the_day_away(plant: Morning) -> None:
    client, _operator = verified_admin()
    page = page_of(plant)
    named(plant, TODAY + WEEK)
    plant.at(at("10:00"))
    seen = {"seen": (TODAY + WEEK).isoformat()}

    client.post(page, {"action": "give_more_time", "day": "2026-12-01", **seen})
    assert LastMailDay.objects.get(closed_as="").day == date(2026, 12, 1)
    late = client.post(page, {"action": "withdraw", **seen})
    assert "changed after you opened this page" in unescape(late.content.decode())
    client.post(page, {"action": "withdraw", "seen": "2026-12-01"})
    assert not LastMailDay.objects.filter(closed_as="").exists()
    gone = client.post(page, {"action": "stop", "inbox_checked": "on"})
    assert "changed after you opened this page" in unescape(gone.content.decode())
    assert client.post(page, {"action": "unknown"}).status_code == 400


def test_a_trial_lasts_beyond_the_open_offer(plant: Morning) -> None:
    offer = sent_offer(plant.facts.plant, plant.system.admin, SLOT)
    first = last_day_from(offer.last_day + DAY)
    client, _operator = verified_admin()
    plant.at(at("10:00"))

    asked = {"action": "give_trial", "day": last_day_from(TODAY + WEEK).isoformat()}
    said = client.post(page_of(plant), asked, follow=True).content.decode()

    assert "an offer may still be accepted. We took" in said
    assert LastMailDay.objects.get().day == first
    letter = end_letter(region_of(plant), "Site", first, at("10:00"))
    assert f"accept offer {offer.number}" in letter
    assert "telephone" not in letter


def test_a_trial_for_the_ticked_plants_of_a_company(plant: Morning) -> None:
    client, _operator = verified_admin()
    plant.at(at("10:00"))
    tenant = plant.system.tenant.pk
    page = reverse("admin:workspace_tenant_mail", args=(tenant,))
    press = reverse("admin:workspace_tenant_trial", args=(tenant,))
    assert "Give a trial" in client.get(page).content.decode()

    nothing = client.post(press, {"day": "2026-12-01"}, follow=True)
    assert "Choose at least one plant and a day." in nothing.content.decode()
    ticked = {"trial": [plant.system.region.pk], "day": "2026-12-01"}
    given = client.post(press, ticked, follow=True).content.decode()
    assert "Site: The trial has started. Last forecast email: 1 December Tuesday." in given
    again = client.post(press, ticked, follow=True).content.decode()
    assert "Site: This plant already has a last mail day." in again
    assert LastMailDay.objects.count() == 1


@pytest.mark.parametrize("mailed", [False, True])
def test_a_plant_we_only_study_never_hears_of_an_end(
    plant: Morning, settings: LazySettings, mailed: bool
) -> None:
    settings.DEFAULT_FROM_EMAIL = "Pyracast <noreply@sender.example>"
    User.objects.filter(pk=plant.system.admin.pk).update(email=OURS)
    second = User.objects.create(username="deniz2", email="deniz@sender.example")
    EmailAddress.objects.create(user=second, email=second.email, primary=True, verified=True)
    Membership.objects.create(tenant=plant.system.tenant, user=second, role=WorkspaceRole.VIEWER)
    plant.configure(SLOT - DAY, addresses=(OURS,), enabled=mailed, include_workspace_members=True)
    Membership.objects.filter(user=plant.system.member).delete()

    assert look(plant, SLOT) == (["09:00"] if mailed else [])

    assert not any("last forecast email" in text for text, _html in bodies())
    for days in (0, 100, 365):
        now = at("10:00", TODAY + days * DAY)
        found = waiting(now)
        assert not any(line.plant for line in found.lines)
        assert found.stopped == []
    assert not LastMailDay.objects.exists()
    assert region_of(plant).delivery_ends_at is None
