from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from datetime import date, datetime, timedelta
from functools import partial
from html import unescape
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import DatabaseError, connection, connections, transaction

from pyracast.accounts.authorization import Member
from pyracast.db import limited_savepoint
from pyracast.incidents.candidates import RejectCandidate, review_candidate
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import OpenLossQuestionKind
from pyracast.incidents.operations import finish_incident, record_open_loss_answer, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.notifications import preparation
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import message_id
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.rendering import render_forecast_bodies
from pyracast.plants.models import Plant
from tests.support.method_email import TODAY, earlier_forecast
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import OpeningBackend, replying
from tests.support.notifications import SLOT
from tests.support.pinned_losses import pinned
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.stop_questions import asked_stop
from tests.support.updated_forecast_mail import CHANGE, DUE, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

type Fault = Callable[[], AbstractContextManager[None]]

ANSWERS = "incidents_openlossanswer"
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
PUBLISHED = SLOT - HOUR
STATIONS_QUESTION = (
    "Inverter stations 4, 17 out since 8 Nov 2026, counted as out for tomorrow. Still out?"
)
PANELS_QUESTION = "Only 80 MWp of panel capacity in service since 6 Nov 2026"
IN_SERVICE = "In service: 26/28 stations, 92.86 MWp (since 8 November)"


def _scope(m: Morning) -> tuple[Member, int, int, int]:
    return Member(m.system.member), m.system.tenant.pk, m.system.region.pk, m.facts.plant_id


def _recorded(
    m: Morning,
    since: date,
    *,
    stations: tuple[int, ...] = (),
    panels: float | None = None,
    ends_at: datetime | None = None,
    previous: PlantIncident | None = None,
) -> PlantIncident:
    effect = "stations_out" if stations else "reduced_capacity" if panels else "plant_stopped"
    return save_incident(
        *_scope(m),
        kind="inverter",
        title="Private title",
        notes="",
        starts_at=local_day_bounds(since, "Europe/Istanbul")[0],
        ends_at=ends_at,
        effect=effect,
        stations_out=list(stations),
        available_dc_mw=panels,
        incident_id=previous.pk if previous else None,
        expected_revision=previous.revision if previous else None,
    )


def _stations(m: Morning) -> PlantIncident:
    return _recorded(m, date(2026, 11, 8), stations=(4, 17))


def _panels(m: Morning, ends_at: datetime | None = None) -> PlantIncident:
    return _recorded(m, date(2026, 11, 6), panels=80, ends_at=ends_at)


def _publish(
    m: Morning, *losses: PlantIncident, at: datetime = PUBLISHED, power: float = 50
) -> None:
    row = pinned(m.publish(at, power), *losses)
    Plant.objects.filter(pk=row.plant_id).update(forecast_updates_dirty_since=None)


def _answer(
    m: Morning,
    loss: PlantIncident,
    question: OpenLossQuestionKind = OpenLossQuestionKind.STILL_SO,
) -> None:
    record_open_loss_answer(
        *_scope(m),
        incident_id=loss.pk,
        expected_revision=loss.revision,
        question=question,
        previous_answer_id=None,
    )


def _finish(m: Morning, loss: PlantIncident, **how: Any) -> None:
    finish_incident(*_scope(m), incident_id=loss.pk, expected_revision=loss.revision, **how)


def _body(message: EmailMessage) -> str:
    assert isinstance(message, EmailMultiAlternatives)
    return str(message.body)


def _sent_after(
    row: Delivery, moment: datetime, act: Callable[[], object]
) -> tuple[dict[str, Any], EmailMultiAlternatives]:
    """The email as it was composed and as it left; `act` runs between the two."""
    composed: list[dict[str, Any]] = []

    def meanwhile() -> None:
        stored = Delivery.objects.get(pk=row.pk).prepared_message
        assert stored is not None
        composed.append(stored)
        act()

    with replying(lambda _: None) as sent:
        OpeningBackend.action = meanwhile
        try:
            assert process_notification(row.pk, moment)
        finally:
            OpeningBackend.action = None
    (message,) = sent
    assert isinstance(message, EmailMultiAlternatives)
    row.refresh_from_db()
    assert (row.status, row.attempts) == ("sent", 1)
    assert message.extra_headers["Message-ID"] == message_id(row)
    assert row.prepared_message is not None
    assert row.prepared_message["body"] == message.body
    assert row.prepared_message["html"] == message.alternatives[0][0]
    return composed[0], message


