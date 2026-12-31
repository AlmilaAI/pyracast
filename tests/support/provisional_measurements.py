from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
)
from pyracast.method_forecasts.inputs import WeatherSite
from pyracast.plants.capacity import capacity_rows
from pyracast.plants.models import PlantConfiguration
from tests.support.method_issues import capacity_of
from tests.support.plant_operations import make_plant, replace_capacity_rows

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


def published_acquisition(
    source: tuple[PlantConfiguration, EpiasConnection],
    day: date,
    acquired_at: datetime,
    *,
    value: str = "20",
    minute: int = 0,
) -> EpiasSnapshot:
    day_start, day_end = local_day_bounds(day, "Europe/Istanbul")
    readings = [
        {
            "provider_timestamp": (day_start + timedelta(hours=idx)).isoformat(),
            "period_start": (day_start + timedelta(hours=idx)).isoformat(),
            "period_end": (day_start + timedelta(hours=idx + 1)).isoformat(),
            "total_mwh": value,
            "sun_mwh": value,
        }
        for idx in range(24)
    ]
    digest = uuid4().hex + uuid4().hex
    edition = MeterEdition.objects.create(
        provider="epias",
        product="realtime_generation",
        market_zone="TR",
        provider_identifier="2",
        normalization_contract="epias_v1",
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        wire_start_day=day,
        wire_end_day=day,
        edition_key=f"content:{digest}",
        content_sha256=digest,
        readings=readings,
        raw_items=[],
        expected_hours=24,
        reported_hours=24,
        period_complete=True,
        day_completeness={day.isoformat(): {"complete": True, "reported_hours": 24}},
        first_acquired_at=acquired_at,
    )
    req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        provider="epias",
        product="realtime_generation",
        market_zone="TR",
        provider_identifier="2",
        normalization_contract="epias_v1",
        period_start=day_start.astimezone(UTC),
        period_end=day_end.astimezone(UTC),
        wire_start_day=day,
        wire_end_day=day,
        endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
        requested_at=acquired_at,
    )
    receipt = MeterReceipt.objects.create(
        request=req,
        outcome=MeterReceiptOutcome.ADMITTED,
        acquired_at=acquired_at,
        recorded_at=acquired_at,
        http_status=200,
        edition=edition,
    )
    pub = MeterPublication.objects.create(
        edition=edition, receipt=receipt, available_at=acquired_at
    )
    return acquisition(
        source,
        "realtime_generation",
        day=day,
        minute=minute,
        values=[value] * 24,
        collected_at=acquired_at,
        available_at=acquired_at,
        meter_publication=pub,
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


def solar_only(site: WeatherSite) -> WeatherSite:
    rows = tuple(
        replace(
            row,
            storage=replace(row.storage, present=False),
            other_generation=replace(row.other_generation, present=False),
        )
        for row in capacity_rows(site.capacity)
    )
    replace_capacity_rows(site.facts.plant, rows)
    return replace(site, capacity=capacity_of(site.facts.plant))
