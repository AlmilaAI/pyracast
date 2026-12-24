from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.forecasts.models import CollectionJob, ForecastResult, ForecastSnapshot
from pyracast.incidents.models import OpenLossAnswer, PlantIncident
from pyracast.incidents.operations import create_incident, record_open_loss_answer
from pyracast.local_time import local_day_bounds
from pyracast.metering.plant_codes import propose_code
from pyracast.plants.capacity import (
    Row,
    Values,
    assumed_array_for_mounting,
    capacity_rows,
    latest_capacity,
    record_capacity,
)
from pyracast.plants.forecasting import stored_result
from pyracast.plants.models import (
    CalibrationRun,
    CapacityOrigin,
    ForecastIssuance,
    Plant,
)
from pyracast.plants.numerics import MODEL_VERSION, PowerInterval, forecast
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production import plant_today
from pyracast.solar import daylight_window
from tests.support.domain import (
    NOW,
    ProviderSystem,
    System,
    labelled,
    make_system,
    with_provider_site,
)
from tests.support.invariants import stored_again

if TYPE_CHECKING:
    from pyracast.plants.models import PlantConfiguration

    class ConfiguredPlant(Plant):
        current_configuration: PlantConfiguration
else:
    ConfiguredPlant = Plant


def make_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    eic: str = "",
    label: str = "",
    mounting_type: str = "fixed",
) -> tuple[System, ConfiguredPlant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label=label)
    return system, _add_plant(monkeypatch, system, eic, label, mounting_type)


def make_provider_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    eic: str = "",
    label: str = "",
    mounting_type: str = "fixed",
) -> tuple[ProviderSystem, ConfiguredPlant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = with_provider_site(make_system(approved=True, label=label))
    return system, _add_plant(monkeypatch, system, eic, label, mounting_type)


def _add_plant(
    monkeypatch: pytest.MonkeyPatch, system: System, eic: str, label: str, mounting_type: str
) -> ConfiguredPlant:
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - timedelta(days=100))
        plant = create_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            PlantParameters(
                production_start=date(2025, 10, 23),
                name=labelled("Plant", label),
            ),
            Values(100, 130, date(2025, 10, 23), mounting_type=mounting_type),
        )
        if eic:
            propose_code(
                Member(system.member),
                system.tenant.pk,
                system.region.pk,
                plant.pk,
                code=eic,
                from_creation=True,
            )
    assert plant.current_configuration is not None
    return cast(ConfiguredPlant, plant)


def add_capacity_row(system: System, plant: Plant, **values: Any) -> Any:
    client = Client()
    client.force_login(system.member)
    return client.post(
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/capacity/",
        {"operation": "add", "revision": 1, **values},
        content_type="application/json",
    )


def half_hours(start: datetime, end: datetime, power_kw: float) -> list[dict[str, Any]]:
    rows = []
    cursor = start
    while cursor < end:
        rows.append(
            {
                "start": cursor.isoformat(),
                "end": (cursor + timedelta(minutes=30)).isoformat(),
                "power_kw": power_kw,
            }
        )
        cursor += timedelta(minutes=30)
    return rows


def snapshot_for(
    system: ProviderSystem,
    day: date,
    *,
    power_kw: float = 0.4,
    collected_at: datetime | None = None,
    scheduled_for: datetime | None = None,
    issued_at: datetime | None = None,
    source_kind: str = "forecast",
    **stored: Any,
) -> ForecastSnapshot:
    """An acquisition stored with its coverage, as the collection stores it. Stored snapshots
    refuse updates: another shape is given here through `stored` or by `stored_again`."""
    start, end = local_day_bounds(day, system.region.timezone)
    collected_at = start - timedelta(hours=1) if collected_at is None else collected_at
    job = CollectionJob.objects.create(
        binding=system.binding,
        target_date=day,
        scheduled_for=(
            collected_at + timedelta(microseconds=CollectionJob.objects.count())
            if scheduled_for is None
            else scheduled_for
        ),
        available_at=collected_at,
    )
    rows = stored.pop("normalized_intervals", None)
    rows = half_hours(start, end, power_kw) if rows is None else rows
    return ForecastSnapshot.objects.create(
        **{
            "job": job,
            "binding": system.binding,
            "raw_payload": {},
            "normalized_intervals": rows,
            "collected_at": collected_at,
            "issued_at": issued_at,
            "source_kind": source_kind,
            "coverage_start": min(
                (datetime.fromisoformat(row["start"]) for row in rows), default=None
            ),
            "coverage_end": max((datetime.fromisoformat(row["end"]) for row in rows), default=None),
        }
        | stored
    )