def _attachment(row: Delivery) -> str:
    assert row.prepared_message is not None
    return str(row.prepared_message["attachment_base64"])


@pytest.mark.parametrize("update", [False, True])
def test_the_plant_state_takes_the_place_of_a_question_just_answered(
    morning: Morning, update: bool
) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    loss = _stations(m)
    _publish(m, loss)
    row, moment = m.regular(), SLOT
    if update:
        m.sent()
        _publish(m, loss, at=CHANGE, power=45)
        row, moment = m.update(CHANGE), DUE
        m.at(moment)

    composed, message = _sent_after(row, moment, lambda: _answer(m, loss))

    assert STATIONS_QUESTION in composed["body"]
    assert IN_SERVICE not in composed["body"]
    body, html = _body(message), unescape(str(message.alternatives[0][0]))
    assert "Still out?" not in body
    assert "Still out?" not in html
    assert body.splitlines().count(IN_SERVICE) == 1
    assert IN_SERVICE in html.replace("\xa0", " ")
    assert message.subject == composed["subject"]
    assert _attachment(row) == composed["attachment_base64"]
    assert row.prepared_at == moment


@pytest.mark.parametrize("due_line", ["", "Sent late (due at 09:00)."])
def test_an_email_of_the_release_before_leaves_with_one_story_after_an_answer(
    morning: Morning, due_line: str
) -> None:
    """Its frozen subject and texts are in the words of that release."""
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    earlier_forecast(m.facts)
    loss = _stations(m)
    row = m.regular()
    moment = SLOT + HOUR if due_line else SLOT

    def answer() -> None:
        stored = Delivery.objects.get(pk=row.pk)
        assert stored.prepared_message is not None
        context = stored.prepared_message["report_context"]
        stored.prepared_message |= {
            "subject": "Site: no forecast for Wed 11 Nov \u00b7 Tenant",
            "body": "Tomorrow's forecast is not ready yet.",
            "html": "<p>Tomorrow's forecast is not ready yet.</p>",
            "due_line": due_line,
            "report_context": {k: v for k, v in context.items() if k != "in_preparation"},
        }
        stored.save(update_fields=["prepared_message"])
        _answer(m, loss)

    _, message = _sent_after(row, moment, answer)

    assert message.subject == "Site: no forecast for Wed 11 Nov in this email \u00b7 Tenant"
    for said in (_body(message), unescape(str(message.alternatives[0][0]))):
        assert "This email has no forecast for tomorrow." in said
        for old in ("not ready yet", "being prepared", "Sent late", "Still out?"):
            assert old not in said


@pytest.mark.parametrize("late", [False, True])
def test_the_release_before_finds_all_it_reads_in_a_frozen_email(
    morning: Morning, late: bool
) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    loss = _stations(m)
    _publish(m, loss)
    row = m.regular()
    line = "This email carries the 08:00 forecast; the latest is in Pyracast." if late else ""

    composed, message = _sent_after(row, SLOT + late * HOUR, lambda: _answer(m, loss))

    assert row.prepared_message is not None
    for payload in (composed, row.prepared_message):
        assert payload["due_line"] == line
        assert payload["stop_footer"] is True
        assert {"subject", "body", "html", "format", "report_context"} <= payload.keys()
        assert ("This email carries" in payload["body"]) is late
        assert line in payload["body"]
        assert line in payload["html"]
    assert message.subject == composed["subject"]


def _full_outage(m: Morning) -> tuple[str, Callable[[], object]]:
    stop = _recorded(m, TODAY - DAY)
    return "recorded as stopped since 9 Nov 2026", lambda: _answer(m, stop)


THIS_MIDNIGHT = local_day_bounds(TODAY, "Europe/Istanbul")[0]
PANELS_BACK = "All panels count as in service again from today. Still out?"


