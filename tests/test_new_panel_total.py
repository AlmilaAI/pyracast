"""Panels in service again in part, and the panels still out once another loss has ended."""

from datetime import date, datetime
from typing import Any

import pytest
from django.utils import timezone

from pyracast.errors import ConflictError, ErrorCode
from pyracast.incidents.capacity_in_service import partial_outages
from pyracast.incidents.capacity_timeline import capacity_timeline
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.incidents.operations import change_panels, finish_incident
from pyracast.plants.capacity import capacity_rows, latest_capacity
from tests.support.forecast_replay import HOUR
from tests.support.series_reads import SeriesReads
from tests.support.series_reads import series_reads_fixture as series_reads_fixture
from tests.support.station_losses import DAY, ELEVEN, TODAY, ZONE, midnight, out, resolve, scope
from tests.support.station_losses import plant_day_fixture as plant_day_fixture

pytestmark = pytest.mark.django_db(transaction=True)

PANELS: dict[str, Any] = {"kind": "panels", "effect": "reduced_capacity", "available_dc_mw": 90.0}


def at(monkeypatch: pytest.MonkeyPatch, moment: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: moment)


def shown(read: SeriesReads, row: PlantIncident) -> dict[str, Any]:
    """The record on the page, whose question the mail of that moment asks alike."""
    listed = {item["id"]: item for item in read.read("outages", scope="open_loss")["results"]}
    asked = {pk for pk, item in listed.items() if item["open_loss_question"]}
    mailed = open_loss_prompts_known_at(read.plant.pk, timezone.now(), ZONE)
    assert len(mailed) == len(asked)
    return dict(listed[row.pk])


def _still_so(read: SeriesReads, row: PlantIncident, previous: int | None) -> Any:
    return read.client.post(
        read.path(f"outages/{row.pk}/still-open"),
        {"expected_revision": row.revision, "question": "still_so", "previous_answer_id": previous},
        content_type="application/json",
    )


def still_so(read: SeriesReads, row: PlantIncident) -> None:
    answered = _still_so(read, row, shown(read, row)["open_loss_answer_id"])
    assert answered.status_code == 200, answered.json()


def panels_in_service(read: SeriesReads, day: date) -> list[float]:
    """The totals of that day's hours, each once, in order."""
    capacity = latest_capacity(read.plant.pk)
    assert capacity is not None
    recorded = select_incidents(read.plant.pk, midnight(day), midnight(day + DAY), timezone.now())
    timeline = capacity_timeline(capacity_rows(capacity), partial_outages(recorded), ZONE)
    totals = [timeline.at(midnight(day) + hour * HOUR).capacity.dc_mw for hour in range(24)]
    return list(dict.fromkeys(totals))


@pytest.mark.parametrize(
    ("stations", "other", "asked"),
    [
        pytest.param((3, 4), {}, "still_so", id="stations"),
        pytest.param((), {**PANELS, "available_dc_mw": 110.0}, "still_so", id="panels"),
        pytest.param((), {"kind": "fault", "effect": "plant_stopped"}, None, id="whole-stop"),
    ],
)
def test_the_end_of_another_loss_asks_about_the_panels_before_their_week_is_over(
    plant_day: SeriesReads,
    monkeypatch: pytest.MonkeyPatch,
    stations: tuple[int, ...],
    other: dict[str, Any],
    asked: str | None,
) -> None:
    at(monkeypatch, ELEVEN - 9 * DAY)
    panels = out(plant_day, TODAY - 9 * DAY, **PANELS)
    at(monkeypatch, ELEVEN)
    second = out(plant_day, TODAY - DAY, *stations, **other)
    still_so(plant_day, panels)
    at(monkeypatch, ELEVEN + DAY)
    assert shown(plant_day, panels)["open_loss_question"] is None

    assert resolve(plant_day, second, ELEVEN + 20 * HOUR).status_code == 200

    assert shown(plant_day, panels)["open_loss_question"] == asked
    if asked:
        still_so(plant_day, panels)
        at(monkeypatch, ELEVEN + 7 * DAY)
        assert shown(plant_day, panels)["open_loss_question"] is None


