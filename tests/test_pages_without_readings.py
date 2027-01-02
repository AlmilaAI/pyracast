from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.conf import LazySettings
from django.test import Client

from pyracast.local_time import local_day_bounds
from tests.support.forecast_replay import (
    DAY,
    FIRST,
    HOUR,
    ReplayPlant,
    fixed_history,
    replay_plant,
)
from tests.support.method_issues import LIVE_SLOT
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.stop_questions import asked_stop

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("application_role"),
]

type Fault = Callable[[], AbstractContextManager[None]]

READINGS = "plants_productionobservation"
METER = "metering_epias"
FAULTS = [
    pytest.param(lambda: revoked(READINGS), id="readings-refused"),
    pytest.param(lambda: locked(READINGS), id="readings-locked"),
    pytest.param(lambda: revoked(METER), id="meter-refused"),
    pytest.param(lambda: locked(METER), id="meter-locked"),
]
CODE = {"code": "40X000000000001R", "registered_name": "Meter"}


class Screens:
    """What the browser of the plant's administrator reads and writes."""

    def __init__(self, replay: ReplayPlant) -> None:
        self.replay = replay
        self.client = Client(raise_request_exception=False)
        self.client.force_login(replay.system.member)
        tenant, region = replay.system.tenant.pk, replay.system.region.pk
        self.workspace = f"/api/tenants/{tenant}/"
        self.plant_path = f"{self.workspace}regions/{region}/plants/{replay.plant.pk}/"

    def read(self, path: str, **query: str) -> dict[str, Any]:
        answer = self.client.get(path, query)
        assert answer.status_code == 200, (path, answer.content)
        return dict(answer.json())

    def site(self) -> dict[str, Any]:
        [site] = self.read(f"{self.workspace}sites/")["results"]
        return dict(site)

    def forecast(self, day: date) -> dict[str, Any]:
        return self.read(f"{self.plant_path}forecast/", date=day.isoformat())

    def outages(self, **query: str) -> list[dict[str, Any]]:
        return list(self.read(f"{self.plant_path}outages/", **query)["results"])

    def write_outage(self, path: str, **values: object) -> dict[str, Any]:
        answer = self.client.post(
            f"{self.plant_path}outages/{path}", values, content_type="application/json"
        )
        assert answer.status_code in (200, 201), answer.content
        return dict(answer.json())


@pytest.fixture
def screens(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Screens:
    replay = replay_plant(monkeypatch, settings)
    replay.register()
    return Screens(replay)


def issued(screens: Screens) -> None:
    replay = screens.replay
    fixed_history(date(2026, 11, 20), 8)
    for day in (date(2026, 11, 24), date(2026, 11, 25)):
        replay.meters(day, kind="realtime_generation", value="20")
    replay.morning(LIVE_SLOT)
    replay.at(LIVE_SLOT + HOUR)


def without_readings(answer: dict[str, Any]) -> dict[str, Any]:
    basis = {**answer["forecast_basis"], "latest_usable_production_day": None}
    return {**answer, "forecast_basis": basis, "readings_unavailable": True}


@pytest.mark.parametrize("fault", [locked, revoked])
def test_link_failure_preserves_forecast_reasons_and_outage_question(
    screens: Screens, settings: LazySettings, fault: Callable[[str], AbstractContextManager[None]]
) -> None:
    settings.PYRACAST_PLANT_LINKS = True
    screens.replay.at(LIVE_SLOT + HOUR)
    asked_stop(screens.replay.plant, LIVE_SLOT - DAY, LIVE_SLOT - DAY + HOUR)
    site = screens.site()
    link = site.pop("link")
    assert link is None
    assert site["plant"]["parameters"]["forecast_reasons"]
    assert site["open_question"]
    with fault("links_device"):
        assert screens.site() == site


@pytest.mark.parametrize("fault", FAULTS)
def test_the_forecast_and_its_basis_open_while_readings_cannot_be_read(
    screens: Screens, fault: Fault
) -> None:
    issued(screens)
    card = asked_stop(screens.replay.plant, LIVE_SLOT - DAY, LIVE_SLOT - DAY + HOUR)
    site, forecast = screens.site(), screens.forecast(FIRST)
    assert site["open_question"] == {"kind": "candidate", "id": card.pk, "effect": None}
    assert forecast["result"]["daylight"]["energy_mwh"] > 0
    assert forecast["forecast_basis"]["latest_usable_production_day"] == "2026-11-25"
    assert forecast["readings_unavailable"] is site["plant"]["readings_unavailable"] is False
    assert site["plant"]["market_code"]

    with fault():
        site_meanwhile, meanwhile = screens.site(), screens.forecast(FIRST)

    assert meanwhile == without_readings(forecast)
    plant = {**site["plant"], "market_code": None, "readings_unavailable": True}
    assert site_meanwhile == {**site, "plant": plant, "open_question": None}
    assert (screens.site(), screens.forecast(FIRST)) == (site, forecast)


@pytest.mark.parametrize("fault", FAULTS)
def test_a_day_without_a_forecast_does_not_guess_why_while_readings_cannot_be_read(
    screens: Screens, fault: Fault
) -> None:
    screens.replay.at(LIVE_SLOT + HOUR)
    reasons = screens.forecast(FIRST)["forecast_reasons"]
    assert reasons
    assert screens.site()["plant"]["parameters"]["forecast_reasons"]

    with fault():
        meanwhile, plant = screens.forecast(FIRST), screens.site()["plant"]

    assert (meanwhile["result"], meanwhile["forecast_reasons"]) == (None, [])
    assert plant["parameters"]["forecast_reasons"] == []
    assert meanwhile["readings_unavailable"] is plant["readings_unavailable"] is True
    assert screens.forecast(FIRST)["forecast_reasons"] == reasons


@pytest.mark.parametrize("fault", FAULTS)
def test_an_outage_is_entered_and_lowers_the_forecast_while_readings_cannot_be_read(
    screens: Screens, fault: Fault
) -> None:
    issued(screens)
    stopped_at: datetime = local_day_bounds(FIRST - DAY, "Europe/Istanbul")[0]

    with fault():
        recorded = screens.write_outage(
            "",
            kind="grid",
            title="",
            notes="",
            starts_at=stopped_at.isoformat(),
            ends_at=None,
            effect="plant_stopped",
            stations_out=[],
        )
        assert [row["id"] for row in screens.outages(scope="open_loss")] == [recorded["id"]]
        assert screens.read(f"{screens.plant_path}outage-candidates/")["results"] == []
        lowered = screens.forecast(FIRST)["outage_scenario"]["result"]["daylight"]
        ended = screens.write_outage(
            f"{recorded['id']}/resolve/",
            expected_revision=recorded["revision"],
            ends_at=(LIVE_SLOT + timedelta(minutes=30)).isoformat(),
        )

    assert lowered["energy_mwh"] == 0
    assert [row["ends_at"] for row in screens.outages()] == [ended["ends_at"]]