def _stated_end_confirmed(m: Morning) -> tuple[str, Callable[[], object]]:
    loss = _panels(m, THIS_MIDNIGHT)
    return PANELS_BACK, lambda: _finish(m, loss, ends_at=THIS_MIDNIGHT)


def _stated_end_missed(m: Morning) -> tuple[str, Callable[[], object]]:
    loss = _panels(m, THIS_MIDNIGHT)
    return PANELS_BACK, lambda: _answer(m, loss, OpenLossQuestionKind.RAN_OVER)


def _stated_end_moved(m: Morning) -> tuple[str, Callable[[], object]]:
    loss = _panels(m, THIS_MIDNIGHT)
    return PANELS_BACK, lambda: _recorded(
        m, date(2026, 11, 6), panels=80, ends_at=THIS_MIDNIGHT + 4 * DAY, previous=loss
    )


def _unrecorded_stop(m: Morning) -> tuple[str, Callable[[], object]]:
    dusk = datetime(2026, 11, 9, 17, tzinfo=ZoneInfo("Europe/Istanbul"))
    card = asked_stop(Plant.objects.get(pk=m.facts.plant_id), dusk - 3 * HOUR, dusk)
    return "Is it producing again?", lambda: review_candidate(
        *_scope(m),
        candidate_id=card.pk,
        expected_revision=card.revision,
        decision=RejectCandidate("cleaning"),
    )


@pytest.mark.parametrize(
    "kind",
    [
        _full_outage,
        _stated_end_confirmed,
        _stated_end_missed,
        _stated_end_moved,
        _unrecorded_stop,
    ],
)
def test_no_question_leaves_that_was_answered_after_composing(
    morning: Morning, kind: Callable[[Morning], tuple[str, Callable[[], object]]]
) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    question, answer = kind(m)
    _publish(m)

    composed, message = _sent_after(m.regular(), SLOT, answer)

    assert question in composed["body"]
    assert question not in _body(message)
    assert question not in unescape(str(message.alternatives[0][0])).replace("\xa0", " ")
    totals = [line for line in composed["body"].splitlines() if "MWh" in line]
    if kind in (_stated_end_missed, _stated_end_moved):
        assert "100.00 MWh" in composed["body"]
        assert "100.00 MWh" not in _body(message)
        assert "Data is missing for part of the day" in _body(message)
    else:
        assert [line for line in _body(message).splitlines() if "MWh" in line] == totals


@pytest.mark.parametrize("kind", ["ended", "deleted", "changed"])
@pytest.mark.parametrize("stops_plant", [False, True])
def test_a_record_just_ended_deleted_or_changed_is_not_asked_about(
    morning: Morning, kind: str, stops_plant: bool
) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    since = TODAY - DAY if stops_plant else date(2026, 11, 8)
    loss = _recorded(m, since) if stops_plant else _stations(m)
    _publish(m, *(() if stops_plant else (loss,)))
    question = "recorded as stopped since 9 Nov 2026" if stops_plant else STATIONS_QUESTION

    def act() -> None:
        if kind == "ended":
            _finish(m, loss, ends_at=local_day_bounds(TODAY, "Europe/Istanbul")[0])
        elif kind == "deleted":
            _finish(m, loss, cancel=True)
        else:
            _recorded(m, since, stations=(4,), previous=loss)

    composed, message = _sent_after(m.regular(), SLOT, act)

    assert question in composed["body"]
    body = _body(message)
    assert question not in body
    assert "Still" not in body
    if stops_plant and kind != "changed":
        assert "100.00 MWh" in body
    else:
        assert "100.00 MWh" not in body
        assert "Data is missing for part of the day" in body
        assert message.attachments


def test_two_answers_in_a_row_leave_no_question(morning: Morning) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    stations, panels = _stations(m), _panels(m)
    _publish(m, stations, panels)

    def act() -> None:
        _answer(m, stations)
        _answer(m, panels)

    composed, message = _sent_after(m.regular(), SLOT, act)

    assert STATIONS_QUESTION in composed["body"]
    assert PANELS_QUESTION in composed["body"]
    body = _body(message)
    assert "Still" not in body
    assert "In service: 26/28 stations, 80 MWp" in body.splitlines()


