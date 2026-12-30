from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from html import unescape
from typing import Any

import pytest
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import connection

from pyracast.accounts.authorization import Member
from pyracast.incidents.capacity_timeline import capacity_timeline
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.open_losses import OpenLossQuestionKind
from pyracast.incidents.operations import record_open_loss_answer, save_incident
from pyracast.local_time import local_day_bounds
from pyracast.mail.errors import NotSentError
from pyracast.method_forecasts import assumed_state
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import Row
from pyracast.plants.models import MethodIssue, Plant
from tests.support.forecast_replay import HOUR
from tests.support.invariants import stored_again
from tests.support.method_email import TODAY, TOMORROW
from tests.support.method_email import local_mail as local_mail
from tests.support.notification_transmission import replying
from tests.support.notifications import SLOT, attached_sheet
from tests.support.pinned_losses import pinned
from tests.support.stop_questions import asked_stop
from tests.support.updated_forecast_mail import CHANGE, DUE, MINUTE, Morning, mail_plant
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
PUBLISHED = SLOT - HOUR
LABEL = {"en": "In service: ", "tr": "Devrede: "}
BESIDE_A_STOP = {
    "en": "In service outside the full outage: 26/28 stations, 92.86 MWp (since 8 November)",
    "tr": "Tam kesinti d\u0131ş\u0131nda devrede: 26/28 istasyon, 92,86 MWp "
    "(8 Kas\u0131m tarihinden beri)",
}
OUTAGES_LINK = {"en": "Update outages", "tr": "Kesintileri güncelle"}


def _state_loss(
    morning: Morning,
    since: date,
    *,
    stations: tuple[int, ...] = (),
    panels: float | None = None,
    at: datetime = PUBLISHED - 12 * HOUR,
    until: date | None = None,
) -> PlantIncident:
    morning.at(at)
    return save_incident(
        *_scope(morning),
        kind="inverter",
        title="Private title",
        notes="Private notes",
        starts_at=local_day_bounds(since, "Europe/Istanbul")[0],
        ends_at=until and local_day_bounds(until, "Europe/Istanbul")[1],
        effect="stations_out" if stations else "reduced_capacity",
        stations_out=list(stations),
        available_dc_mw=panels,
    )


def _scope(morning: Morning) -> tuple[Member, int, int, int]:
    system = morning.system
    return (
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        morning.facts.plant_id,
    )


def _answer(morning: Morning, loss: PlantIncident, at: datetime) -> None:
    morning.at(at)
    record_open_loss_answer(
        *_scope(morning),
        incident_id=loss.pk,
        expected_revision=loss.revision,
        question=OpenLossQuestionKind.STILL_SO,
        previous_answer_id=None,
    )


def _publish(
    morning: Morning,
    *losses: PlantIncident,
    at: datetime = PUBLISHED,
    power: float = 50,
    partial: bool = False,
) -> MethodIssue:
    row = pinned(morning.publish(at, power, partial=partial), *losses)
    Plant.objects.filter(pk=row.plant_id).update(forecast_updates_dirty_since=None)
    return row


def _bodies(message: EmailMessage) -> tuple[str, str]:
    assert isinstance(message, EmailMultiAlternatives)
    return str(message.body), unescape(str(message.alternatives[0][0]))


def _cells(message: EmailMessage) -> list[str]:
    return [str(cell.value) for row in attached_sheet(message).iter_rows() for cell in row]


def _workbook_line(message: EmailMessage, language: str = "en") -> str:
    (line,) = [text for text in _cells(message) if LABEL[language] in text]
    return line


def _refuse(message: EmailMessage) -> None:
    raise NotSentError


