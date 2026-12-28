"""A job on some stations, entered before its first day."""

from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.models import Membership
from pyracast.change_requests.operations import submit_incident
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.contract import Member
from pyracast.incidents.capacity_in_service import dated_facts_in_service, partial_outages
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import record_open_loss_answer
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.plants.capacity import Row
from pyracast.plants.models import ForecastUpdateState
from tests.support.change_request_boundaries import RequestCase, approve
from tests.support.forecast_replay import (
    HOUR,
    hourly_method,
    replay_plant,
    without_reconcile_time_budget,
)
from tests.support.method_issues import HISTORY_FROM, LIVE_SLOT, VERSION, count_stations
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.station_losses import (
    DAY,
    ELEVEN,
    STATIONS,
    TODAY,
    ZONE,
    mail_line,
    mail_text,
    midnight,
    out,
    resolve,
    scope,
    stations_out,
)
from tests.support.station_losses import plant_day_fixture as plant_day_fixture

pytestmark = pytest.mark.django_db(transaction=True)

TOMORROW = TODAY + DAY
DAY_AFTER = TOMORROW + DAY


def job(read: SeriesReads, first: date, last: date, *stations: int, **values: Any) -> PlantIncident:
    values = {"kind": "maintenance", "notes": "", **values}
    return out(read, first, *stations, ends_at=midnight(last + DAY), **values)


def edit(read: SeriesReads, row: PlantIncident, **values: Any) -> Any:
    recorded = {
        "kind": row.kind,
        "title": row.title,
        "starts_at": row.starts_at.isoformat(),
        "ends_at": row.ends_at and row.ends_at.isoformat(),
        "effect": row.effect,
        "stations_out": row.stations_out,
        "expected_revision": row.revision,
    }
    return read.client.put(
        read.path(f"outages/{row.pk}"), {**recorded, **values}, content_type="application/json"
    )


def answer_not_yet(read: SeriesReads, row: PlantIncident) -> Any:
    return read.client.post(
        read.path(f"outages/{row.pk}/still-open"),
        {"expected_revision": row.revision, "question": "ran_over"},
        content_type="application/json",
    )


def asked(read: SeriesReads, monkeypatch: pytest.MonkeyPatch, at: datetime) -> str | None:
    """The question of the only record, which the page and the mail ask alike."""
    monkeypatch.setattr(timezone, "now", lambda: at)
    [row] = read.read("outages")["results"]
    question: str | None = row["open_loss_question"]
    mailed = [prompt.question for prompt in open_loss_prompts_known_at(read.plant.pk, at, ZONE)]
    assert mailed == ([] if question is None else [question])
    return question