def publish_snapshot(
    snapshot: ForecastSnapshot, *, published_at: datetime | None = None
) -> ForecastSnapshot:
    """A finished collection with the provider forecast an earlier release archived for it."""
    from pyracast.calculation import calculate
    from pyracast.forecasts.projections import prepare_daily_payloads
    from pyracast.forecasts.sources import snapshot_data

    snapshot.coverage_start = datetime.fromisoformat(snapshot.normalized_intervals[0]["start"])
    snapshot.coverage_end = datetime.fromisoformat(snapshot.normalized_intervals[-1]["end"])
    published_at = published_at or snapshot.collected_at
    snapshot.available_at = published_at
    stored_again(snapshot)
    data = snapshot_data(snapshot)
    payload = calculate(snapshot.binding, snapshot.job.target_date, data)
    daily_payloads = prepare_daily_payloads(
        snapshot.binding, snapshot.job.target_date, data, calculate, payload
    )
    with transaction.atomic():
        snapshot.job.status = "succeeded"
        snapshot.job.save(update_fields=["status"])
        ForecastResult.objects.create(
            snapshot=snapshot,
            payload=payload,
            daily_payloads=daily_payloads,
            published_at=published_at,
        )
        if snapshot.source_kind == "forecast":
            _archive_forecast(snapshot, published_at)
    return snapshot


def _archive_forecast(snapshot: ForecastSnapshot, published_at: datetime) -> None:
    plant = Plant.objects.filter(region_id=snapshot.binding.region_id).first()
    if plant is None or plant.current_configuration_id is None:
        return
    capacity = latest_capacity(plant.pk)
    assert capacity is not None
    dc_capacity_mw = capacity_rows(capacity)[-1].dc_capacity_mw
    binding = snapshot.binding
    start, end = local_day_bounds(snapshot.job.target_date, binding.timezone)
    payload = forecast(
        tuple(
            PowerInterval(
                datetime.fromisoformat(row["start"]),
                datetime.fromisoformat(row["end"]),
                row["power_kw"] * dc_capacity_mw,
            )
            for row in snapshot.normalized_intervals
        ),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight_window(
            snapshot.job.target_date, binding.timezone, binding.latitude, binding.longitude
        ),
    )
    ForecastIssuance.objects.create(
        plant=plant,
        configuration_id=plant.current_configuration_id,
        snapshot=snapshot,
        target_date=snapshot.job.target_date,
        published_at=published_at,
        cutoff_at=published_at + timedelta(days=2),
        model_version=MODEL_VERSION,
        factor=1,
        payloads={"60": stored_result(payload)},
        outage_scenarios={"60": None},
    )


def stored_calibration(system: ProviderSystem, plant: Plant, **values: Any) -> CalibrationRun:
    """A run an earlier release stored; nothing in the product starts or reads one."""
    assert plant.current_configuration_id is not None
    return CalibrationRun.objects.create(
        **{
            "plant": plant,
            "configuration_id": plant.current_configuration_id,
            "binding": system.binding,
            "requested_by": system.member,
            "window_start": date(2026, 11, 2),
            "window_end": date(2026, 11, 8),
            "cutoff_at": NOW,
            "completed_at": NOW,
            "status": "ready",
            "assessment": "provisional",
            "factor": 0.5,
        }
        | values
    )


def saved_actuals(system: ProviderSystem, day: date) -> ForecastSnapshot:
    _, end = local_day_bounds(day, system.region.timezone)
    acquired = end + timedelta(hours=1)
    source = snapshot_for(
        system, day, collected_at=acquired, source_kind="estimated_actuals", available_at=acquired
    )
    source.job.endpoint, source.job.status = "estimated_actuals", "succeeded"
    source.job.save()
    return source


def set_plant_mounting(plant: Plant, mounting_type: str) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    array = assumed_array_for_mounting(mounting_type)
    replace_capacity_rows(
        plant, tuple(replace(row, arrays=(array,)) for row in capacity_rows(latest))
    )


def replace_capacity_rows(plant: Plant, rows: tuple[Row, ...]) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    record_capacity(
        plant,
        rows,
        actor=latest.actor,
        origin=CapacityOrigin.SYSTEM,
        revision=latest.revision + 1,
        recorded_at=latest.recorded_at,
    )


def set_plant_inverter(plant: Plant, inverter_capacity_mw: float | None) -> None:
    latest = latest_capacity(plant.pk)
    assert latest is not None
    replace_capacity_rows(
        plant,
        tuple(
            replace(row, inverter_capacity_mw=inverter_capacity_mw) for row in capacity_rows(latest)
        ),
    )


def record_answered_partial_loss(
    monkeypatch: pytest.MonkeyPatch,
    actor: User,
    tenant_id: int,
    region_id: int,
    plant: Plant,
    *,
    answered_at: datetime,
    title: str = "Reduced panel output",
    notes: str = "",
    available_dc_mw: float = 80.0,
) -> tuple[PlantIncident, OpenLossAnswer]:
    started_on = plant_today(plant, answered_at) - timedelta(days=1)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: answered_at)
        incident = create_incident(
            Member(actor),
            tenant_id,
            region_id,
            plant.pk,
            idempotency_key=uuid4(),
            kind="panels",
            title=title,
            notes=notes,
            starts_at=local_day_bounds(started_on, plant.region.timezone)[0],
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=available_dc_mw,
        )
        recorded = record_open_loss_answer(
            Member(actor),
            tenant_id,
            region_id,
            plant.pk,
            incident_id=incident.pk,
            expected_revision=1,
            question="still_so",
        )
    return recorded.incident, recorded.answer
