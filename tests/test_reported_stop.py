"""A full stop reported after it began, by someone who says whether it lasts through tomorrow."""

from datetime import date, datetime
from typing import Any
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.change_requests.operations import submit_incident
from pyracast.forecast_method.contract import Member as Weather
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import finish_incident, record_open_loss_answer
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.notifications.jobs import process_notification
from tests.support.change_request_boundaries import RequestCase, approve
from tests.support.forecast_replay import (
    HOUR,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import LIVE_SLOT, VERSION
from tests.support.notifications import SLOT
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.station_losses import (
    DAY,
    ELEVEN,
    TODAY,
    ZONE,
    mail_text,
    midnight,
    out,
    scope,
)
from tests.support.station_losses import plant_day_fixture as plant_day_fixture
from tests.support.updated_forecast_mail import CHANGE, YESTERDAY, Morning
from tests.support.updated_forecast_mail import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)

TRIPPED = ELEVEN - 2 * HOUR
TONIGHT = midnight(TODAY + DAY)
NEXT_MORNING = ELEVEN + DAY
QUESTION = (
    "Santral bugünden itibaren yeniden çal\u0131ş\u0131yor say\u0131l\u0131yor. Hâlâ duruyor mu?"
)


def stop(read: SeriesReads, starts_at: datetime, ends_at: datetime | None) -> PlantIncident:
    return out(
        read, TODAY, kind="grid", effect="plant_stopped", starts_at=starts_at, ends_at=ends_at
    )


def asked(read: SeriesReads, monkeypatch: pytest.MonkeyPatch, at: datetime) -> list[str]:
    """The questions of the page, which the mail of that moment asks alike."""
    monkeypatch.setattr(timezone, "now", lambda: at)
    listed = [row["open_loss_question"] for row in read.read("outages")["results"]]
    questions = [question for question in listed if question is not None]
    mailed = [prompt.question for prompt in open_loss_prompts_known_at(read.plant.pk, at, ZONE)]
    assert mailed == questions
    return questions


def still_stopped(read: SeriesReads, row: PlantIncident) -> Any:
    return read.client.post(
        read.path(f"outages/{row.pk}/still-open"),
        {"expected_revision": row.revision, "question": "ran_over"},
        content_type="application/json",
    )


