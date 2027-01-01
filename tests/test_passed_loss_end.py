"""Stations or panels whose stated end has passed while nobody says whether they are back."""

from datetime import date, datetime
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at, site_questions
from pyracast.incidents.operations import finish_incident, save_incident
from tests.support.domain import NOW
from tests.support.forecast_replay import HOUR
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
    resolve,
    scope,
    stations_out,
)
from tests.support.station_losses import plant_day_fixture as plant_day_fixture

pytestmark = pytest.mark.django_db(transaction=True)

END = TODAY + 14 * DAY
PANELS: dict[str, Any] = {"kind": "panels", "effect": "reduced_capacity", "available_dc_mw": 90.0}


def at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def lost(read: SeriesReads, *stations: int, **values: Any) -> PlantIncident:
    return out(read, TODAY, *stations, **{"ends_at": midnight(END), **values})


def questions(read: SeriesReads) -> dict[int, str]:
    """What Forecast asks now, which Outages asks alike."""
    read.client.force_login(read.system.member)
    asked = {}
    for query in ({}, {"scope": "open_loss"}):
        rows = read.read("outages", **query)["results"]
        asked = {row["id"]: row["open_loss_question"] for row in rows if row["open_loss_question"]}
    return asked


def in_plant_list(read: SeriesReads) -> str | None:
    read.client.force_login(read.system.member)
    [site] = read.client.get(f"/api/tenants/{read.system.tenant.pk}/sites/").json()["results"]
    question = site["open_question"]
    return question and str(question["kind"])


def mailed(read: SeriesReads, moment: datetime) -> list[str]:
    return [
        prompt.question.value
        for prompt in open_loss_prompts_known_at(read.plant.pk, moment, ZONE)
        if prompt.question == "ran_over"
    ]


def still_out(read: SeriesReads, row: PlantIncident, **body: Any) -> Any:
    row.refresh_from_db()
    return read.client.post(
        read.path(f"outages/{row.pk}/still-open"),
        {"expected_revision": row.revision, "question": "ran_over", **body},
        content_type="application/json",
    )


@pytest.mark.parametrize(
    ("loss", "ends_at", "first_mails"),
    [
        pytest.param({"stations": (3, 4)}, midnight(END), [14], id="stations"),
        pytest.param({"stations": (3, 4)}, midnight(END) + 10 * HOUR, [14, 15], id="in-the-day"),
        pytest.param(PANELS, midnight(END), [14], id="panels"),
    ],
)
def test_sixty_silent_mornings_ask_each_day_on_the_page_and_each_week_by_mail(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    loss: dict[str, Any],
    ends_at: datetime,
    first_mails: list[int],
) -> None:
    values = dict(loss)
    row = lost(plant_day, *values.pop("stations", ()), ends_at=ends_at, **values)
    on_the_page, in_the_list, by_mail = [], [], []
    for day in range(1, 61):
        morning = ELEVEN + day * DAY
        at(monkeypatch, morning)
        if questions(plant_day) == {row.pk: "ran_over"}:
            on_the_page.append(day)
        if in_plant_list(plant_day) == "ran_over":
            in_the_list.append(day)
        if mailed(plant_day, morning):
            by_mail.append(day)

    assert on_the_page == in_the_list == list(range(14, 61))
    assert by_mail == [*first_mails, 21, 28, 35, 42, 49, 56]

    answered = still_out(plant_day, row)

    assert answered.status_code == 200, answered.json()
    row.refresh_from_db()
    assert row.ends_at is None
    assert questions(plant_day) == {}
    assert in_plant_list(plant_day) is None
    at(monkeypatch, ELEVEN + 67 * DAY)
    assert questions(plant_day) == {row.pk: "still_so"}


