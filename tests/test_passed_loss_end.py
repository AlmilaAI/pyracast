"""Stations or panels whose stated end has passed while nobody says whether they are back."""

from datetime import datetime
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at, site_questions
from pyracast.incidents.operations import finish_incident, save_incident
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


def still_out(read: SeriesReads, row: PlantIncident) -> Any:
    row.refresh_from_db()
    return read.client.post(
        read.path(f"outages/{row.pk}/still-open"),
        {"expected_revision": row.revision, "question": "ran_over"},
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