def test_the_second_answer_of_a_day_rests_the_question_from_its_own_time(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    panels = out(plant_day, TODAY, **PANELS)
    stations = out(plant_day, TODAY, 3, 4)
    morning = ELEVEN + DAY
    at(monkeypatch, morning)
    still_so(plant_day, panels)
    first = shown(plant_day, panels)["open_loss_answer_id"]
    at(monkeypatch, morning + 4 * HOUR)
    assert resolve(plant_day, stations, morning + 3 * HOUR).status_code == 200
    assert shown(plant_day, panels)["open_loss_question"] == "still_so"

    second = morning + 5 * HOUR
    at(monkeypatch, second)
    still_so(plant_day, panels)

    answer = OpenLossAnswer.objects.get(revision__incident=panels)
    assert answer.answered_at == second
    at(monkeypatch, second + HOUR)
    another = out(plant_day, TODAY, 5)
    assert resolve(plant_day, another, second + HOUR).status_code == 200
    assert shown(plant_day, panels)["open_loss_question"] == "still_so"
    before_the_second = _still_so(plant_day, panels, first)
    assert before_the_second.status_code == 409
    assert shown(plant_day, panels)["open_loss_question"] == "still_so"
    still_so(plant_day, panels)
    assert shown(plant_day, panels)["open_loss_question"] is None
    at(monkeypatch, morning + 7 * DAY)
    assert shown(plant_day, panels)["open_loss_question"] == "still_so"


def test_a_cancelled_loss_or_one_that_ended_before_the_answer_asks_nothing_new(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    at(monkeypatch, ELEVEN - 9 * DAY)
    panels = out(plant_day, TODAY - 9 * DAY, **PANELS)
    at(monkeypatch, ELEVEN)
    ended, mistaken = out(plant_day, TODAY - DAY, 3), out(plant_day, TODAY - DAY, 5)
    assert resolve(plant_day, ended, ELEVEN - HOUR).status_code == 200
    still_so(plant_day, panels)
    at(monkeypatch, ELEVEN + DAY)
    finish_incident(*scope(plant_day), incident_id=mistaken.pk, expected_revision=1, cancel=True)
    assert shown(plant_day, panels)["open_loss_question"] is None


@pytest.mark.parametrize("ends_at", [None, midnight(TODAY + 5 * DAY)], ids=["open", "estimated"])
def test_a_new_total_ends_the_record_at_its_hour_and_begins_another(
    plant_day: SeriesReads, monkeypatch: pytest.MonkeyPatch, ends_at: datetime | None
) -> None:
    at(monkeypatch, ELEVEN - 2 * DAY)
    row = out(plant_day, TODAY - 2 * DAY, **PANELS, ends_at=ends_at)
    at(monkeypatch, ELEVEN)

    answered = resolve(plant_day, row, ELEVEN - HOUR, available_dc_mw=110.0)

    assert answered.status_code == 200, answered.json()
    old, new = PlantIncident.objects.order_by("starts_at")
    assert (old.pk, old.ends_at, old.available_dc_mw) == (row.pk, ELEVEN - HOUR, 90.0)
    assert (new.starts_at, new.ends_at, new.available_dc_mw) == (ELEVEN - HOUR, ends_at, 110.0)
    assert new.notes == row.notes
    assert panels_in_service(plant_day, TODAY - DAY) == [90.0]
    assert panels_in_service(plant_day, TODAY) == [90.0, 110.0]
    assert panels_in_service(plant_day, TODAY + DAY) == [110.0]
    at(monkeypatch, ELEVEN + DAY)
    listed = shown(plant_day, new)
    assert listed["open_loss_question"] is None
    if ends_at is None:
        assert listed["open_loss_next_ask_on"] == (TODAY + 7 * DAY).isoformat()


@pytest.mark.parametrize(
    ("stations", "loss", "back_at", "total", "field"),
    [
        pytest.param((), PANELS, ELEVEN, 90.0, "available_dc_mw", id="the-same-total"),
        pytest.param((), PANELS, ELEVEN, 130.48, "available_dc_mw", id="every-panel"),
        pytest.param((), PANELS, ELEVEN, -1.0, "available_dc_mw", id="below-nothing"),
        pytest.param((), PANELS, ELEVEN + HOUR, 110.0, "ends_at", id="an-hour-to-come"),
        pytest.param((), PANELS, midnight(TODAY - DAY), 110.0, "ends_at", id="at-its-start"),
        pytest.param((3, 4), {}, ELEVEN, 110.0, "available_dc_mw", id="stations"),
    ],
)
def test_a_total_that_cannot_follow_the_record_changes_nothing(
    plant_day: SeriesReads,
    stations: tuple[int, ...],
    loss: dict[str, Any],
    back_at: datetime,
    total: float,
    field: str,
) -> None:
    row = out(plant_day, TODAY - DAY, *stations, **loss)

    refused = resolve(plant_day, row, back_at, available_dc_mw=total)

    assert (refused.status_code, set(refused.json()["fields"])) == (400, {field})
    kept = PlantIncident.objects.get()
    assert (kept.revision, kept.ends_at) == (1, None)


def test_a_new_total_waits_for_the_confirmation_of_a_large_change(plant_day: SeriesReads) -> None:
    row = out(plant_day, TODAY - DAY, **PANELS)

    def refuse(*_: object) -> None:
        raise ConflictError(ErrorCode.OUTAGE_UPDATE_CONFIRMATION_REQUIRED)

    def change(**check: Any) -> PlantIncident:
        return change_panels(
            *scope(plant_day),
            incident_id=row.pk,
            expected_revision=1,
            ends_at=ELEVEN,
            available_dc_mw=110.0,
            **check,
        )

    with pytest.raises(ConflictError):
        change(check_impact=refuse)
    assert PlantIncident.objects.get().ends_at is None
    assert change().ends_at == ELEVEN