def test_still_out_after_forty_days_takes_the_stations_out_of_the_days_since(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = lost(plant_day, 3, 4)
    at(monkeypatch, ELEVEN + 40 * DAY)
    assert stations_out(plant_day, END) == set()
    assert questions(plant_day) == {row.pk: "ran_over"}

    assert still_out(plant_day, row).status_code == 200

    assert stations_out(plant_day, END) == {3, 4}
    assert stations_out(plant_day, TODAY + 41 * DAY) == {3, 4}


def _confirmed(read: SeriesReads, row: PlantIncident) -> None:
    assert resolve(read, row, midnight(END)).status_code == 200


def _cancelled(read: SeriesReads, row: PlantIncident) -> None:
    finish_incident(*scope(read), incident_id=row.pk, expected_revision=1, cancel=True)


def _another_end(read: SeriesReads, row: PlantIncident) -> None:
    save_incident(
        *scope(read),
        incident_id=row.pk,
        expected_revision=1,
        kind=row.kind,
        title=row.title,
        notes=row.notes,
        starts_at=row.starts_at,
        ends_at=midnight(END + 3 * DAY),
        effect=row.effect,
        stations_out=row.stations_out,
        available_dc_mw=None,
    )


def _later_record(read: SeriesReads, _row: PlantIncident) -> None:
    later = out(read, END + 5 * DAY, 3, 4)
    assert resolve(read, later, ELEVEN + 22 * DAY).status_code == 200


@pytest.mark.parametrize("settle", [_confirmed, _cancelled, _another_end, _later_record])
def test_an_answer_ends_the_question_for_good(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, settle: Any
) -> None:
    row = lost(plant_day, 3, 4)
    at(monkeypatch, ELEVEN + 24 * DAY)
    assert questions(plant_day) == {row.pk: "ran_over"}

    settle(plant_day, row)

    for day in (24, 28, 35, 42):
        at(monkeypatch, ELEVEN + day * DAY)
        assert questions(plant_day) == {}
        assert in_plant_list(plant_day) is None
        assert mailed(plant_day, ELEVEN + day * DAY) == []


def test_new_notes_are_no_answer(plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch) -> None:
    row = lost(plant_day, 3, 4)
    at(monkeypatch, ELEVEN + 24 * DAY)
    save_incident(
        *scope(plant_day),
        incident_id=row.pk,
        expected_revision=1,
        kind=row.kind,
        title="Transformer",
        notes="",
        starts_at=row.starts_at,
        ends_at=row.ends_at,
        effect=row.effect,
        stations_out=row.stations_out,
        available_dc_mw=None,
    )
    assert questions(plant_day) == {row.pk: "ran_over"}
    assert mailed(plant_day, ELEVEN + 28 * DAY) == ["ran_over"]


def test_a_second_loss_has_its_own_question_and_the_first_goes_on_without_its_station(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = lost(plant_day, 1, 2, 3)
    at(monkeypatch, ELEVEN + 3 * DAY)
    second = out(plant_day, TODAY + 2 * DAY, 3, 9, ends_at=midnight(END + 6 * DAY))
    at(monkeypatch, ELEVEN + 30 * DAY)
    assert questions(plant_day) == {first.pk: "ran_over", second.pk: "ran_over"}

    answered = still_out(plant_day, first)

    assert answered.status_code == 200, answered.json()
    assert answered.json()["stations_out"] == [1, 2]
    assert questions(plant_day) == {second.pk: "ran_over"}
    assert stations_out(plant_day, TODAY) == {1, 2, 3}
    assert stations_out(plant_day, END - DAY) == {1, 2, 3, 9}
    assert stations_out(plant_day, END + 8 * DAY) == {1, 2}


def _asked_about_the_first_of_two(
    read: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> tuple[PlantIncident, PlantIncident]:
    """Another record holds station 2 until after the end, so the question names station 1."""
    first = lost(read, 1, 2)
    at(monkeypatch, ELEVEN + 3 * DAY)
    second = out(read, TODAY + 2 * DAY, 2, ends_at=midnight(END + 30 * DAY))
    at(monkeypatch, ELEVEN + 20 * DAY)
    [asked] = read.read("outages", scope="open_loss")["results"][-1:]
    assert (asked["id"], asked["open_loss_stations_back"]) == (first.pk, [1])
    return first, second


@pytest.mark.parametrize(
    ("until", "goes_on"),
    [
        pytest.param(None, END + 40 * DAY, id="still-out"),
        pytest.param(midnight(END + 4 * DAY), END + 3 * DAY, id="another-time"),
    ],
)
def test_an_answer_touches_only_the_stations_that_the_question_named(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    until: datetime | None,
    goes_on: date,
) -> None:
    first, second = _asked_about_the_first_of_two(plant_day, monkeypatch)
    _cancelled(plant_day, second)

    body = {} if until is None else {"ends_at": until.isoformat()}
    answered = still_out(plant_day, first, stations=[1], **body)

    assert answered.status_code == 200, answered.json()
    assert answered.json()["stations_out"] == [1]
    assert stations_out(plant_day, END - DAY) == {1, 2}
    assert stations_out(plant_day, goes_on) == {1}
    if until is not None:
        assert stations_out(plant_day, END + 4 * DAY) == set()
    rest = PlantIncident.objects.exclude(pk__in=[first.pk, second.pk]).get()
    assert (rest.stations_out, rest.ends_at) == ([2], midnight(END))
    assert questions(plant_day) == {rest.pk: "ran_over"}


def _told_back(read: SeriesReads, row: PlantIncident, page: str) -> Any:
    """ "No, it is back", as the page sends it, and as one opened before the release does."""
    if page == "older":
        return resolve(read, row, midnight(END))
    return still_out(read, row, stations=[1], ends_at=midnight(END).isoformat())


@pytest.mark.parametrize("page", ["present", "older"])
def test_back_as_stated_confirms_only_the_stations_that_the_question_named(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, page: str
) -> None:
    first, second = _asked_about_the_first_of_two(plant_day, monkeypatch)

    answered = _told_back(plant_day, first, page)

    assert answered.status_code == 200, answered.json()
    assert questions(plant_day) == {}
    plant_day.plant.refresh_from_db()
    assert plant_day.plant.stops_unjudged_since is None
    _cancelled(plant_day, second)
    rest = PlantIncident.objects.exclude(pk__in=[first.pk, second.pk]).get()
    assert (rest.stations_out, rest.ends_at) == ([2], midnight(END))
    assert questions(plant_day) == {rest.pk: "ran_over"}
    assert stations_out(plant_day, END - DAY) == {1, 2}
    assert stations_out(plant_day, END) == set()
    assert still_out(plant_day, rest, stations=[2]).status_code == 200
    assert stations_out(plant_day, END) == {2}


def test_stops_are_looked_for_from_the_hour_at_which_a_station_came_back(
    plant_day: SeriesReads,
) -> None:
    row = out(plant_day, TODAY - 30 * DAY, 3, 4)
    back_at = ELEVEN - 2 * HOUR
    assert resolve(plant_day, row, back_at, stations_back=[3]).status_code == 200
    plant_day.plant.refresh_from_db()
    assert plant_day.plant.stops_unjudged_since == back_at


def test_back_as_stated_leaves_a_station_that_was_let_go_meanwhile_in_question(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _asked_about_the_first_of_two(plant_day, monkeypatch)
    _cancelled(plant_day, second)
    assert _told_back(plant_day, first, "present").status_code == 200
    rest = PlantIncident.objects.exclude(pk__in=[first.pk, second.pk]).get()
    assert (rest.stations_out, questions(plant_day)) == ([2], {rest.pk: "ran_over"})


def test_back_as_stated_confirms_a_whole_record_without_changing_it(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = lost(plant_day, 1)
    at(monkeypatch, ELEVEN + 20 * DAY)
    assert _told_back(plant_day, row, "present").status_code == 200
    row.refresh_from_db()
    assert (row.revision, row.ends_at) == (1, midnight(END))
    assert questions(plant_day) == {}


@pytest.mark.parametrize("until", [None, midnight(END + 4 * DAY)])
def test_an_answer_about_stations_that_another_record_holds_by_now_changes_nothing(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, until: datetime | None
) -> None:
    row = lost(plant_day, 1, 2)
    at(monkeypatch, ELEVEN + 20 * DAY)
    assert questions(plant_day) == {row.pk: "ran_over"}
    out(plant_day, END + 5 * DAY, 1)
    body = {} if until is None else {"ends_at": until.isoformat()}

    answered = still_out(plant_day, row, stations=[1], **body)

    assert answered.status_code == 409
    assert answered.json()["current"]["open_loss_stations_back"] == [2]
    out(plant_day, END + 5 * DAY, 2)
    assert still_out(plant_day, row, stations=[2], **body).status_code == 409
    row.refresh_from_db()
    assert (row.revision, row.stations_out, row.ends_at) == (1, [1, 2], midnight(END))


@pytest.mark.parametrize("until", [None, midnight(END + 40 * DAY)], ids=["still-out", "until"])
def test_only_another_time_waits_for_the_confirmation_of_a_large_change(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, until: datetime | None
) -> None:
    row = lost(plant_day, 3, 4)
    for passed in range(40):
        day = END + passed * DAY
        plant_day.issue((day - NOW.date()).days, issued_at=midnight(day) - 15 * HOUR, power_mw=40)
    at(monkeypatch, ELEVEN + 60 * DAY)
    if until is None:
        assert still_out(plant_day, row, stations=[3, 4]).status_code == 200
        return
    later = {"stations": [3, 4], "ends_at": until.isoformat()}

    asked = still_out(plant_day, row, **later)

    assert asked.status_code == 409
    assert asked.json()["code"] == "outage_update_confirmation_required"
    confirmed = still_out(plant_day, row, **later, confirm_large_update=True)
    assert confirmed.status_code == 200, confirmed.json()
    row.refresh_from_db()
    assert row.ends_at == until
    assert questions(plant_day) == {}


def test_only_a_passed_end_takes_another_time(plant_day: SeriesReads) -> None:
    row = out(plant_day, TODAY - 3 * DAY, 3)
    answered = plant_day.client.post(
        plant_day.path(f"outages/{row.pk}/still-open"),
        {
            "expected_revision": 1,
            "question": "still_so",
            "ends_at": midnight(TODAY).isoformat(),
        },
        content_type="application/json",
    )
    assert answered.status_code == 400
    assert "ends_at" in answered.json()["fields"]


def test_ends_from_before_the_week_of_the_release_stay_unasked(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    at(monkeypatch, ELEVEN - 9 * DAY)
    out(plant_day, TODAY - 9 * DAY, 3, ends_at=midnight(TODAY))
    out(plant_day, TODAY - 9 * DAY, 4, ends_at=midnight(TODAY) + HOUR)
    at(monkeypatch, ELEVEN + 7 * DAY)

    assert [row["stations_out"] for row in plant_day.read("outages", scope="open_loss")["results"]]
    [prompt] = open_loss_prompts_known_at(plant_day.plant.pk, ELEVEN + 7 * DAY, ZONE)
    assert prompt.stations_out == (4,)


@pytest.mark.parametrize("effect", [OutageEffect.PLANT_STOPPED, OutageEffect.GRID_LIMIT])
def test_a_whole_stop_and_a_grid_limit_are_asked_about_for_two_days(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, effect: OutageEffect
) -> None:
    limit = {"grid_limit_mw": 20.0} if effect == OutageEffect.GRID_LIMIT else {}
    ends_at = midnight(END) + 10 * HOUR
    row = lost(plant_day, kind="grid", effect=effect, ends_at=ends_at, **limit)
    asked = []
    for day in (13, 14, 15, 16, 21):
        morning = ELEVEN + day * DAY
        at(monkeypatch, morning)
        assert bool(mailed(plant_day, morning)) == (questions(plant_day) == {row.pk: "ran_over"})
        if mailed(plant_day, morning):
            asked.append(day)
    assert asked == [14, 15]


@pytest.mark.parametrize(
    ("ends_at", "day", "since"),
    [
        (midnight(END), 14, "bugünden itibaren"),
        (midnight(END), 21, "8 Ocak 2027 itibar\u0131yla"),
        (midnight(END) + 10 * HOUR, 21, "8 Ocak 2027 10:00 itibar\u0131yla"),
    ],
)
def test_the_weekly_mail_names_the_day_from_which_the_stations_count(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    ends_at: datetime,
    day: int,
    since: str,
) -> None:
    lost(plant_day, 3, 4, ends_at=ends_at)
    morning = ELEVEN + day * DAY
    at(monkeypatch, morning)
    text = " ".join(mail_text(plant_day, morning).split())
    assert (
        f"3, 4 numaral\u0131 inverter istasyonlar\u0131 {since} yeniden devrede "
        "say\u0131l\u0131yor. Hâlâ devre d\u0131ş\u0131 m\u0131?"
    ) in text


def test_a_year_of_ended_losses_costs_no_more_queries(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    def queries(moment: datetime) -> int:
        at(monkeypatch, moment)
        with CaptureQueriesContext(connection) as captured:
            assert site_questions([plant_day.plant], moment, administrator=True)
            assert mailed(plant_day, moment)
        return len(captured)

    lost(plant_day, 1)
    one = queries(ELEVEN + 21 * DAY)
    for station in range(2, 12):
        at(monkeypatch, ELEVEN)
        lost(plant_day, station)
        at(monkeypatch, ELEVEN + 5 * DAY)
        reported = out(plant_day, TODAY + 4 * DAY, station + 11)
        assert resolve(plant_day, reported, ELEVEN + 5 * DAY).status_code == 200

    assert queries(ELEVEN + 21 * DAY) == one


def test_only_an_administrator_of_the_workspace_is_asked_in_the_plant_list(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost(plant_day, 3)
    morning = ELEVEN + 30 * DAY
    at(monkeypatch, morning)
    assert site_questions([plant_day.plant], morning, administrator=False) == {}