@pytest.mark.parametrize(
    ("losses", "english", "turkish"),
    [
        pytest.param(
            [(date(2026, 11, 8), (4, 17), None)],
            "26/28 stations, 92.86 MWp (since 8 November)",
            "26/28 istasyon, 92,86 MWp (8 Kas\u0131m tarihinden beri)",
            id="stations",
        ),
        pytest.param(
            [(date(2026, 11, 8), (), 80.0)],
            "80 MWp (since 8 November)",
            "80 MWp (8 Kas\u0131m tarihinden beri)",
            id="panels",
        ),
        pytest.param(
            [(date(2026, 11, 8), (4,), None), (date(2026, 11, 6), (), 80.0)],
            "27/28 stations, 80 MWp",
            "27/28 istasyon, 80 MWp",
            id="different-first-days",
        ),
        pytest.param(
            [(date(2025, 12, 20), (4, 17), None)],
            "26/28 stations, 92.86 MWp (since 20 December 2025)",
            "26/28 istasyon, 92,86 MWp (20 Aral\u0131k 2025 tarihinden beri)",
            id="last-year",
        ),
    ],
)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_mail_of_the_day_a_loss_is_stated_says_what_tomorrow_counts_on(
    morning: Morning,
    losses: list[tuple[date, tuple[int, ...], float | None]],
    english: str,
    turkish: str,
    language: str,
) -> None:
    morning.configure(SLOT - DAY, language=language)
    stated = [
        _state_loss(morning, since, stations=stations, panels=panels, at=PUBLISHED - 2 * HOUR)
        for since, stations, panels in losses
    ]
    _publish(morning, *stated)

    morning.sent()

    (message,) = mail.outbox
    line = LABEL[language] + (english if language == "en" else turkish)
    body, html = _bodies(message)
    total = next(index for index, row in enumerate(body.splitlines()) if "MWh" in row)
    assert body.splitlines()[total + 1] == line
    assert f">{line}<" in html.replace("\xa0", " ")
    assert body.count(LABEL[language]) == html.count(LABEL[language]) == 1
    assert _workbook_line(message, language).endswith(f": {line}")


def test_a_small_plant_reads_its_panels_in_kwp(monkeypatch: pytest.MonkeyPatch) -> None:
    morning = mail_plant(monkeypatch, small=True)
    loss = _state_loss(morning, TODAY, stations=(4, 17), at=PUBLISHED - 2 * HOUR)
    _publish(morning, loss, power=0.005)
    morning.sent()
    line = "In service: 26/28 stations, 46.43 kWp (since 10 November)"
    assert line in _bodies(mail.outbox[-1])[0].splitlines()


@pytest.mark.parametrize("partial", [False, True])
def test_an_incomplete_day_keeps_the_line(morning: Morning, partial: bool) -> None:
    loss = _state_loss(morning, TODAY, stations=(4,), at=PUBLISHED - 2 * HOUR)
    _publish(morning, loss, partial=partial)
    morning.sent()
    body, _ = _bodies(mail.outbox[-1])
    assert ("no daily total is given" in body) is partial
    assert body.count("In service: 27/28 stations, 96.43 MWp (since 10 November)") == 1


def test_the_question_about_every_loss_replaces_the_line_in_the_body_alone(
    morning: Morning,
) -> None:
    first = _state_loss(morning, date(2026, 11, 8), stations=(4,))
    second = _state_loss(morning, date(2026, 11, 6), panels=80)
    _publish(morning, first, second)

    morning.sent()

    (message,) = mail.outbox
    body, html = _bodies(message)
    assert (
        "Inverter station 4 out since 8 Nov 2026, counted as out for tomorrow. Still out?" in body
    )
    assert "Only 80 MWp of panel capacity in service since 6 Nov 2026. Still so?" in body
    assert LABEL["en"] not in body
    assert LABEL["en"] not in html
    assert _workbook_line(message).endswith("In service: 27/28 stations, 80 MWp")


def test_the_line_stays_while_one_of_two_like_losses_is_not_asked_about(morning: Morning) -> None:
    resting = _state_loss(morning, date(2026, 11, 8), stations=(4,))
    asked = _state_loss(morning, date(2026, 11, 8), stations=(17,))
    _answer(morning, resting, PUBLISHED - HOUR)
    _publish(morning, resting, asked)

    morning.sent()

    body, _ = _bodies(mail.outbox[-1])
    assert (
        body.count(
            "Inverter station 17 out since 8 Nov 2026, counted as out for tomorrow. Still out?"
        )
        == 1
    )
    assert "In service: 26/28 stations, 92.86 MWp (since 8 November)" in body.splitlines()


