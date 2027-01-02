import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, connection

from pyracast.background.failures import ItemsFailedError
from pyracast.incidents.models import IncidentRevision, PlantIncident
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import issue_basis
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.production_record import READ_LIMIT
from pyracast.notifications import jobs, preparation, unread_outages
from pyracast.notifications.jobs import pending_notification_ids, process_notification
from pyracast.notifications.models import ForecastUpdates, ReminderSchedule
from pyracast.notifications.models import NotificationDelivery as Delivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.method_outlook import overlay_method_figure
from pyracast.plants.models import MethodIssue, Plant
from pyracast.plants.morning_work import SlotStatus
from tests.support.deferrals import reset_deferrals
from tests.support.delivery_health import health_count
from tests.support.immutable_rows import replace_rows
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, attached_sheet
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.updated_forecast_mail import MINUTE, Morning, lowered_version, mail_plant
from tests.support.updated_forecast_mail import morning as morning

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("application_role"),
]

ISTANBUL = ZoneInfo("Europe/Istanbul")
OUTAGES = "incidents_"
SHORT = f"{READ_LIMIT.seconds}s"
ISSUED = SLOT - 15 * MINUTE
MIDNIGHT = local_day_bounds(TOMORROW, "Europe/Istanbul")[0]
UNCHECKED = {
    "en": "Outage records were last checked at 08:40.",
    "tr": "Kesinti kay\u0131tlar\u0131 en son 08:40 itibar\u0131yla kontrol edildi.",
}
FOLLOWS = {
    "en": "If the forecast changes, a new email follows.",
    "tr": "Tahmin değişirse yeni e-posta gelir.",
}


class WorkerDiedError(BaseException):
    pass


def at(clock: str) -> datetime:
    hour, minute = map(int, clock.split(":"))
    return datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=ISTANBUL)


