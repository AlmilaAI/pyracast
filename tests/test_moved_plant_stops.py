from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.incidents.candidates import ConfirmCandidate
from pyracast.incidents.stop_decisions import proven_stops
from pyracast.plants.models import Plant
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.operations import correct_location
from tests.support.approvals import approve_region
from tests.support.stop_questions import DAY, ISTANBUL, RUNNING, StandingPlant

pytestmark = pytest.mark.django_db(transaction=True)

MONDAY = date(2026, 11, 2)


def move(site: StandingPlant) -> None:
    region = site.system.region
    region.refresh_from_db()
    correct_location(
        Platform(site.system.admin),
        region.pk,
        expected_revision=region.revision,
        latitude=37.0,
        longitude=35.0,
        reason="Wrong pin",
    )
    approve_region(
        site.system.admin,
        region.pk,
        None,
        timezone.now(),
        verified_market_code=False,
    )
    site.plant = Plant.objects.get(pk=site.plant.pk)


@pytest.mark.parametrize("clear_at_the_true_place", [False, True])
def test_a_corrected_location_judges_earlier_stops_by_its_own_light(
    monkeypatch: pytest.MonkeyPatch, settings: Any, clear_at_the_true_place: bool
) -> None:
    site = StandingPlant(monkeypatch, settings)

    def dark_monday(model: str, start: datetime) -> float | None:
        if start.astimezone(ZoneInfo(ISTANBUL)).date() == MONDAY:
            return 0.0
        return site.clear_sky(model, start)

    wrong, true = (
        (dark_monday, site.clear_sky) if clear_at_the_true_place else (site.clear_sky, dark_monday)
    )
    # Light is held by weather point, so the sky set after the move is that of the new point.
    site.sky(wrong)
    for offset in range(3):
        site.clock(site.at(MONDAY + (offset + 1) * DAY, 3))
        site.measure(MONDAY + offset * DAY, range(10, 13) if offset == 0 else ())
        site.judge()
    assert site.verdicts() == ([] if clear_at_the_true_place else ["asked"])

    site.clock(site.at(MONDAY + 3 * DAY, 10))
    move(site)
    site.sky(true)
    site.requests.clear()
    site.judge()
    for offset in range(3, 5):
        site.clock(site.at(MONDAY + (offset + 1) * DAY, 3))
        site.measure(MONDAY + offset * DAY)
        site.judge()

    left_out = [
        stop.span
        for stop in proven_stops(site.plant.pk, site.at(MONDAY, 0), timezone.now(), timezone.now())
    ]
    questions = [(card.starts_at, card.ends_at) for card in site.questions()]
    expected = [(site.at(MONDAY, 10), site.at(MONDAY, 13))] if clear_at_the_true_place else []
    assert (questions, left_out) == (expected, expected)


@pytest.mark.parametrize("stood", [True, False])
def test_a_moved_plant_is_not_asked_again_about_an_answered_stop(
    monkeypatch: pytest.MonkeyPatch, settings: Any, stood: bool
) -> None:
    site = StandingPlant(monkeypatch, settings)
    site.clock(site.at(MONDAY + DAY, 3))
    site.measure(MONDAY, range(10, 13))
    site.judge()
    [card] = site.questions()
    values = {
        "kind": "other",
        "title": "Stop",
        "notes": "",
        "starts_at": card.starts_at,
        "ends_at": card.ends_at,
        "effect": "plant_stopped",
        "stations_out": [],
        "available_dc_mw": None,
    }
    site.review(card, ConfirmCandidate(values) if stood else RUNNING)
    site.clock(site.at(MONDAY + DAY, 10))
    move(site)
    site.judge()
    assert [card.pk for card in site.questions()] == [card.pk]
    card.refresh_from_db()
    assert (card.starts_at, card.ends_at) == (site.at(MONDAY, 10), site.at(MONDAY, 13))
    assert card.review_status != "pending"


def test_only_a_move_with_readings_judges_the_stops_again(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    site = StandingPlant(monkeypatch, settings)
    move(site)
    assert site.marks() == (None, None)

    site.clock(site.at(MONDAY + DAY, 3))
    site.measure(MONDAY)
    site.judge()
    unjudged = site.marks()
    revise_plant(
        Platform(site.system.admin),
        site.system.tenant.pk,
        site.system.region.pk,
        site.plant.pk,
        PlantParameters(production_start=date(2026, 2, 1), name="Plant"),
    )
    assert site.marks() == unjudged
