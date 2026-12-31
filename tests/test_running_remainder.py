"""What still runs of a plant during a recorded loss is judged by the power in service."""

from collections.abc import Callable
from datetime import date
from functools import partial
from typing import Any

import pytest
from django.utils import timezone

from pyracast.incidents.models import PlantIncident, StopDecision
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