@contextmanager
def _too_slow(tables: str) -> Iterator[None]:
    """PostgreSQL itself ends every statement that reads the tables."""

    def run(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if f'"{tables}' in sql:
            answer = "SET LOCAL statement_timeout = '50ms'; SELECT pg_sleep(5)"
            return execute(answer, None, many, context)
        return execute(sql, params, many, context)

    with connection.execute_wrapper(run):
        yield


type MailJob = Callable[[int, datetime], bool]


def _dispatch(
    m: Morning,
    first: datetime,
    last: datetime,
    step: timedelta = MINUTE,
    process: MailJob = process_notification,
) -> list[str]:
    """The dispatcher and the mail worker at each step; the clock of each email that left."""
    left = []
    while first <= last:
        m.at(first)
        try:
            due = enqueue_due(first)
        except ItemsFailedError, DatabaseError:
            due = []
        for pk in dict.fromkeys((*due, *pending_notification_ids(first))):
            try:
                sent = process(pk, first)
            except DatabaseError, WorkerDiedError:
                sent = False
            if sent:
                left.append(f"{first.astimezone(ISTANBUL):%H:%M}")
        first += step
    return left


def _publish(m: Morning, power: float = 50, *, partial: bool = False) -> MethodIssue:
    """Issued with the outages recorded by then, as the morning job stores them."""
    row = m.publish(ISSUED, power, partial=partial)
    plant = Plant.objects.get(pk=m.facts.plant_id)
    bounds = local_day_bounds(TOMORROW, "Europe/Istanbul")
    known = overlay_records(plant.pk, *bounds, row.reference_at)
    _, _, scenario = overlay_method_figure(plant, row, 60, row.reference_at, known)
    stored = json.loads(json.dumps({"60": scenario}, cls=DjangoJSONEncoder))
    return stored_again(row, outage_scenarios=stored)


def _late_mails(moment: datetime) -> int:
    return health_count("overdue_notifications", moment)


def _unchecked_mails(moment: datetime) -> int:
    """Read alone: the whole report reads the outages too."""
    window = Window(moment, 5 * MINUTE)
    return listed(check("unchecked_outage_notifications"), window).count()


def _outages_recorded_for_tomorrow() -> list[int] | None:
    return Delivery.objects.get(gate="").tomorrow_overlay_revision_ids


@pytest.mark.parametrize("fault", [revoked, locked])
@pytest.mark.parametrize("stopped", [False, True])
def test_the_email_leaves_as_issued_without_touching_the_outage_tables(
    morning: Morning, fault: Callable[[str], AbstractContextManager[None]], stopped: bool
) -> None:
    m = morning
    issued_with = [m.outage(at("08:00")).revisions.get().pk] if stopped else []
    _publish(m)

    with fault(OUTAGES):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
        assert _outages_recorded_for_tomorrow() is None
        assert _unchecked_mails(at("10:00")) == 1
    assert _dispatch(m, at("10:01"), at("12:30"), 5 * MINUTE) == []

    (message,) = mail.outbox
    body = str(message.body)
    assert UNCHECKED["en"] in body
    assert ("If the outage ends: 100.00 MWh" in body) is stopped
    assert (" 0.00 MWh" in body) is stopped
    assert _outages_recorded_for_tomorrow() == issued_with
    assert _unchecked_mails(at("12:30")) == 0


def test_nothing_reads_the_outages_again_from_the_failed_check_to_the_sent_email(
    morning: Morning,
) -> None:
    m = morning

    def metered(issue: MethodIssue, **_: object) -> None:
        IncidentRevision.objects.filter(incident__plant_id=issue.plant_id).exists()

    m.patch.setattr(issue_basis, "latest_usable_production_day", metered)
    m.outage(at("08:00"))
    _publish(m)
    assert Plant.objects.get(pk=m.facts.plant_id).forecast_updates_dirty_since is not None
    read = preparation.read_outages
    reads: list[str] = []

    def checked(delivery: Delivery, now: datetime) -> None:
        try:
            read(delivery, now)
        finally:
            reads.clear()

    def watch(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if f'"{OUTAGES}' in sql:
            reads.append(sql)
        return execute(sql, params, many, context)

    m.patch.setattr(unread_outages, "read_outages", checked)
    with revoked(OUTAGES), connection.execute_wrapper(watch):
        assert _dispatch(m, SLOT, at("09:06"), 3 * MINUTE) == ["09:06"]
    assert reads == []
    assert "; the update was not completed." in str(mail.outbox[0].body)


def test_a_stop_ended_during_the_fault_follows_as_an_update(morning: Morning) -> None:
    m = morning
    stop = m.outage(at("08:00"))
    _publish(m)
    m.cancel(stop, at("08:50"))

    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("10:30"), 3 * MINUTE) == ["09:06"]
    assert " 0.00 MWh" in str(mail.outbox[0].body)
    (left,) = _dispatch(m, at("10:35"), at("11:00"))

    assert left <= "10:45"
    assert "100.00 MWh" in str(mail.outbox[1].body)


@pytest.mark.parametrize("switched_off", [False, True])
def test_the_alarm_for_unchecked_outages_ends_with_the_first_read_after_the_last_update_time(
    morning: Morning, switched_off: bool
) -> None:
    m = morning
    _publish(m)
    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("16:00"), 3 * MINUTE) == ["09:06"]
        assert _unchecked_mails(at("16:00")) == 1
    if switched_off:
        ReminderSchedule.objects.update(enabled=False)
    assert _dispatch(m, at("16:01"), at("16:20")) == []
    assert _unchecked_mails(at("16:20")) == 0


def test_the_alarm_for_unchecked_outages_ends_when_the_next_email_is_due(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
    assert _unchecked_mails(SLOT + timedelta(days=1) - MINUTE) == 1
    assert _unchecked_mails(SLOT + timedelta(days=1)) == 0


@pytest.mark.parametrize(("back", "language"), [("10:00", "tr"), ("11:30", "en"), ("23:55", "en")])
def test_the_stored_forecast_leaves_once_while_the_outages_cannot_be_read(
    morning: Morning, back: str, language: str
) -> None:
    m = morning
    m.configure(ISSUED, language=language)
    issued = _publish(m)

    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at(back), 3 * MINUTE) == ["09:06"]
    assert _dispatch(m, at(back), max(at("12:30"), at(back)), 5 * MINUTE) == []

    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    body = str(message.body)
    assert body.count(UNCHECKED[language]) == 1
    for said in (body, str(message.alternatives[0][0])):
        assert f"{UNCHECKED[language]} {FOLLOWS[language]}" in said
    assert UNCHECKED[language] in [cell.value for cell in attached_sheet(message)["A"]]
    assert ("100.00 MWh" if language == "en" else "100,00 MWh") in body
    row = Delivery.objects.get()
    assert (row.gate, row.status, row.method_issue_id) == ("", "sent", issued.pk)


