"""What still runs of a plant during a recorded loss is judged by the power in service."""

from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Any

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.incidents.models import PlantIncident, StopDecision
from pyracast.incidents.operations import finish_incident, save_incident
from pyracast.method_forecasts.open_stop_runtime import check_open_stops
from tests.support.outage_records import record_outage
from tests.support.production_changes import edit, write
from tests.support.stop_questions import DAY, LIT, RUNNING, StandingPlant

pytestmark = pytest.mark.django_db(transaction=True)

LOST = date(2026, 10, 5)
# Under a dull sky a tenth of the panels gives less than 2 % of the power of the whole plant.
WEAK_MW = 0.7


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: Any) -> StandingPlant:
    built = StandingPlant(monkeypatch, settings)
    built.clock(built.at(LOST, 9))
    return built


def lose_panels(plant: StandingPlant) -> PlantIncident:
    return record_outage(
        plant.system, plant.plant, plant.at(LOST, 0), None, "reduced_capacity", panels_mw=13
    )


def measure(plant: StandingPlant, day: date, power_mw: Callable[[int], float]) -> None:
    plant.clock(plant.at(day + DAY, 3))
    write(
        plant.system,
        plant.plant,
        [edit(plant.at(day, hour), power_mw(hour)) for hour in range(24)],
    )


def weak(hour: int, *, standing: range = range(0)) -> float:
    return WEAK_MW if hour in LIT and hour not in standing else 0.0


def nothing(_hour: int) -> float:
    return 0.0


def test_a_weak_day_of_what_still_runs_is_no_stop(plant: StandingPlant) -> None:
    lose_panels(plant)
    measure(plant, LOST, weak)
    plant.judge()
    assert (plant.verdicts(), plant.questions()) == ([], [])


def test_a_whole_stop_inside_a_loss_is_still_asked_about(plant: StandingPlant) -> None:
    lose_panels(plant)
    measure(plant, LOST, partial(weak, standing=range(10, 14)))
    plant.judge()
    [question] = plant.questions()
    assert (question.starts_at, question.ends_at) == (plant.at(LOST, 10), plant.at(LOST, 14))


def test_a_loss_recorded_afterwards_takes_the_wrong_question_back(plant: StandingPlant) -> None:
    measure(plant, LOST, weak)
    plant.judge()
    assert len(plant.questions()) == 1
    lose_panels(plant)
    plant.judge()
    assert plant.questions() == []


@pytest.mark.parametrize("settle", ["cancel", "end"])
def test_the_hours_of_a_loss_that_is_taken_back_are_judged_again(
    plant: StandingPlant, settle: str
) -> None:
    loss = lose_panels(plant)
    for offset in range(3):
        measure(plant, LOST + offset * DAY, weak)
    plant.judge()
    assert (plant.verdicts(), plant.questions()) == ([], [])
    back_at = plant.at(LOST + DAY, 0)

    finish_incident(
        Member(plant.system.member),
        plant.system.tenant.pk,
        plant.system.region.pk,
        plant.plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        **({"cancel": True} if settle == "cancel" else {"ends_at": back_at}),
    )

    _, due = plant.marks()
    assert due == timezone.now()
    plant.judge()
    [question] = plant.questions()
    assert question.starts_at == plant.at(LOST if settle == "cancel" else LOST + DAY, LIT[0])


@pytest.mark.parametrize(
    ("change", "judged_from"),
    [
        pytest.param({"ends_at": LOST + 3 * DAY}, None, id="longer"),
        pytest.param({"starts_at": LOST - DAY}, None, id="from-earlier"),
        pytest.param({"available_dc_mw": 5.0}, None, id="more-panels-out"),
        pytest.param({"ends_at": LOST + DAY}, LOST + DAY, id="shorter"),
        pytest.param({"starts_at": LOST + DAY}, LOST, id="from-later"),
        pytest.param({"available_dc_mw": 60.0}, LOST, id="fewer-panels-out"),
        pytest.param({"effect": "plant_stopped", "available_dc_mw": None}, LOST, id="other-loss"),
    ],
)
def test_only_hours_that_a_changed_loss_gives_back_are_judged_and_by_the_light_already_kept(
    plant: StandingPlant, change: dict[str, Any], judged_from: date | None
) -> None:
    loss = record_outage(
        plant.system,
        plant.plant,
        plant.at(LOST, 0),
        plant.at(LOST + 2 * DAY, 0),
        "reduced_capacity",
        panels_mw=13,
    )
    for offset in range(3):
        measure(plant, LOST + offset * DAY, weak)
    plant.sky(lambda _model, _start: 0.0)
    plant.judge()
    assert (plant.verdicts(), plant.marks()) == ([], (None, None))
    requested = len(plant.requests)
    values = {
        "starts_at": LOST,
        "ends_at": LOST + 2 * DAY,
        "effect": "reduced_capacity",
        "available_dc_mw": 13.0,
        **change,
    }

    save_incident(
        Member(plant.system.member),
        plant.system.tenant.pk,
        plant.system.region.pk,
        plant.plant.pk,
        incident_id=loss.pk,
        expected_revision=1,
        kind="fault",
        title="",
        notes="",
        stations_out=[],
        **{
            name: plant.at(value, 0) if name.endswith("_at") else value
            for name, value in values.items()
        },
    )

    since, _ = plant.marks()
    assert since == (None if judged_from is None else plant.at(judged_from, 0))
    plant.judge()
    assert plant.marks() == (None, None)
    assert len(plant.requests) == requested


def test_a_loss_that_had_not_begun_leaves_nothing_to_judge(plant: StandingPlant) -> None:
    planned = record_outage(
        plant.system,
        plant.plant,
        plant.at(LOST + 3 * DAY, 0),
        plant.at(LOST + 4 * DAY, 0),
        "reduced_capacity",
        panels_mw=13,
    )
    before = plant.marks()
    finish_incident(
        Member(plant.system.member),
        plant.system.tenant.pk,
        plant.system.region.pk,
        plant.plant.pk,
        incident_id=planned.pk,
        expected_revision=1,
        cancel=True,
    )
    assert plant.marks() == before


def test_the_meter_ends_a_recorded_stop_once_the_rest_runs_again(plant: StandingPlant) -> None:
    loss = lose_panels(plant)
    plant.clock(plant.at(LOST, 13))
    stop = plant.record(plant.at(LOST, 12), None)
    powers: list[Callable[[int], float]] = [nothing, weak, weak]
    for offset, power in enumerate(powers):
        measure(plant, LOST + offset * DAY, power)
        check_open_stops(timezone.now())
    stop.refresh_from_db()
    loss.refresh_from_db()
    assert (stop.ends_at, loss.ends_at) == (plant.at(LOST + DAY, LIT[0]), None)


def test_zeros_of_a_running_plant_end_where_the_rest_is_measured_again(
    plant: StandingPlant,
) -> None:
    lose_panels(plant)
    measure(plant, LOST, nothing)
    plant.judge()
    [question] = plant.questions()
    plant.review(question, RUNNING)
    measure(plant, LOST + DAY, partial(weak, standing=range(8, 10)))
    plant.judge()
    decision = StopDecision.objects.get(candidate=question)
    assert (decision.ends_at, decision.still_standing) == (plant.at(LOST + DAY, 10), False)
