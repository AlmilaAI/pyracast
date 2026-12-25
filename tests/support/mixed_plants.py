"""Plants of every customer rank with every kind of trouble, for reports over all of them."""

from collections.abc import Callable
from datetime import timedelta
from itertools import product

import pytest

from pyracast.accounts.models import Tenant
from pyracast.metering.models import (
    LookupOutcome,
    MeterCollection,
    MeterIncident,
    MeterRequirement,
    PlantCodeProposal,
)
from pyracast.plants.models import FAILED_VERSIONS, Plant, PlantMethodFacts
from pyracast.regions.models import Region
from pyracast.update_clock import morning_of
from tests.support.customer_ranks import mail_to, only_pyracast_looks
from tests.support.domain import NOW, System
from tests.support.metering import connect
from tests.support.method_email import issue
from tests.support.method_issues import enroll, pending_slot
from tests.support.plant_operations import make_plant
from tests.support.weather_loads import WeatherPlantMeter, weather_feed

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)

type Rank = Callable[[System, Plant], None]
type Trouble = Callable[[System, Plant, pytest.MonkeyPatch], None]


def seen(_system: System, _plant: Plant) -> None:
    pass


def silent(system: System, _plant: Plant) -> None:
    only_pyracast_looks(system)


def silent_but_mailed(system: System, plant: Plant) -> None:
    only_pyracast_looks(system)
    mail_to(plant)


def internal(system: System, _plant: Plant) -> None:
    Tenant.objects.filter(pk=system.tenant.pk).update(is_internal=True)


def code_not_found(_system: System, plant: Plant, _monkeypatch: pytest.MonkeyPatch) -> None:
    PlantCodeProposal.objects.create(
        plant=plant, eic="48W0000000001234", available_at=NOW, outcome=LookupOutcome.NOT_FOUND
    )


def meter_answer_changed(system: System, plant: Plant, _monkeypatch: pytest.MonkeyPatch) -> None:
    provider = WeatherPlantMeter(plant, settlement=True)
    connect(plant, system.admin, provider, identity=provider.identity)
    feed = MeterCollection.objects.get(
        source_kind="realtime_generation", metersubscription__plant=plant
    )
    MeterIncident.objects.create(collection=feed, fault_kind="response_changed", opened_at=NOW)
    MeterRequirement.objects.filter(period__collection=feed, status="pending").update(
        available_at=NOW - HOUR, retry_until=NOW + HOUR, background=False
    )


def weather_stopped(_system: System, plant: Plant, _monkeypatch: pytest.MonkeyPatch) -> None:
    weather_feed(plant, "stopped")


def _enrolled(system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch) -> PlantMethodFacts:
    return enroll(system, plant, monkeypatch, at=NOW - 3 * DAY)


def forecast_overdue(system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    facts = _enrolled(system, plant, monkeypatch)
    issue(facts, NOW.date() - DAY, NOW - 2 * DAY, 10)
    pending_slot(plant, morning_of(NOW), available_at=NOW - HOUR)


def version_failed(system: System, plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    facts = _enrolled(system, plant, monkeypatch)
    issue(
        facts,
        NOW.date() + DAY,
        NOW - HOUR,
        10,
        diagnostics={FAILED_VERSIONS: {"open-blend-v6": "ValueError"}},
    )


RANKS: tuple[Rank, ...] = (seen, silent, silent_but_mailed, internal)
TROUBLES: tuple[Trouble, ...] = (
    code_not_found,
    meter_answer_changed,
    weather_stopped,
    forecast_overdue,
    version_failed,
)


def mixed_plants(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    kinds = tuple(product(TROUBLES, RANKS))
    for number in range(count):
        trouble, rank = kinds[number % len(kinds)]
        system, plant = make_plant(monkeypatch, label=f"{number}")
        Region.objects.filter(pk=plant.region_id).update(latitude=36 + number / 100)
        plant.region.refresh_from_db()
        system.region.refresh_from_db()
        trouble(system, plant, monkeypatch)
        rank(system, plant)