def test_a_job_from_tomorrow_to_the_day_after_reaches_its_forecast_days_and_the_mail(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    replay = replay_plant(monkeypatch, settings)
    days = [LIVE_SLOT.date() + offset * DAY for offset in range(3)]
    count_stations(replay.plant, replay.system.admin, LIVE_SLOT - 5 * DAY, count=STATIONS)
    replay.issue_with(hourly_method(VERSION, None))
    for day in days:
        replay.named_runs(day, (Member.ICON_GLOBAL, Member.GFS), LIVE_SLOT - HOUR)
    replay.morning(LIVE_SLOT)
    read = SeriesReads(replay.system, replay.plant, replay.facts, Client())
    read.client.force_login(replay.system.member)

    def told(at: datetime) -> tuple[list[int], str]:
        replay.at(at)
        states = [
            read.read("forecast", date=day.isoformat(), resolution_minutes=60)["assumed_state"]
            for day in days
        ]
        return [state["stations_in_service"] for state in states], mail_line(read, at)

    assert told(LIVE_SLOT + HOUR) == ([28, 28, 28], "")

    entered = LIVE_SLOT + 2 * HOUR
    replay.outage(
        midnight(days[1]),
        midnight(days[2] + DAY),
        recorded_at=entered,
        effect="stations_out",
        stations_out=[3, 4, 9],
    )
    with without_reconcile_time_budget():
        reconcile_forecast_updates(entered)
    for update in ForecastUpdateState.objects.filter(plant=replay.plant):
        deliver_forecast_update(update.pk, bypass_admission=True)

    in_service, line = told(entered + HOUR)
    assert in_service == [28, 25, 25]
    assert "25/28 istasyon" in line
    assert "beri" not in line


def test_the_days_of_a_job_are_later_read_as_days_with_fewer_stations(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    job(plant_day, TOMORROW, TOMORROW + DAY, 3, 4, 9)
    later = ELEVEN + 20 * DAY
    monkeypatch.setattr(timezone, "now", lambda: later)

    recorded = select_incidents(plant_day.plant.pk, midnight(HISTORY_FROM), later, later)
    facts = dated_facts_in_service(
        (Row(1, HISTORY_FROM, 100, 130, STATIONS),),
        partial_outages(recorded),
        ZONE,
        "net_export",
    )

    assert [(fact.first_day, round(fact.dc_mw, 2)) for fact in facts] == [
        (HISTORY_FROM, 130),
        (TOMORROW, round(130 * 25 / 28, 2)),
        (TOMORROW + 2 * DAY, 130),
    ]


def test_a_job_is_moved_and_cancelled_before_it_begins(plant_day: SeriesReads) -> None:
    row = job(plant_day, TOMORROW, TOMORROW, 3, 4)
    [listed] = plant_day.read("outages")["results"]
    assert (listed["status"], listed["open_loss_question"]) == ("planned", None)

    moved = edit(
        plant_day,
        row,
        starts_at=midnight(TOMORROW + 2 * DAY).isoformat(),
        ends_at=midnight(TOMORROW + 4 * DAY).isoformat(),
    )
    assert moved.status_code == 200, moved.json()
    assert stations_out(plant_day, TOMORROW) == set()
    assert stations_out(plant_day, TOMORROW + 3 * DAY) == {3, 4}

    cancelled = plant_day.client.post(
        plant_day.path(f"outages/{row.pk}/cancel"),
        {"expected_revision": 2},
        content_type="application/json",
    )
    assert cancelled.status_code == 200, cancelled.json()
    assert stations_out(plant_day, TOMORROW + 3 * DAY) == set()


def test_a_running_job_ends_early_or_later_by_its_last_day(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = job(plant_day, TODAY, TODAY + 3 * DAY, 3)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + DAY)
    until_today = edit(plant_day, row, ends_at=midnight(TOMORROW + DAY).isoformat())
    assert (until_today.status_code, until_today.json()["status"]) == (200, "active")
    row.refresh_from_db()
    longer = edit(plant_day, row, ends_at=midnight(TODAY + 6 * DAY).isoformat())
    assert (longer.status_code, longer.json()["status"]) == (200, "active")
    row.refresh_from_db()
    shorter = edit(plant_day, row, ends_at=midnight(TOMORROW).isoformat())
    assert (shorter.status_code, shorter.json()["status"]) == (200, "resolved")
    assert stations_out(plant_day, TODAY) == {3}
    assert stations_out(plant_day, TOMORROW) == set()
    assert asked(plant_day, monkeypatch, ELEVEN + DAY) is None


def test_stations_back_before_their_stated_end_are_reported_by_hour(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = out(plant_day, TODAY, 3, 4, ends_at=midnight(TODAY + 5 * DAY))
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + DAY)

    assert resolve(plant_day, row, ELEVEN + DAY, stations_back=[3]).status_code == 200
    row.refresh_from_db()
    assert (row.stations_out, row.ends_at) == ([4], midnight(TODAY + 5 * DAY))
    answered = resolve(plant_day, row, ELEVEN + DAY)

    assert (answered.status_code, answered.json()["status"]) == (200, "resolved")
    assert stations_out(plant_day, TODAY) == {3, 4}
    assert stations_out(plant_day, DAY_AFTER) == set()
    assert plant_day.read("outages", scope="open_loss")["results"] == []
    assert open_loss_prompts_known_at(plant_day.plant.pk, ELEVEN + 2 * DAY, ZONE) == ()


def test_a_full_stop_planned_for_tomorrow_becomes_a_job_on_some_stations(
    plant_day: SeriesReads,
) -> None:
    stop = job(plant_day, TOMORROW, TOMORROW, effect="plant_stopped")
    assert stop.planned

    changed = edit(plant_day, stop, effect="stations_out", stations_out=[3])

    assert (changed.status_code, changed.json()["planned"]) == (200, False)
    assert stations_out(plant_day, TOMORROW) == {3}


@pytest.mark.parametrize(
    ("values", "field"),
    [
        ({"ends_at": None}, "ends_at"),
        (
            {"starts_at": midnight(TODAY + 16 * DAY), "ends_at": midnight(TODAY + 17 * DAY)},
            "starts_at",
        ),
        ({"starts_at": midnight(TOMORROW) + timedelta(hours=10, minutes=30)}, "starts_at"),
        ({"ends_at": midnight(TOMORROW) + timedelta(hours=15, minutes=15)}, "ends_at"),
    ],
    ids=["no end", "beyond 14 days", "start part hour", "end part hour"],
)
def test_a_job_uses_whole_future_hours_and_begins_within_the_next_fourteen(
    plant_day: SeriesReads, values: dict[str, Any], field: str
) -> None:
    with pytest.raises(DomainError) as refused:
        out(plant_day, TOMORROW, 3, **{"ends_at": midnight(TOMORROW + DAY), **values})
    assert refused.value.field == field
    assert job(plant_day, TODAY + 14 * DAY, TODAY + 14 * DAY, 3).ends_at
    timed = out(
        plant_day,
        TOMORROW,
        3,
        starts_at=midnight(TOMORROW) + 10 * HOUR,
        ends_at=midnight(TOMORROW) + 13 * HOUR,
        kind="maintenance",
    )
    assert (timed.starts_at, timed.ends_at) == (
        midnight(TOMORROW) + 10 * HOUR,
        midnight(TOMORROW) + 13 * HOUR,
    )


def test_a_job_that_may_have_run_over_is_asked_about_once_and_reopened(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = job(plant_day, TOMORROW, TOMORROW + DAY, 3, 4, 9)
    first_morning = ELEVEN + 3 * DAY
    for at in (ELEVEN, ELEVEN + 2 * DAY, midnight(TODAY + 4 * DAY)):
        assert asked(plant_day, monkeypatch, at) is None
    assert asked(plant_day, monkeypatch, first_morning) == "ran_over"
    assert stations_out(plant_day, TODAY + 3 * DAY) == set()
    text = mail_text(plant_day, first_morning).replace("\n", " ")
    assert (
        "3, 4, 9 numaral\u0131 inverter istasyonlar\u0131 bug\u00fcnden itibaren yeniden devrede "
        "say\u0131l\u0131yor. H\u00e2l\u00e2 devre d\u0131\u015f\u0131 m\u0131?"
    ) in text
    [listed] = plant_day.read("outages")["results"]
    assert listed["status"] == "resolved"

    answered = answer_not_yet(plant_day, row)

    assert answered.status_code == 200, answered.json()
    assert (answered.json()["status"], answered.json()["open_loss_question"]) == ("active", None)
    assert answered.json()["open_loss_next_ask_on"] == (TODAY + 10 * DAY).isoformat()
    row.refresh_from_db()
    assert (row.revision, row.ends_at) == (2, None)
    assert stations_out(plant_day, TODAY + 3 * DAY) == {3, 4, 9}
    assert answer_not_yet(plant_day, PlantIncident(pk=row.pk, revision=1)).status_code == 409
    assert OpenLossAnswer.objects.count() == 1


def counted_back(read: SeriesReads, at: datetime) -> list[int | None]:
    """The stations that each line of the mail counts as in service again."""
    prompts = open_loss_prompts_known_at(read.plant.pk, at, ZONE)
    return [prompt.stations_out_count for prompt in prompts if prompt.question == "ran_over"]


def asked_on_the_page(
    read: SeriesReads, monkeypatch: pytest.MonkeyPatch, at: datetime
) -> dict[int, list[int]]:
    """The records Forecast asks about, each with the stations it counts as in service again."""
    monkeypatch.setattr(timezone, "now", lambda: at)
    listed = read.read("outages", scope="open_loss")["results"]
    return {
        row["id"]: row["open_loss_stations_back"]
        for row in listed
        if row["open_loss_question"] == "ran_over"
    }


@pytest.mark.parametrize(
    ("other", "counted", "asked_jobs"),
    [
        pytest.param((TOMORROW, DAY_AFTER, 3, 4), [1], {0: [9]}, id="holds-two"),
        pytest.param((TOMORROW, DAY_AFTER, 3, 4, 9), [], {}, id="holds-all"),
        pytest.param((DAY_AFTER, DAY_AFTER, 3, 4, 9), [], {}, id="begins-again"),
        pytest.param((DAY_AFTER + DAY, DAY_AFTER + DAY, 3), [3], {0: [3, 4, 9]}, id="begins-later"),
        pytest.param(
            (TOMORROW, TOMORROW, 9, 11), [3, 1], {0: [3, 4, 9], 1: [9, 11]}, id="both-ended"
        ),
        pytest.param(
            (TOMORROW, TOMORROW, 4, 9),
            [3],
            {0: [3, 4, 9], 1: [4, 9]},
            id="both-ended-same-stations",
        ),
    ],
)
def test_a_job_that_ended_counts_back_only_the_stations_no_other_record_holds(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    other: tuple[date, date, int],
    counted: list[int],
    asked_jobs: dict[int, list[int]],
) -> None:
    morning = ELEVEN + 2 * DAY
    jobs = [job(plant_day, TOMORROW, TOMORROW, 3, 4, 9), job(plant_day, *other)]

    assert counted_back(plant_day, morning) == counted
    assert asked_on_the_page(plant_day, monkeypatch, morning) == {
        jobs[index].pk: stations for index, stations in asked_jobs.items()
    }
    in_forecast = stations_out(plant_day, TOMORROW) - stations_out(plant_day, DAY_AFTER)
    assert sum(counted) == len(in_forecast)
    assert answer_not_yet(plant_day, jobs[0]).status_code == (200 if counted else 400)


def test_a_reported_return_does_not_hide_the_job_that_may_have_run_over(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    reported = out(plant_day, TODAY - DAY, 4)
    job(plant_day, TOMORROW, TOMORROW, 3, 4)
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + DAY)
    assert resolve(plant_day, reported, ELEVEN + DAY).status_code == 200

    assert counted_back(plant_day, ELEVEN + 2 * DAY) == [2]


def test_less_panel_capacity_holds_no_station(plant_day: SeriesReads) -> None:
    out(plant_day, TODAY, effect="reduced_capacity", available_dc_mw=90.0)
    job(plant_day, TOMORROW, TOMORROW, 3, 4)
    assert counted_back(plant_day, ELEVEN + 2 * DAY) == [2]
    assert stations_out(plant_day, DAY_AFTER) == set()


@pytest.mark.parametrize(
    ("stops", "counted"),
    [
        pytest.param([(-6, 24)], [], id="through-the-day"),
        pytest.param([(0, 6), (6, 24)], [], id="two-in-a-row"),
        pytest.param([(-6, 5)], [2], id="over-before-dawn"),
        pytest.param([(8, 24)], [2], id="from-the-morning"),
    ],
)
def test_no_station_is_back_while_the_plant_stands_since_the_night(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    stops: list[tuple[int, int]],
    counted: list[int],
) -> None:
    ended = job(plant_day, TOMORROW, TOMORROW, 3, 4)
    for first, last in stops:
        out(
            plant_day,
            TOMORROW,
            effect="plant_stopped",
            starts_at=midnight(DAY_AFTER) + first * HOUR,
            ends_at=midnight(DAY_AFTER) + last * HOUR,
        )
    morning = ELEVEN + 2 * DAY
    assert counted_back(plant_day, morning) == counted
    assert set(asked_on_the_page(plant_day, monkeypatch, morning)) == (
        {ended.pk} if counted else set()
    )


def test_more_ended_jobs_take_no_more_queries(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    morning = ELEVEN + 2 * DAY

    def queries() -> int:
        monkeypatch.setattr(timezone, "now", lambda: morning)
        with CaptureQueriesContext(connection) as captured:
            assert counted_back(plant_day, morning)
            assert plant_day.read("outages", scope="open_loss")["results"]
        monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
        return len(captured)

    job(plant_day, TOMORROW, TOMORROW, 1)
    job(plant_day, TOMORROW, DAY_AFTER, 11)
    queries()  # The first request of a session asks more.
    one = queries()
    for station in range(2, 6):
        job(plant_day, TOMORROW, TOMORROW, station)
        job(plant_day, TOMORROW, DAY_AFTER, station + 10)

    assert queries() == one


def test_a_reopened_job_is_next_asked_about_a_week_later(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = job(plant_day, TOMORROW, TOMORROW, 3)
    morning = ELEVEN + 2 * DAY
    monkeypatch.setattr(timezone, "now", lambda: morning)
    record_open_loss_answer(
        *scope(plant_day), incident_id=row.pk, expected_revision=1, question="ran_over"
    )
    assert asked(plant_day, monkeypatch, morning) is None
    assert asked(plant_day, monkeypatch, morning + 6 * DAY) is None
    assert asked(plant_day, monkeypatch, morning + 7 * DAY) == "still_so"


def test_a_stop_ended_at_midnight_and_a_reported_return_are_not_asked_about(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = job(plant_day, TOMORROW, TOMORROW, effect="plant_stopped")
    morning = ELEVEN + 2 * DAY
    assert asked(plant_day, monkeypatch, morning) is None
    assert answer_not_yet(plant_day, stop).json()["code"] == "incident_closed"

    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + DAY)
    back_tomorrow = out(plant_day, TODAY, 3)
    assert resolve(plant_day, back_tomorrow, ELEVEN + DAY).status_code == 200
    back_tomorrow.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: morning)
    assert open_loss_prompts_known_at(plant_day.plant.pk, morning, ZONE) == ()
    assert answer_not_yet(plant_day, back_tomorrow).json()["code"] == "incident_closed"


@pytest.mark.parametrize("approved_after", [timedelta(hours=1), 2 * DAY])
def test_a_members_job_counts_once_approved_also_after_it_began(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    django_user_model: type[User],
    approved_after: timedelta,
) -> None:
    member = django_user_model.objects.create_user("shift-engineer")
    Membership.objects.create(user=member, tenant=plant_day.system.tenant)
    last = TODAY + 5 * DAY
    request = submit_incident(
        *scope(plant_day, member),
        action="create",
        idempotency_key=uuid4(),
        values={
            "kind": "maintenance",
            "title": "",
            "notes": "",
            "starts_at": midnight(TOMORROW),
            "ends_at": midnight(last + DAY),
            "effect": "stations_out",
            "stations_out": [3, 4],
            "available_dc_mw": None,
        },
    )
    assert stations_out(plant_day, TOMORROW) == set()

    monkeypatch.setattr(timezone, "now", lambda: ELEVEN + approved_after)
    approve(RequestCase(plant_day.system, plant_day.plant, member), request)

    assert stations_out(plant_day, TOMORROW) == stations_out(plant_day, last) == {3, 4}
    assert stations_out(plant_day, last + DAY) == set()


def test_two_jobs_that_share_a_station_count_it_once_and_leave_one_in_service(
    plant_day: SeriesReads,
) -> None:
    job(plant_day, TOMORROW, TOMORROW + 2 * DAY, 3, 4)
    job(plant_day, TOMORROW + DAY, TOMORROW + 3 * DAY, 4, 9)
    assert [stations_out(plant_day, TOMORROW + offset * DAY) for offset in range(5)] == [
        {3, 4},
        {3, 4, 9},
        {3, 4, 9},
        {4, 9},
        set(),
    ]
    others = [number for number in range(1, STATIONS + 1) if number not in (3, 4, 9)]
    with pytest.raises(DomainError) as refused:
        job(plant_day, TOMORROW + DAY, TOMORROW + DAY, *others)
    assert (refused.value.code, refused.value.field) == (
        ErrorCode.INVALID_REQUEST,
        "stations_out",
    )


@pytest.mark.parametrize("change", [date(2026, 3, 29), date(2026, 10, 25)])
def test_a_job_over_a_clock_change_covers_the_whole_day(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, change: date
) -> None:
    """Sofia, for its clock changes in the night of the job."""
    zone = "Europe/Sofia"
    region = plant_day.system.region
    type(region).objects.filter(pk=region.pk).update(timezone=zone)
    start, end = local_day_bounds(change, zone)
    monkeypatch.setattr(timezone, "now", lambda: start - 13 * HOUR)

    row = out(plant_day, change, 3, starts_at=start, ends_at=end, kind="maintenance")

    assert (end - start) / HOUR in (23, 25)
    assert [
        (fact.first_day, round(fact.dc_mw))
        for fact in dated_facts_in_service(
            (Row(1, HISTORY_FROM, 100, 140, STATIONS),),
            partial_outages(
                select_incidents(plant_day.plant.pk, start, end, timezone.now()),
            ),
            zone,
            "net_export",
        )
    ] == [(HISTORY_FROM, 140), (change, 135), (change + DAY, 140)]
    monkeypatch.setattr(timezone, "now", lambda: end + 9 * HOUR)
    [listed] = plant_day.read("outages")["results"]
    assert (listed["id"], listed["open_loss_question"]) == (row.pk, "ran_over")


def test_forecast_lists_the_ended_records_that_the_mail_asks_about(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ELEVEN - DAY)
    station_job = job(plant_day, TODAY, TODAY, 3)

    monkeypatch.setattr(timezone, "now", lambda: ELEVEN)
    reported_stop = out(
        plant_day,
        TODAY,
        kind="grid",
        effect="plant_stopped",
        starts_at=ELEVEN - 2 * HOUR,
        ends_at=midnight(TOMORROW),
    )
    person_ended = out(plant_day, TODAY - DAY, 7)
    assert resolve(plant_day, person_ended, ELEVEN).status_code == 200
    estimated = out(plant_day, TODAY, 8, ends_at=midnight(TOMORROW))

    morning = ELEVEN + DAY
    monkeypatch.setattr(timezone, "now", lambda: morning)
    scoped = plant_day.read("outages", scope="open_loss")["results"]
    listed_all = plant_day.read("outages")["results"]
    mailed = open_loss_prompts_known_at(plant_day.plant.pk, morning, ZONE)

    assert {(row["id"], row["open_loss_question"]) for row in scoped} == {
        (station_job.pk, "ran_over"),
        (reported_stop.pk, "ran_over"),
        (estimated.pk, "ran_over"),
    }
    assert person_ended.pk not in {row["id"] for row in scoped}
    assert {row["id"] for row in listed_all} == {
        station_job.pk,
        reported_stop.pk,
        person_ended.pk,
        estimated.pk,
    }
    assert sorted(row["open_loss_question"] for row in scoped) == sorted(
        prompt.question for prompt in mailed
    )