def test_the_answer_decides_every_forecast_day_and_an_early_return_frees_today(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    days = [LIVE_SLOT.date() + offset * DAY for offset in range(3)]
    replay.issue_with(hourly_method(VERSION, None))
    for day in days:
        replay.named_runs(day, (Weather.ICON_GLOBAL, Weather.GFS), LIVE_SLOT - HOUR)
    replay.morning(LIVE_SLOT)
    read = SeriesReads(replay.system, replay.plant, replay.facts, Client())
    read.client.force_login(replay.system.member)

    def with_the_stop(at: datetime) -> list[float | None]:
        replay.at(at)
        forecasts = [
            read.read("forecast", date=day.isoformat(), resolution_minutes=60) for day in days
        ]
        return [
            (scenario["result"] if (scenario := day["outage_scenario"]) else day["result"])[
                "energy_mwh"
            ]
            for day in forecasts
        ]

    whole = with_the_stop(LIVE_SLOT + HOUR)
    assert all(whole)
    nine = midnight(days[0]) + 9 * HOUR
    reported = nine + HOUR

    lasting = replay.outage(nine, None, recorded_at=reported)
    assert with_the_stop(reported + HOUR) == [0, 0, 0]
    finish_incident(*scope(read), incident_id=lasting.pk, expected_revision=1, cancel=True)

    until_tonight = replay.outage(nine, midnight(days[1]), recorded_at=reported)
    assert with_the_stop(reported + HOUR) == [0, *whole[1:]]
    replay.at(nine + 5 * HOUR)
    finish_incident(
        *scope(read), incident_id=until_tonight.pk, expected_revision=1, ends_at=nine + 4 * HOUR
    )
    today, *later = with_the_stop(nine + 5 * HOUR)
    assert today is not None
    assert whole[0] is not None
    assert 0 < today < whole[0]
    assert later == whole[1:]


def test_the_next_morning_asks_once_whether_the_plant_runs_and_silence_leaves_it_running(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)
    plain = mail_text(plant_day, NEXT_MORNING)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    stop(plant_day, TRIPPED, TONIGHT)

    assert asked(plant_day, monkeypatch, ELEVEN) == []
    assert asked(plant_day, monkeypatch, TONIGHT) == ["ran_over"]
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == ["ran_over"]
    text = mail_text(plant_day, NEXT_MORNING)
    added = [line for line in text.splitlines() if line and line not in plain.splitlines()]
    assert " ".join(added[:-2]) == QUESTION
    assert "/outages/" in added[-1]
    assert [line for line in plain.splitlines() if line not in text.splitlines()] == []

    assert asked(plant_day, monkeypatch, NEXT_MORNING + DAY) == []


def test_a_person_confirms_that_the_plant_runs_as_stated(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = stop(plant_day, TRIPPED, NEXT_MORNING - 2 * HOUR)
    assert asked(plant_day, monkeypatch, NEXT_MORNING - 3 * HOUR) == []
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == ["ran_over"]
    assert "26 Aral\u0131k 2026 09:00" in mail_text(plant_day, NEXT_MORNING).replace("\n", " ")

    confirmed = plant_day.client.post(
        plant_day.path(f"outages/{row.pk}/resolve"),
        {"expected_revision": 1, "ends_at": (NEXT_MORNING - 2 * HOUR).isoformat()},
        content_type="application/json",
    )

    assert confirmed.status_code == 200, confirmed.json()
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == []
    row.refresh_from_db()
    assert (row.revision, row.ends_at) == (1, NEXT_MORNING - 2 * HOUR)


def test_still_stopped_opens_the_record_again(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = stop(plant_day, TRIPPED, TONIGHT)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)

    answered = still_stopped(plant_day, row)

    assert answered.status_code == 200, answered.json()
    assert {name: answered.json()[name] for name in ("status", "ends_at", "planned")} == {
        "status": "active",
        "ends_at": None,
        "planned": False,
    }
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == []
    assert asked(plant_day, monkeypatch, NEXT_MORNING + 7 * DAY) == ["still_so"]


def test_a_stop_that_ended_as_told_or_was_taken_back_is_not_asked_about(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    back_at_two = stop(plant_day, TRIPPED, TONIGHT)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + 4 * HOUR)
    finish_incident(
        *scope(plant_day),
        incident_id=back_at_two.pk,
        expected_revision=1,
        ends_at=ELEVEN + 3 * HOUR,
    )
    entered_twice = stop(plant_day, ELEVEN + 3 * HOUR, TONIGHT)
    finish_incident(
        *scope(plant_day), incident_id=entered_twice.pk, expected_revision=1, cancel=True
    )
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == []


def test_an_open_stop_ended_the_next_morning_at_midnight_is_not_asked_about(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = stop(plant_day, TRIPPED, None)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)
    finish_incident(*scope(plant_day), incident_id=row.pk, expected_revision=1, ends_at=TONIGHT)
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == []


@pytest.mark.parametrize("ends_at", [None, TONIGHT + DAY], ids=["open", "until tonight"])
def test_a_second_stop_the_next_day_answers_the_question_about_the_first(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, ends_at: datetime | None
) -> None:
    first = stop(plant_day, TRIPPED, TONIGHT)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_MORNING)
    stop(plant_day, NEXT_MORNING - HOUR, ends_at)

    listed = {row["id"]: row for row in plant_day.read("outages")["results"]}
    assert listed[first.pk]["open_loss_question"] is None
    assert open_loss_prompts_known_at(plant_day.plant.pk, NEXT_MORNING, ZONE) == ()
    assert still_stopped(plant_day, first).json()["code"] == "incident_closed"
    following = asked(plant_day, monkeypatch, NEXT_MORNING + DAY)
    assert following == (["still_so"] if ends_at is None else ["ran_over"])


@pytest.mark.parametrize(
    "approved_at", [ELEVEN + HOUR, NEXT_MORNING - 3 * HOUR], ids=["same day", "after midnight"]
)
def test_a_members_report_carries_the_answer_also_when_approved_after_midnight(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
    approved_at: datetime,
) -> None:
    member = django_user_model.objects.create_user("shift-engineer")
    Membership.objects.create(user=member, tenant=plant_day.system.tenant)
    request = submit_incident(
        *scope(plant_day, member),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "grid",
            "title": "",
            "notes": "",
            "starts_at": TRIPPED,
            "ends_at": TONIGHT,
            "effect": "plant_stopped",
            "stations_out": [],
            "available_dc_mw": None,
        },
    )
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    approve(RequestCase(plant_day.system, plant_day.plant, member), request)

    assert PlantIncident.objects.get().ends_at == TONIGHT
    assert asked(plant_day, monkeypatch, NEXT_MORNING) == ["ran_over"]


