from datetime import date, timedelta
from typing import Any

import pytest

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
)
from pyracast.plants.models import PlantConfiguration
from tests.support.plant_operations import make_plant

DAY = date(2026, 11, 1)
SAMPLE_EIC = "40X000000000001R"


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> tuple[PlantConfiguration, EpiasConnection]:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    from tests.support.production_changes import provider

    return configuration, provider(system, plant)


def acquisition(
    source: tuple[PlantConfiguration, EpiasConnection],
    kind: str = "realtime_generation",
    *,
    day: date = DAY,
    minute: int = 0,
    values: list[str | None] | None = None,
    **stored: Any,
) -> EpiasSnapshot:
    configuration, connection = source
    _, end = local_day_bounds(day, "Europe/Istanbul")
    stamp = end + timedelta(hours=2, minutes=minute)
    identity = {
        "id": 77 if kind == "settlement_injection" else 2,
        "eic": connection.eic,
        "name": "Plant",
    }
    job = EpiasCollectionJob.objects.create(
        plant_id=connection.plant_id,
        connection=connection,
        configuration=configuration,
        connection_revision=connection.revision,
        provider_plant=identity,
        source_kind=kind,
        target_date=day,
        scheduled_for=stamp,
        available_at=stamp,
        status="succeeded",
    )
    return EpiasSnapshot.objects.create(
        **{
            "job": job,
            "attempt": 1,
            "connection": connection,
            "configuration": configuration,
            "target_date": day,
            "source_kind": kind,
            "provider_plant": identity,
            "collected_at": stamp,
            "available_at": stamp,
            "readings": hourly_readings(values if values is not None else ["26"] * 24, day),
            "raw_payload": {},
            "content_sha256": "a" * 64,
        }
        | stored
    )


def hourly_readings(values: list[str | None], day: date = DAY) -> list[dict[str, object]]:
    start, _ = local_day_bounds(day, "Europe/Istanbul")
    return [
        {
            "period_start": (start + timedelta(hours=hour)).isoformat(),
            "period_end": (start + timedelta(hours=hour + 1)).isoformat(),
            "total_mwh": value,
        }
        for hour, value in enumerate(values)
    ]