def test_an_outage_left_out_is_never_called_included_beside_it(morning: Morning) -> None:
    m = morning
    m.outage(at("08:00"), effect="unknown")
    _publish(m)
    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]

    (message,) = mail.outbox
    assert isinstance(message, EmailMultiAlternatives)
    cells = " ".join(str(cell.value) for cell in attached_sheet(message)["A"] if cell.value)
    for said in (str(message.body), str(message.alternatives[0][0]), cells):
        assert "outage of unknown effect is not included." in said
        assert UNCHECKED["en"] in said
        assert "ncludes" not in said


def test_a_high_level_does_not_hold_the_email_while_the_outages_cannot_be_read(
    morning: Morning,
) -> None:
    levels = {"icon_global": 1.3, "gfs_global": 1.3}
    stored_again(
        _publish(morning), diagnostics={"method": {"levels": levels}, "equipment_out": True}
    )
    with revoked(OUTAGES):
        assert _dispatch(morning, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
    assert "Production is higher than the recorded outage allows." in str(mail.outbox[0].body)


@pytest.mark.parametrize("updates", list(ForecastUpdates))
def test_a_stop_entered_after_the_forecast_follows_as_an_update_once_it_can_be_read(
    morning: Morning, updates: str
) -> None:
    m = morning
    ReminderSchedule.objects.update(updates=updates)
    _publish(m)
    m.outage(at("08:50"))

    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("10:30"), 3 * MINUTE) == ["09:06"]
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert FOLLOWS["en"] in str(mail.outbox[0].body)
    (left,) = _dispatch(m, at("10:35"), at("11:00"))

    assert left <= "10:45"
    body = str(mail.outbox[1].body)
    assert FOLLOWS["en"] not in body
    assert "replaces the 09:06 email." in body
    assert " 0.00 MWh" in body
    assert UNCHECKED["en"] not in body


@pytest.mark.parametrize(
    ("due", "partial", "said"),
    [
        pytest.param("16:00", False, "", id="after-the-last-update"),
        pytest.param("09:00", True, "If it is completed by", id="incomplete"),
    ],
)
def test_the_unchecked_email_promises_another_only_where_one_can_follow_and_only_once(
    morning: Morning, due: str, partial: bool, said: str
) -> None:
    _publish(morning, partial=partial)
    with revoked(OUTAGES):
        assert len(_dispatch(morning, at(due), at(due) + 30 * MINUTE, 3 * MINUTE)) == 1

    body = str(mail.outbox[0].body)
    assert UNCHECKED["en"] in body
    assert FOLLOWS["en"] not in body
    assert said in body


def test_the_unchecked_email_leaves_out_today_and_dates_its_line_by_tomorrows_forecast(
    morning: Morning,
) -> None:
    m = morning
    issue(m.facts, TODAY, ISSUED - timedelta(days=1), 30)
    lowered_version(_publish(m), at("08:50"))
    compose = preparation.compose
    composed: list[datetime] = []

    def recorded(delivery: Delivery, now: datetime, **options: Any) -> Any:
        prepared = compose(delivery, now, **options)
        composed.append(now)
        return prepared

    m.patch.setattr(preparation, "compose", recorded)
    with revoked(OUTAGES):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
    assert composed == [at("09:06")]
    assert _dispatch(m, at("10:01"), at("12:30"), 5 * MINUTE) == []

    (message,) = mail.outbox
    body = str(message.body)
    assert UNCHECKED["en"] in body
    assert "90.00 MWh" in body
    assert "Today" not in body
    assert "60.00" not in body
    assert not any("60.00" in str(cell.value) for cell in attached_sheet(message)["A"])
    assert Delivery.objects.get().today_issue_id is None