@pytest.mark.parametrize("change", [date(2026, 3, 29), date(2026, 10, 25)])
def test_a_clock_change_moves_neither_the_end_nor_the_question(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, change: date
) -> None:
    """Sofia, for a stop on the day its clocks change."""
    region = plant_day.system.region
    type(region).objects.filter(pk=region.pk).update(timezone="Europe/Sofia")
    start, end = local_day_bounds(change, "Europe/Sofia")
    monkeypatch.setattr(timezone, "now", lambda: start + 12 * HOUR)
    stop(plant_day, start + 10 * HOUR, end)

    monkeypatch.setattr(timezone, "now", lambda: end + 9 * HOUR)

    assert (end - start) / HOUR in (23, 25)
    [listed] = plant_day.read("outages")["results"]
    assert (listed["status"], listed["open_loss_question"]) == ("resolved", "ran_over")


STILL_STOPPED = "The plant counts as running again from today. Still stopped?"


def yesterdays_stop(m: Morning) -> PlantIncident:
    today = local_day_bounds(YESTERDAY + DAY, ZONE)[0]
    row = m.outage(today - 12 * HOUR, since=today - 14 * HOUR, until=today)
    with without_reconcile_time_budget():
        reconcile_forecast_updates(SLOT - HOUR)
    return row


def test_an_update_does_not_ask_again_about_yesterdays_stop(morning: Morning) -> None:
    yesterdays_stop(morning)

    update = morning.change()
    assert STILL_STOPPED in str(mail.outbox[-1].body)
    morning.at(update.preparation_deadline)
    assert process_notification(update.pk, update.preparation_deadline)

    assert len(mail.outbox) == 2
    assert STILL_STOPPED not in str(mail.outbox[-1].body)


def test_the_morning_mail_counts_tomorrow_whole_until_someone_says_it_still_stands(
    morning: Morning,
) -> None:
    m = morning
    row = yesterdays_stop(m)
    m.publish(SLOT - HOUR)
    m.sent()
    first = str(mail.outbox[-1].body)
    assert STILL_STOPPED in first
    assert "100.00 MWh" in first
    assert "full outage" not in first

    m.at(CHANGE)
    record_open_loss_answer(
        Member(m.system.member),
        m.system.tenant.pk,
        m.system.region.pk,
        m.facts.plant_id,
        incident_id=row.pk,
        expected_revision=1,
        question="ran_over",
    )
    update = m.update(CHANGE)
    m.at(update.preparation_deadline)
    assert process_notification(update.pk, update.preparation_deadline)
    second = str(mail.outbox[-1].body)
    assert "0.00 MWh" in second
    assert "Includes the recorded full outage. Without it: 100.00 MWh." in second
    assert STILL_STOPPED not in second
