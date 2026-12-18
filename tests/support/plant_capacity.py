import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.plants.capacity import (
    CapacityStation,
    Row,
    assumed_array_for_mounting,
    record_capacity,
)
from pyracast.plants.models import (
    CapacityOrigin,
    MethodIssue,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
    PlantCapacityStation,
    PlantMethodFacts,
)
from tests.support.domain import System
from tests.support.method_issues import neutral_plant, open_point_feed, pending_slot, region_point

MORNING = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
TODAY = MORNING.date()
EARLIEST = date(2025, 10, 23)
STEP = date(2026, 3, 8)
HISTORY = date(2025, 11, 1)
PLANNED = date(2027, 1, 1)


def period(day: date, export: float, panels: float, stations: int | None = None) -> dict[str, Any]:
    return {
        "first_day": day.isoformat(),
        "export_limit_mw": export,
        "dc_capacity_mw": panels,
        "inverter_station_count": stations,
    }


FIRST = period(EARLIEST, 93.01, 121.08)
SECOND = period(STEP, 100, 130.48)
FUTURE = period(PLANNED, 100, 140)


def record_facts(
    system: System,
    plant: Plant,
    periods: list[dict[str, Any]],
    *,
    revision: int = 1,
    recorded_at: datetime = MORNING - timedelta(days=4),
) -> PlantMethodFacts:
    if revision == 1:
        PlantCapacityArray.objects.filter(row__capacity__plant=plant).delete()
        PlantCapacityStation.objects.filter(row__capacity__plant=plant).delete()
        PlantCapacityRow.objects.filter(capacity__plant=plant).delete()
        PlantCapacity.objects.filter(plant=plant).delete()
    previous = PlantCapacityRow.objects.filter(
        capacity__plant=plant, capacity__revision=revision - 1
    )
    entries = {row.first_day: row.entry for row in previous}
    highest = max(entries.values(), default=0)
    rows = []
    for values in periods:
        day = date.fromisoformat(values["first_day"])
        if day not in entries:
            highest += 1
            entries[day] = highest
        count = values["inverter_station_count"]
        rows.append(
            Row(
                entries[day],
                day,
                values["export_limit_mw"],
                values["dc_capacity_mw"],
                count,
                arrays=(assumed_array_for_mounting("tracking"),),
                stations=(
                    tuple(CapacityStation(number=number) for number in range(1, count + 1))
                    if count
                    else ()
                ),
            )
        )
    record_capacity(
        plant,
        rows,
        actor=system.admin,
        origin=CapacityOrigin.SYSTEM,
        revision=revision,
        recorded_at=recorded_at,
    )
    latitude, longitude = region_point(plant)
    return PlantMethodFacts.objects.create(
        latitude=latitude,
        longitude=longitude,
        plant=plant,
        revision=revision,
        recorded_at=recorded_at,
        altitude_m=1000,
        history_from=HISTORY,
        actor=system.admin,
        reason="Record the site's calculation details",
    )


@dataclass(frozen=True)
class CapacitySite:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    client: Client

    @property
    def tenant_url(self) -> str:
        return f"/api/tenants/{self.system.tenant.pk}/"

    @property
    def plants_url(self) -> str:
        return f"{self.tenant_url}regions/{self.system.region.pk}/plants/"

    @property
    def plant_url(self) -> str:
        return f"{self.plants_url}{self.plant.pk}/"

    def save(self, operation: str, revision: int = 1, **values: Any) -> Any:
        return self.client.post(
            f"{self.plant_url}capacity/",
            {"operation": operation, "revision": revision, **values},
            content_type="application/json",
        )


def make_capacity_site(
    monkeypatch: pytest.MonkeyPatch, periods: list[dict[str, Any]], *, label: str = ""
) -> CapacitySite:
    system, plant = neutral_plant(monkeypatch, label=label)
    plant.refresh_from_db()
    facts = record_facts(system, plant, periods)
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    client = Client()
    client.force_login(system.member)
    return CapacitySite(system, plant, facts, client)


@pytest.fixture
def capacity_site(monkeypatch: pytest.MonkeyPatch) -> CapacitySite:
    return make_capacity_site(monkeypatch, [FIRST, SECOND])


def deliver(site: CapacitySite, slot: datetime) -> list[MethodIssue]:
    facts = site.facts
    open_point_feed(facts.latitude, facts.longitude, site.system.region.timezone, facts.recorded_at)
    deliver_method_issue(pending_slot(site.plant, slot).pk)
    return list(
        MethodIssue.objects.filter(plant=site.plant, reference_at=slot).order_by("target_date")
    )


def exported_inputs(site: CapacitySite, slot: datetime) -> str:
    report = StringIO()
    call_command(
        "forecast_method_status",
        "--username",
        site.system.admin.username,
        "--plant-id",
        str(site.plant.pk),
        "--export-inputs",
        slot.isoformat(),
        stdout=report,
    )
    assert json.loads(report.getvalue())["digests_equal"] is True
    return report.getvalue()