def test_outages_that_are_read_too_slowly_do_not_hold_the_email(morning: Morning) -> None:
    m = morning
    _publish(m)
    with _too_slow(OUTAGES):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
    assert UNCHECKED["en"] in str(mail.outbox[0].body)


def _recording(waits: dict[int, list[str]]) -> MailJob:
    """Notes for each delivery the time limit in force at every read of the outages."""

    def recorded(pk: int, now: datetime) -> bool:
        limits = waits.setdefault(pk, [])

        def run(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
            if f'"{OUTAGES}' in sql and '"incidents_partiallosscontradiction"' not in sql:
                session = connection.connection
                (limit,) = session.execute("SHOW statement_timeout").fetchone()
                limits.append(limit)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(run):
            return process_notification(pk, now)

    return recorded


def test_plants_due_together_wait_for_the_locked_outages_once(morning: Morning) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        m.outage(at("08:00"))
        _publish(m)

    with locked(OUTAGES):
        for clock, leaves in (("09:00", 0), ("09:06", 2)):
            waits: dict[int, list[str]] = {}
            left = _dispatch(morning, at(clock), at(clock), process=_recording(waits))
            assert len(left) == leaves
            first, second = waits.values()
            assert len(set(first)) == 2
            if not leaves:
                # Its claim found them unread, and no later part of the attempt waits in full again.
                assert first == [first[0], SHORT]
            assert second == [SHORT]

    assert len(mail.outbox) == 2
    for message in mail.outbox:
        assert UNCHECKED["en"] in str(message.body)
    assert _dispatch(morning, at("09:07"), at("12:30"), 5 * MINUTE) == []


def test_a_plant_behind_a_failed_read_gets_its_checked_email_once_the_lock_is_gone(
    morning: Morning,
) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        _publish(m)
    lock = locked(OUTAGES)
    handled: list[int] = []

    def released_after_the_first(pk: int, now: datetime) -> bool:
        sent = process_notification(pk, now)
        if not handled:
            lock.__exit__(None, None, None)
        handled.append(pk)
        return sent

    lock.__enter__()
    assert _dispatch(morning, SLOT, SLOT, process=released_after_the_first) == ["09:00"]
    assert len(handled) == 2
    assert len(_dispatch(morning, at("09:01"), at("09:05"))) == 1

    assert len(mail.outbox) == 2
    for message in mail.outbox:
        assert UNCHECKED["en"] not in str(message.body)


def _damage(stop: PlantIncident, **fields: object) -> None:
    record = IncidentRevision.objects.filter(incident=stop, revision=1)
    replace_rows(record, snapshot=record.get().snapshot | fields)


def _process(m: Morning, clock: str, gate: str = "") -> list[str]:
    """One attempt at the plant's email; the time limit of each read of the outages in it."""
    waits: dict[int, list[str]] = {}
    row = Delivery.objects.get(schedule=m.schedule, gate=gate)
    m.at(at(clock))
    with suppress(DatabaseError):
        _recording(waits)(row.pk, at(clock))
    return waits[row.pk]


def test_a_damaged_question_does_not_hide_a_stop_behind_a_failed_read(morning: Morning) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        _publish(m)
    stop = other.outage(at("08:50"))
    other.outage(at("08:52"), previous=stop, title="Renamed")
    # Only the question reads what was recorded before the present revision.
    _damage(stop, starts_at="soon")
    enqueue_due(SLOT)

    with locked(OUTAGES):
        for m in (morning, other):
            _process(m, "09:00")
        _process(morning, "09:06")
    _process(other, "09:06")

    unchecked, checked = (str(message.body) for message in mail.outbox)
    assert UNCHECKED["en"] in unchecked
    assert UNCHECKED["en"] not in checked
    assert " 0.00 MWh" in checked


def test_a_damaged_record_of_one_plant_shortens_no_read_of_another(morning: Morning) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        _publish(m)
    _damage(morning.outage(at("08:50")), effect="none")
    enqueue_due(SLOT)

    _process(morning, "09:00")
    first_limit, *_ = _process(other, "09:00")

    assert first_limit != SHORT
    (message,) = mail.outbox
    assert UNCHECKED["en"] not in str(message.body)


def test_plants_that_wait_for_their_morning_forecast_wait_for_locked_outages_once(
    morning: Morning,
) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        m.outage(at("08:00"))
        _publish(m)
    MethodSlotJob.objects.update(
        status=SlotStatus.RUNNING,
        finished_at=None,
        lease_token=uuid4(),
        lease_expires_at=at("10:00"),
    )
    enqueue_due(SLOT)

    with locked(OUTAGES):
        assert _process(morning, "09:00")[0] != SHORT
        assert _process(other, "09:00") == [SHORT]

    assert set(Delivery.objects.values_list("attempts", flat=True)) == {0}


def test_updates_due_together_wait_for_the_locked_outages_once(morning: Morning) -> None:
    other = mail_plant(morning.patch, label="other")
    for m in (morning, other):
        _publish(m)
    assert len(_dispatch(morning, SLOT, SLOT)) == 2
    for m in (morning, other):
        m.publish(at("10:00"), 45)
    enqueue_due(at("10:00"))

    with locked(OUTAGES):
        assert _process(morning, "10:15", "sale")[0] != SHORT
        assert _process(other, "10:15", "sale") == [SHORT]
    held = Delivery.objects.get(schedule=other.schedule, gate="sale")
    assert (held.status, held.last_error) == ("retry", "mail_preparation_failed")
    assert held.available_at > at("10:15")

    assert len(_dispatch(morning, at("10:16"), at("10:30"))) == 2
    assert all("90.00 MWh" in str(message.body) for message in mail.outbox[2:])


@pytest.mark.parametrize("last", ["12:25", "12:31"])
def test_an_update_without_another_try_in_its_window_while_outages_are_unread_is_over(
    morning: Morning, last: str
) -> None:
    morning.change()

    with locked(OUTAGES):
        for clock in ("10:15", last):
            _process(morning, clock, "sale")

    ended = Delivery.objects.get(gate="sale")
    assert (ended.status, ended.last_error) == ("skipped", "missed_schedule")


def test_one_failed_read_alone_never_sends_the_unchecked_email(morning: Morning) -> None:
    m = morning
    _publish(m)
    with revoked(OUTAGES):
        assert _dispatch(m, at("09:06"), at("09:06")) == []
    assert len(_dispatch(m, at("09:07"), at("09:12"))) == 1
    assert UNCHECKED["en"] not in str(mail.outbox[0].body)


def test_the_alarm_for_a_failed_preparation_stands_while_it_is_tried_again(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    counted: dict[datetime, int] = {}

    def fails(_: Delivery, now: datetime, *__: object) -> None:
        counted[now] = _late_mails(now)
        raise DatabaseError

    with m.patch.context() as fault:
        fault.setattr(jobs, "precompute_production", fails)
        assert _dispatch(m, SLOT, at("09:10")) == []
    assert len(counted) > 2
    assert set(counted.values()) == {0, 1}
    assert all(late == (now > SLOT + 5 * MINUTE) for now, late in counted.items())
    assert len(_dispatch(m, at("09:11"), at("10:00"))) == 1
    assert _late_mails(at("10:00")) == 0


def test_a_damaged_outage_record_does_not_hide_the_stored_forecast(morning: Morning) -> None:
    m = morning
    _publish(m)
    stop = m.outage(at("08:50"))
    record = IncidentRevision.objects.filter(incident=stop)
    intact = record.get().snapshot
    replace_rows(record, snapshot={})

    assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]

    assert _unchecked_mails(at("10:00")) == 1
    assert UNCHECKED["en"] in str(mail.outbox[0].body)
    assert "100.00 MWh" in str(mail.outbox[0].body)
    replace_rows(record, snapshot=intact)
    assert len(_dispatch(m, at("10:01"), at("10:20"))) == 1
    assert " 0.00 MWh" in str(mail.outbox[1].body)
    assert _unchecked_mails(at("10:20")) == 0


def test_no_email_guesses_while_the_forecast_itself_cannot_be_read(morning: Morning) -> None:
    m = morning
    _publish(m)

    with revoked("plants_methodissue"):
        assert _dispatch(m, SLOT, SLOT) == []
    with revoked("plants_methodissue"):
        assert _dispatch(m, SLOT + MINUTE, at("10:34"), 3 * MINUTE) == []
    assert _late_mails(at("10:34")) == 1
    (left,) = _dispatch(m, at("10:35"), at("11:00"))

    assert left <= "10:46"
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert UNCHECKED["en"] not in str(mail.outbox[0].body)
    assert _late_mails(at("11:00")) == 0


def test_the_stored_forecast_leaves_as_issued_once_it_can_be_read_itself(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    with revoked(OUTAGES):
        with revoked("plants_methodissueversion"):
            assert _dispatch(m, SLOT, at("10:00"), 5 * MINUTE) == []
            assert Delivery.objects.get().attempts > 3
        assert len(_dispatch(m, at("10:01"), at("10:15"))) == 1
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert UNCHECKED["en"] in str(mail.outbox[0].body)


def test_a_fault_until_midnight_ends_the_email_only_then(morning: Morning) -> None:
    m = morning
    _publish(m)
    with revoked("plants_methodissue"):
        assert _dispatch(m, SLOT, at("23:30"), 10 * MINUTE) == []
        assert Delivery.objects.get().status == "retry"
        assert _dispatch(m, at("23:31"), MIDNIGHT + 5 * MINUTE) == []
    assert _dispatch(m, MIDNIGHT + 6 * MINUTE, MIDNIGHT + 8 * MINUTE) == []
    # The trigger that keeps shadow forecasts out reads the refused table too, at the latest
    # from its sixth run in a session: then the row can be closed only after the repair.
    assert Delivery.objects.get().status in ("failed", "skipped")
    assert mail.outbox == []


def test_a_failed_readiness_read_does_not_hold_the_email_past_its_fixed_wait(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    with revoked("method_forecasts_methodslotjob"):
        assert _dispatch(m, SLOT, at("10:00"), 3 * MINUTE) == ["09:06"]
    assert "100.00 MWh" in str(mail.outbox[0].body)
    assert UNCHECKED["en"] not in str(mail.outbox[0].body)


@pytest.mark.parametrize(("back", "leaves"), [("11:00", True), ("15:30", False)])
def test_an_update_waits_for_the_outages_and_never_guesses(
    morning: Morning, back: str, leaves: bool
) -> None:
    m = morning
    _publish(m)
    assert _dispatch(m, SLOT, at("09:59"), 5 * MINUTE) == ["09:00"]
    m.publish(at("10:00"), 40)
    assert _dispatch(m, at("10:00"), at("10:10")) == []

    with revoked(OUTAGES):
        assert _dispatch(m, at("10:11"), at(back) - MINUTE, 3 * MINUTE) == []
    left = _dispatch(m, at(back), at(back) + 30 * MINUTE)

    assert len(left) == leaves
    assert Delivery.objects.filter(gate="", status="sent").count() == 1
    if leaves:
        assert "80.00 MWh" in str(mail.outbox[-1].body)
        assert UNCHECKED["en"] not in str(mail.outbox[-1].body)


def test_an_update_refused_its_outages_just_before_sending_leaves_after_the_repair(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    assert _dispatch(m, SLOT, SLOT) == ["09:00"]
    m.publish(at("10:00"), 40)
    precompute = preparation.precompute_production
    refusal = revoked(OUTAGES)
    calls: list[None] = []

    def refused_before_sending(*args: Any) -> Any:
        calls.append(None)
        if len(calls) == 2:
            refusal.__enter__()
        return precompute(*args)

    with m.patch.context() as patch:
        patch.setattr(jobs, "precompute_production", refused_before_sending)
        assert _dispatch(m, at("10:00"), at("10:30"), 5 * MINUTE) == []
    refusal.__exit__(None, None, None)

    (left,) = _dispatch(m, at("10:31"), at("11:00"))
    assert left <= "10:41"
    assert len(mail.outbox) == 2


@pytest.mark.parametrize("died_at", ["09:00", "09:06"])
def test_a_worker_that_dies_during_the_fault_costs_no_email(morning: Morning, died_at: str) -> None:
    m = morning
    _publish(m)
    compose = preparation.compose

    def dies(delivery: Delivery, now: datetime, **options: Any) -> Any:
        if now == at(died_at):
            raise WorkerDiedError
        return compose(delivery, now, **options)

    m.patch.setattr(preparation, "compose", dies)
    with revoked(OUTAGES):
        left = _dispatch(m, SLOT, at("10:30"))
    assert _dispatch(m, at("10:31"), at("12:30"), 5 * MINUTE) == []

    assert len(left) == len(mail.outbox) == 1
    assert UNCHECKED["en"] in str(mail.outbox[0].body)


@pytest.mark.parametrize("readable_again", [False, True])
def test_a_retry_of_the_unchecked_email_checks_the_outages_when_it_can(
    morning: Morning, readable_again: bool
) -> None:
    m = morning
    _publish(m)
    sent: list[EmailMessage] = []

    def refuse_first(message: EmailMessage) -> None:
        sent.append(message)
        if len(sent) == 1:
            raise NotSentError

    refusal = revoked(OUTAGES)
    with replying(refuse_first):
        with refusal:
            assert _dispatch(m, SLOT, at("09:06")) == []
            if not readable_again:
                assert len(_dispatch(m, at("09:07"), at("10:30"))) == 1
        if readable_again:
            assert len(_dispatch(m, at("09:07"), at("10:30"))) == 1

    first, second = sent
    assert UNCHECKED["en"] in str(first.body)
    assert (UNCHECKED["en"] in str(second.body)) is not readable_again


def test_figures_follow_the_notice_of_an_email_that_could_not_be_composed(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("The shared renderer cannot be used.")

    with m.patch.context() as fault:
        fault.setattr(preparation, "render_message", broken)
        assert _dispatch(m, SLOT, at("10:34"), 5 * MINUTE) == ["09:00"]
    notice = str(mail.outbox[0].body)
    assert "This email has no forecast for tomorrow; the latest is in Pyracast." in notice
    assert "being prepared" not in notice
    (left,) = _dispatch(m, at("10:35"), at("11:00"))
    assert left <= "10:46"
    assert "100.00 MWh" in str(mail.outbox[1].body)


def test_no_notice_ends_the_day_once_no_update_can_follow(morning: Morning) -> None:
    m = morning
    _publish(m)

    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("The shared renderer cannot be used.")

    with m.patch.context() as fault:
        fault.setattr(preparation, "render_message", broken)
        assert _dispatch(m, at("16:00"), at("17:00"), 5 * MINUTE) == []
    (left,) = _dispatch(m, at("17:01"), at("17:20"))
    assert left <= "17:12"
    assert "100.00 MWh" in str(mail.outbox[0].body)


def test_an_email_whose_first_scheduling_failed_leaves_by_ten_past_nine(
    morning: Morning,
) -> None:
    m = morning
    _publish(m)
    reset_deferrals(m.patch)
    with revoked("notifications_reminderrecipient"):
        _dispatch(m, SLOT, SLOT)
    (left,) = _dispatch(m, SLOT + MINUTE, SLOT + timedelta(minutes=30))
    assert left < "09:10"


@pytest.mark.parametrize("unavailable", [locked, revoked])
def test_a_planned_stop_today_cannot_hold_mail_on_observations(
    morning: Morning, unavailable: Callable[[str], AbstractContextManager[None]]
) -> None:
    morning.configure(SLOT - timedelta(hours=3))
    morning.publish(ISSUED)
    morning.outage(
        SLOT - timedelta(hours=2), since=SLOT - timedelta(hours=1), until=SLOT + timedelta(hours=1)
    )
    delivery = morning.regular()
    with unavailable("plants_productionobservation"):
        assert process_notification(delivery.pk, SLOT)
    delivery.refresh_from_db()
    assert delivery.status == "sent"
    assert len(mail.outbox) == 1