def test_an_answer_while_the_first_one_is_worked_in_waits_until_the_email_is_on_its_way(
    morning: Morning,
) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    stations, panels = _stations(m), _panels(m)
    _publish(m, stations, panels)
    drawn: list[bool] = []

    def answer_the_other() -> None:
        try:
            _answer(m, panels)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as person:

        def drawing(**options: Any) -> Any:
            person.submit(answer_the_other)
            with connection.cursor() as cursor:
                for _ in range(200):
                    cursor.execute(
                        "SELECT count(*) FROM pg_sleep(0.02), pg_locks "
                        "WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                    )
                    if cursor.fetchone()[0]:
                        drawn.append(
                            OpenLossAnswer.objects.filter(revision__incident=panels).exists()
                        )
                        break
            return render_forecast_bodies(**options)

        m.patch.setattr(preparation, "render_forecast_bodies", drawing)
        _, message = _sent_after(m.regular(), SLOT, lambda: _answer(m, stations))

    assert drawn == [False]
    assert "Still out?" not in _body(message)
    assert PANELS_QUESTION in _body(message)
    assert OpenLossAnswer.objects.count() == 2


@contextmanager
def _rewrite_refused() -> Iterator[None]:
    """The database refuses to store an email that no longer asks about the stations."""
    with connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE notifications_notificationdelivery ADD CONSTRAINT question_kept "
            "CHECK (strpos(prepared_message ->> 'body', 'Still out?') > 0) NOT VALID"
        )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE notifications_notificationdelivery DROP CONSTRAINT question_kept"
            )


def _assert_sent_as_composed(m: Morning, fault: Fault, caplog: pytest.LogCaptureFixture) -> None:
    m.at(PUBLISHED - 12 * HOUR)
    loss = _stations(m)
    _publish(m, loss)
    m.patch.setattr(preparation, "READ_LIMIT", timedelta(milliseconds=200))

    with ExitStack() as faults:

        def act() -> None:
            _answer(m, loss)
            faults.enter_context(fault())

        composed, message = _sent_after(m.regular(), SLOT, act)

    assert STATIONS_QUESTION in composed["body"]
    assert message.body == composed["body"]
    assert message.alternatives[0][0] == composed["html"]
    assert caplog.text.count("notification_open_loss_refresh_failed") == 1


@pytest.mark.usefixtures("application_role")
def test_answers_that_may_not_be_read_send_the_email_as_composed(
    morning: Morning, caplog: pytest.LogCaptureFixture
) -> None:
    _assert_sent_as_composed(morning, partial(revoked, ANSWERS), caplog)


@pytest.mark.parametrize("fault", [partial(locked, ANSWERS), _rewrite_refused])
def test_a_check_that_waits_or_cannot_be_stored_sends_the_email_as_composed(
    morning: Morning, caplog: pytest.LogCaptureFixture, fault: Fault
) -> None:
    _assert_sent_as_composed(morning, fault, caplog)


def test_an_unanswered_question_leaves_the_email_as_composed(morning: Morning) -> None:
    m = morning
    m.at(PUBLISHED - 12 * HOUR)
    _publish(m, _stations(m))
    row = m.regular()

    composed, message = _sent_after(row, SLOT, lambda: None)

    assert STATIONS_QUESTION in _body(message)
    assert row.prepared_message == composed


@pytest.mark.parametrize("fails", [False, True])
def test_a_limited_savepoint_gives_the_transaction_its_former_limit_back(fails: bool) -> None:
    def limit() -> str:
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            return str(cursor.fetchone()[0])

    with transaction.atomic():
        former = limit()
        with (
            pytest.raises(DatabaseError) if fails else nullcontext(),
            limited_savepoint(timedelta(seconds=2)),
            connection.cursor() as cursor,
        ):
            assert limit() == "2s"
            cursor.execute("SELECT 1 / 0" if fails else "SELECT 1")
        assert limit() == former != "2s"