MIDNIGHT, DAY_AFTER = local_day_bounds(TOMORROW, "Europe/Istanbul")


@pytest.mark.parametrize("language", ["en", "tr"])
@pytest.mark.parametrize(
    ("since", "until", "stands_still"),
    [
        pytest.param(TODAY - DAY, None, True, id="stopped-now"),
        pytest.param(TOMORROW, DAY_AFTER, True, id="planned-for-the-day"),
        pytest.param(TOMORROW, MIDNIGHT + 20 * HOUR, True, id="planned-until-dark"),
        pytest.param(TOMORROW, MIDNIGHT + 10 * HOUR, False, id="one-hour-runs"),
    ],
)
def test_no_line_says_what_is_in_service_on_a_day_no_hour_runs(
    morning: Morning, since: date, until: datetime | None, stands_still: bool, language: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    loss = _state_loss(morning, date(2026, 11, 8), stations=(4, 17))
    _answer(morning, loss, PUBLISHED - HOUR)
    morning.outage(PUBLISHED - 11 * HOUR, since=since, until=until)
    _publish(morning, loss)

    morning.sent()

    (message,) = mail.outbox
    total = "0.00 MWh" if stands_still else "50.00 MWh"
    body, html = _bodies(message)
    assert f" {total if language == 'en' else total.replace('.', ',')}" in body
    for said in (body, html.replace("\xa0", " "), "\n".join(_cells(message))):
        assert (BESIDE_A_STOP[language] in said) is not stands_still
        assert LABEL[language] not in said
    asked = {"en": "recorded as stopped since 9 Nov 2026", "tr": "göre santral"}[language]
    assert (asked in body) is (until is None)


@pytest.mark.parametrize(
    ("ended", "english", "turkish", "in_service"),
    [
        pytest.param(
            True,
            "Inverter stations 4, 17 count as in service again from today. Still out?",
            "4, 17 numaral\u0131 inverter istasyonlar\u0131 bug\u00fcnden itibaren yeniden devrede "
            "say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?",
            28,
            id="its-stated-end-has-come",
        ),
        pytest.param(
            False,
            "Inverter stations 4, 17 out since 9 Nov 2026, counted as out for tomorrow. Still out?",
            "4, 17 numaral\u0131 inverter istasyonlar\u0131 9 Kas\u0131m 2026 tarihinden beri "
            "devre d\u0131\u015f\u0131; yar\u0131n\u0131n tahmininde de devre d\u0131\u015f\u0131 "
            "say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?",
            26,
            id="open",
        ),
    ],
)
@pytest.mark.parametrize("language", ["en", "tr"])
def test_the_question_about_a_loss_says_what_the_forecast_counts(
    morning: Morning, ended: bool, english: str, turkish: str, in_service: int, language: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    yesterday = TODAY - DAY
    loss = _state_loss(
        morning,
        yesterday,
        stations=(4, 17),
        at=PUBLISHED - (2 * DAY if ended else 12 * HOUR),
        until=yesterday if ended else None,
    )
    issue = _publish(morning, loss)

    morning.sent()

    counted = assumed_state.assumed_state_for_issue(issue)
    assert counted is not None
    assert counted.stations_in_service == in_service
    question = english if language == "en" else turkish
    body, html = _bodies(mail.outbox[-1])
    assert question in body.splitlines()
    assert question in html.replace("\xa0", " ")
    assert html.count(OUTAGES_LINK[language]) == body.count(OUTAGES_LINK[language]) == 1


def test_the_question_whether_a_job_ran_over_does_not_replace_the_line(morning: Morning) -> None:
    yesterday = TODAY - DAY
    job = _state_loss(morning, yesterday, stations=(17,), at=PUBLISHED - 2 * DAY, until=yesterday)
    resting = _state_loss(morning, yesterday, stations=(4,))
    _answer(morning, resting, PUBLISHED - HOUR)
    _publish(morning, resting, job)

    morning.sent()

    body, _ = _bodies(mail.outbox[-1])
    asked = "Inverter station 17 counts as in service again from today. Still out?"
    assert asked in body
    assert "In service: 27/28 stations, 96.43 MWp" in body.splitlines()


@pytest.mark.parametrize(
    ("language", "asked", "from_tomorrow"),
    [
        (
            "en",
            "Inverter station 9 counts as in service again from today. Still out?",
            "2 inverter stations count as in service again from tomorrow.",
        ),
        (
            "tr",
            "9 numaral\u0131 inverter istasyonu bugünden itibaren yeniden devrede "
            "say\u0131l\u0131yor. Hâlâ devre d\u0131ş\u0131 m\u0131?",
            "2 inverter istasyonu yar\u0131ndan itibaren yeniden devrede say\u0131l\u0131yor.",
        ),
    ],
)
def test_the_mail_counts_a_station_back_on_the_day_its_last_record_ends(
    morning: Morning, language: str, asked: str, from_tomorrow: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    yesterday, entered = TODAY - DAY, PUBLISHED - 2 * DAY
    ended = _state_loss(morning, yesterday, stations=(3, 4, 9), at=entered, until=yesterday)
    held = _state_loss(morning, yesterday, stations=(3, 4), at=entered, until=TODAY)
    _publish(morning, ended, held)

    morning.sent()

    body, html = _bodies(mail.outbox[-1])
    text = " ".join(body.split())
    assert text.count(asked) == html.replace("\xa0", " ").count(asked) == 1
    assert from_tomorrow in text


def test_a_question_about_a_full_stop_does_not_replace_the_line(morning: Morning) -> None:
    loss = _state_loss(morning, date(2026, 11, 8), stations=(4, 17))
    _answer(morning, loss, PUBLISHED - HOUR)
    dusk = local_day_bounds(TODAY - DAY, "Europe/Istanbul")[0] + 17 * HOUR
    asked_stop(Plant.objects.get(pk=morning.facts.plant_id), dusk - 3 * HOUR, dusk)
    _publish(morning, loss)

    morning.sent()

    (message,) = mail.outbox
    lines = _bodies(message)[0].splitlines()
    assert "In service: 26/28 stations, 92.86 MWp (since 8 November)" in lines
    assert any("The plant produced nothing yesterday from 14:00" in line for line in lines)
    assert _workbook_line(message)


@pytest.mark.parametrize("answered", [False, True])
def test_on_a_retry_the_line_takes_the_place_of_an_answered_question(
    morning: Morning, answered: bool
) -> None:
    loss = _state_loss(morning, date(2026, 11, 8), stations=(4, 17))
    _publish(morning, loss)
    row = morning.regular()
    with replying(_refuse):
        assert not process_notification(row.pk, SLOT)
    row.refresh_from_db()
    frozen = row.prepared_message
    assert frozen is not None
    question = (
        "Inverter stations 4, 17 out since 8 Nov 2026, counted as out for tomorrow. Still out?"
    )
    assert question in frozen["body"]
    for part in (frozen["body"], frozen["html"]):
        assert part.count("© 2024-6 Google LLC") == 1
    if answered:
        _answer(morning, loss, SLOT + MINUTE)
    retry_at = max(row.available_at, SLOT + 2 * MINUTE)
    morning.at(retry_at)

    with _state_reads("SELECT 1 / 0", morning.patch) as reads:
        assert process_notification(row.pk, retry_at)

    assert reads
    (message,) = mail.outbox
    body, html = _bodies(message)
    line = "In service: 26/28 stations, 92.86 MWp (since 8 November)"
    for part in (body, html):
        assert part.count("© 2024-6 Google LLC") == 1
        assert "https://pyracast.app/data-sources/" in part
    if answered:
        assert question not in body
        assert line in body.splitlines()
        assert line in html.replace("\xa0", " ")
    else:
        assert body == frozen["body"]
        assert html == unescape(frozen["html"])
    assert _workbook_line(message).endswith(line)


@contextmanager
def _state_reads(answer: str, patch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """The database itself runs `answer` for every statement that reads the plant state."""
    read: Callable[..., Any] = assumed_state.safe_assumed_state
    reads: list[int] = []

    def run(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        return execute(answer, None, many, context)

    def answered(issue: MethodIssue, **options: Any) -> Any:
        reads.append(issue.pk)
        with connection.execute_wrapper(run):
            return read(issue, **options)

    with patch.context() as own:
        own.setattr(assumed_state, "READ_LIMIT", timedelta(milliseconds=200))
        own.setattr(assumed_state, "safe_assumed_state", answered)
        yield reads


def _due_mail(
    morning: Morning, loss: PlantIncident, *, update: bool
) -> tuple[NotificationDelivery, datetime, MethodIssue]:
    published = _publish(morning, loss)
    if not update:
        return morning.regular(), SLOT, published
    morning.sent()
    published = _publish(morning, loss, at=CHANGE, power=45)
    return morning.update(CHANGE), DUE, published


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param("SELECT 1 / 0", id="refused"),
        pytest.param("SELECT pg_sleep(5)", id="time-limit"),
        pytest.param("SELECT pg_terminate_backend(pg_backend_pid())", id="session-lost"),
        pytest.param("", id="damaged"),
    ],
)
def test_an_unreadable_state_costs_the_mail_only_the_line(
    morning: Morning, caplog: pytest.LogCaptureFixture, update: bool, answer: str
) -> None:
    loss = _state_loss(morning, date(2026, 11, 8), stations=(4, 17))
    _answer(morning, loss, PUBLISHED - HOUR)
    row, at, published = _due_mail(morning, loss, update=update)
    morning.at(at)
    caplog.clear()

    if answer:
        with _state_reads(answer, morning.patch) as reads:
            assert process_notification(row.pk, at)
        assert reads == [published.pk]
    else:
        stored_again(published, inputs={**published.inputs, "facts_sha256": "0" * 64})
        assert process_notification(row.pk, at)

    row.refresh_from_db()
    assert (row.status, row.attempts, row.is_update) == ("sent", 1, update)
    assert row.method_issue_id == published.pk
    assert row.prepared_message is not None
    assert "assumed_state" not in row.prepared_message["report_context"]
    message = mail.outbox[-1]
    body, html = _bodies(message)
    assert ("90.00 MWh" if update else "100.00 MWh") in body
    assert LABEL["en"] not in body
    assert LABEL["en"] not in html
    assert not any(LABEL["en"] in text for text in _cells(message))
    event = "assumed_state_read_failed" if answer else "step=assumed_state"
    assert caplog.text.count(event) == 1


def test_an_update_carries_the_line(morning: Morning) -> None:
    loss = _state_loss(morning, date(2026, 11, 8), stations=(4, 17))
    _answer(morning, loss, PUBLISHED - HOUR)
    row, at, _ = _due_mail(morning, loss, update=True)
    assert process_notification(row.pk, at)
    assert len(mail.outbox) == 2
    for message in mail.outbox:
        line = "In service: 26/28 stations, 92.86 MWp (since 8 November)"
        assert line in _bodies(message)[0].splitlines()
        assert _workbook_line(message).endswith(line)


UPDATE_THE_END = {
    "en": "If the outage will last longer, update its end.",
    "tr": "Kesinti uzayacaksa bitişini güncelleyin.",
}
COUNTS_AGAIN = {"en": " again", "tr": " yeniden "}


def _said_of_an_end(message: EmailMessage, language: str = "en") -> tuple[list[str], list[str]]:
    """The lines of the mail and the notes of its workbook on what counts as in service again."""
    body, html = _bodies(message)
    asked = UPDATE_THE_END[language]
    lines = [line for line in body.splitlines() if asked in line]
    assert html.count(asked) == len(lines)
    for line in lines:
        assert line in html.replace("\xa0", " ")
    assert html.count(OUTAGES_LINK[language]) == body.count(OUTAGES_LINK[language]) <= 1
    assert OUTAGES_LINK[language] in body or not lines
    notes = [text for text in _cells(message) if COUNTS_AGAIN[language] in text]
    return [line.removesuffix(f" {asked}") for line in lines], notes


@pytest.mark.parametrize(
    ("language", "line", "note"),
    [
        (
            "en",
            "2 inverter stations count as in service again from tomorrow.",
            "Wed 11 Nov 2026: 2 inverter stations count as in service again.",
        ),
        (
            "tr",
            "2 inverter istasyonu yar\u0131ndan itibaren yeniden devrede say\u0131l\u0131yor.",
            "11 Kas\u0131m 2026 Çarşamba: 2 inverter istasyonu yeniden devrede "
            "say\u0131l\u0131yor.",
        ),
    ],
)
def test_on_the_last_day_of_a_job_the_mail_says_that_tomorrow_counts_on_its_stations(
    morning: Morning, language: str, line: str, note: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    job = _state_loss(morning, TODAY - DAY, stations=(4, 17), at=PUBLISHED - 2 * DAY, until=TODAY)
    _publish(morning, job)

    morning.sent()

    (message,) = mail.outbox
    assert _said_of_an_end(message, language) == ([line], [note])
    assert LABEL[language] not in _bodies(message)[0]


def test_a_job_that_goes_on_after_tomorrow_ends_without_a_word(morning: Morning) -> None:
    last = TODAY + 10 * DAY
    job = _state_loss(morning, TODAY - DAY, stations=(4, 17), at=PUBLISHED - 2 * DAY, until=last)
    _publish(morning, job)
    morning.sent()
    assert _said_of_an_end(mail.outbox[-1]) == ([], [])


def test_a_station_that_another_record_still_holds_does_not_count_as_back(
    morning: Morning,
) -> None:
    job = _state_loss(morning, TODAY - DAY, stations=(4, 17), at=PUBLISHED - 2 * DAY, until=TODAY)
    held = _state_loss(morning, TODAY - DAY, stations=(17, 20), at=PUBLISHED - 2 * HOUR)
    _publish(morning, job, held)

    morning.sent()

    (message,) = mail.outbox
    lines, _ = _said_of_an_end(message)
    assert lines == ["1 inverter station counts as in service again from tomorrow."]
    assert "In service: 26/28 stations, 92.86 MWp" in _bodies(message)[0]


def test_no_station_is_back_where_a_full_stop_leaves_tomorrow_no_hour(morning: Morning) -> None:
    job = _state_loss(morning, TODAY - DAY, stations=(4,), at=PUBLISHED - 2 * DAY, until=TODAY)
    morning.outage(PUBLISHED - 11 * HOUR, since=TOMORROW, until=DAY_AFTER)
    _publish(morning, job)
    morning.sent()
    assert _said_of_an_end(mail.outbox[-1]) == ([], [])


@pytest.mark.parametrize(
    ("until", "language", "line", "note"),
    [
        pytest.param(
            MIDNIGHT,
            "en",
            "The plant counts as running again from tomorrow.",
            "Wed 11 Nov 2026: The plant counts as running again from 00:00.",
            id="tonight",
        ),
        pytest.param(
            MIDNIGHT,
            "tr",
            "Santral yar\u0131ndan itibaren yeniden çal\u0131ş\u0131yor say\u0131l\u0131yor.",
            "11 Kas\u0131m 2026 Çarşamba: Santral 00:00 itibar\u0131yla yeniden "
            "çal\u0131ş\u0131yor say\u0131l\u0131yor.",
            id="tonight-tr",
        ),
        pytest.param(
            MIDNIGHT - 7 * HOUR,
            "en",
            "The plant counts as running again from 17:00 today.",
            "Tue 10 Nov 2026: The plant counts as running again from 17:00.",
            id="this-evening",
        ),
        pytest.param(
            MIDNIGHT + 10 * HOUR,
            "en",
            "The plant counts as running again from 10:00 tomorrow.",
            "Wed 11 Nov 2026: The plant counts as running again from 10:00.",
            id="tomorrow",
        ),
        pytest.param(
            MIDNIGHT + 10 * HOUR,
            "tr",
            "Santral yar\u0131n 10:00 itibar\u0131yla yeniden çal\u0131ş\u0131yor "
            "say\u0131l\u0131yor.",
            "11 Kas\u0131m 2026 Çarşamba: Santral 10:00 itibar\u0131yla yeniden "
            "çal\u0131ş\u0131yor say\u0131l\u0131yor.",
            id="tomorrow-tr",
        ),
    ],
)
def test_the_mail_says_from_when_a_stopped_plant_counts_as_running_again(
    morning: Morning, until: datetime, language: str, line: str, note: str
) -> None:
    morning.configure(SLOT - DAY, language=language)
    morning.outage(PUBLISHED - 11 * HOUR, since=TODAY - DAY, until=until)
    _publish(morning)
    morning.sent()
    assert _said_of_an_end(mail.outbox[-1], language) == ([line], [note])


@pytest.mark.parametrize(
    ("stops", "kind"),
    [
        pytest.param([(TODAY, MIDNIGHT + 20 * HOUR)], "grid", id="until-dark"),
        pytest.param([(TODAY, DAY_AFTER)], "grid", id="through-tomorrow"),
        pytest.param([(TODAY, MIDNIGHT), (MIDNIGHT, DAY_AFTER)], "grid", id="another-follows"),
        pytest.param([(TODAY, SLOT - HOUR)], "grid", id="over-before-the-mail"),
        pytest.param([(SLOT + HOUR, SLOT + 6 * HOUR)], "grid", id="not-begun"),
        pytest.param([(TODAY, SLOT + 6 * HOUR)], "price", id="for-the-price"),
    ],
)
def test_the_mail_says_nothing_of_an_end_that_leaves_no_doubt_about_tomorrow(
    morning: Morning, stops: list[tuple[date | datetime, datetime]], kind: str
) -> None:
    for since, until in stops:
        morning.outage(PUBLISHED - 11 * HOUR, since=since, until=until, kind=kind)
    _publish(morning)
    morning.sent()
    assert _said_of_an_end(mail.outbox[-1]) == ([], [])


@pytest.mark.parametrize(
    ("repaired_at", "lines"),
    [
        (SLOT + 3 * HOUR, ["The plant counts as running again from 15:00 today."]),
        (SLOT - HOUR, []),
    ],
    ids=["fault-goes-on", "fault-is-over"],
)
def test_a_stop_for_the_price_hides_no_fault_that_must_end_before_it(
    morning: Morning, repaired_at: datetime, lines: list[str]
) -> None:
    morning.outage(PUBLISHED - 11 * HOUR, since=TODAY, until=repaired_at)
    morning.outage(PUBLISHED - 11 * HOUR, since=repaired_at, until=SLOT + 6 * HOUR, kind="price")
    _publish(morning)
    morning.sent()
    assert _said_of_an_end(mail.outbox[-1])[0] == lines


@pytest.mark.parametrize("longer", [False, True])
def test_an_end_corrected_a_minute_before_the_mail_is_the_one_it_goes_by(
    morning: Morning, longer: bool
) -> None:
    ends = (MIDNIGHT, DAY_AFTER) if longer else (DAY_AFTER, MIDNIGHT)
    stop = morning.outage(PUBLISHED - 11 * HOUR, since=TODAY - DAY, until=ends[0])
    _publish(morning)
    morning.outage(SLOT - MINUTE, previous=stop, since=TODAY - DAY, until=ends[1])
    Plant.objects.update(forecast_updates_dirty_since=None)

    morning.sent()

    lines, _ = _said_of_an_end(mail.outbox[-1])
    assert lines == ([] if longer else ["The plant counts as running again from tomorrow."])


def test_an_update_repeats_that_tomorrow_counts_on_an_end(morning: Morning) -> None:
    job = _state_loss(morning, TODAY - DAY, stations=(4,), at=PUBLISHED - 2 * DAY, until=TODAY)
    row, at, _ = _due_mail(morning, job, update=True)
    assert process_notification(row.pk, at)
    first, update = map(_said_of_an_end, mail.outbox)
    assert first == update
    assert first[0] == ["1 inverter station counts as in service again from tomorrow."]


def test_a_forecast_of_the_first_day_on_record_counts_no_station_as_back() -> None:
    zone = "Europe/Istanbul"
    rows = (Row(1, TOMORROW, 100, 100, 28),)
    recorded = assumed_state._RecordedCapacity(capacity_timeline(rows, (), zone), TOMORROW, zone)
    state = recorded.state_on(TOMORROW)
    assert state is not None
    assert state.stations_back == 0
