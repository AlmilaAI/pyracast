"""Rows of the paid weather provider that earlier releases stored. Nothing in the product writes
them; only tests of what still reads, guards or deletes the stored rows use this module."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from pyracast.connections.models import BindingHealth, ProviderAccount, SiteBinding
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastResult,
    ForecastSnapshot,
    HistoricalReferenceImport,
    ReferenceCapacityNormalization,
)
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import capacity_rows, latest_capacity
from pyracast.plants.forecasting import stored_result
from pyracast.plants.models import (
    CalibrationRun,
    ForecastIssuance,
    Plant,
    PlantConfiguration,
)
from pyracast.plants.numerics import MODEL_VERSION, PowerInterval, forecast
from pyracast.regions.audit import record_audit
from pyracast.regions.models import AuditAction, Region, RegionStatus
from pyracast.solar import daylight_window
from tests.support.domain import NOW, System, make_system, username
from tests.support.invariants import stored_again
from tests.support.plant_operations import ConfiguredPlant, add_plant


@dataclass
class ProviderSystem(System):
    account: ProviderAccount
    binding: SiteBinding


def stored_site(region: Region, account: ProviderAccount) -> SiteBinding:
    return SiteBinding.objects.create(
        region=region,
        region_revision=region.revision,
        provider_account=account,
        site_id="site",
        capacity_kw=1,
        capacity_semantics_verified=True,
        settings_verification_reference="stored-by-a-test",
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        validated_at=NOW - timedelta(hours=1),
        validated_credential_revision=account.credential_revision,
        health=BindingHealth.HEALTHY,
    )


def stored_reference_import(
    binding: SiteBinding, actor: User, *, content: str = "a"
) -> HistoricalReferenceImport:
    return HistoricalReferenceImport.objects.create(
        binding=binding,
        content_sha256=content * 64,
        source_name="fixture",
        source_settings={},
        imported_by=actor,
        created_at=NOW,
        interval_count=1,
    )


def with_provider_rows(system: System) -> ProviderSystem:
    if isinstance(system, ProviderSystem):
        return system
    region = system.region
    label = system.member.username.removesuffix("member").removesuffix("-")
    account = ProviderAccount.objects.create(
        provider="fixture",
        external_account_id=username("customer", label),
        authorization_reference="stored-by-a-test",
        authorized_by=system.admin,
        authorized_at=NOW,
    )
    binding = stored_site(region, account)
    record_audit(
        AuditAction.BINDING_CONFIGURED,
        actor=system.admin,
        region=region,
        revision=region.revision,
        details={"binding_id": binding.pk},
    )
    if region.status == RegionStatus.APPROVED:
        region.approved_binding = binding
        region.save(update_fields=("approved_binding",))
        CollectionJob.objects.create(
            binding=binding,
            scheduled_for=NOW,
            available_at=NOW,
            target_date=NOW.date() + timedelta(days=1),
        )
    PlantConfiguration.objects.filter(plant__region=region).update(binding=binding)
    return ProviderSystem(system.member, system.admin, system.tenant, region, account, binding)


def make_plant_with_provider_rows(
    monkeypatch: pytest.MonkeyPatch,
    *,
    eic: str = "",
    label: str = "",
    mounting_type: str = "fixed",
) -> tuple[ProviderSystem, ConfiguredPlant]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True, label=label)
    plant = add_plant(monkeypatch, system, eic, label, mounting_type)
    stored = with_provider_rows(system)
    plant.refresh_from_db()
    return stored, plant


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
    snapshot.coverage_start = datetime.fromisoformat(snapshot.normalized_intervals[0]["start"])
    snapshot.coverage_end = datetime.fromisoformat(snapshot.normalized_intervals[-1]["end"])
    published_at = published_at or snapshot.collected_at
    snapshot.available_at = published_at
    stored_again(snapshot)
    payload = {
        "intervals": [
            {
                "start": row["start"],
                "end": row["end"],
                "ghi_wm2": row["power_kw"] / snapshot.binding.capacity_kw * 1000,
            }
            for row in snapshot.normalized_intervals
        ]
    }
    with transaction.atomic():
        snapshot.job.status = "succeeded"
        snapshot.job.save(update_fields=["status"])
        ForecastResult.objects.create(
            snapshot=snapshot,
            payload=payload,
            daily_payloads={snapshot.job.target_date.isoformat(): payload},
            published_at=published_at,
        )
        if snapshot.source_kind == "forecast":
            _archive_forecast(snapshot, published_at)
    return snapshot


def saved_forecast(system: ProviderSystem, when: datetime = NOW) -> ForecastSnapshot:
    return publish_snapshot(
        snapshot_for(system, when.date() + timedelta(days=1), collected_at=when)
    )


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


def stored_normalization(system: ProviderSystem, day: date) -> ReferenceCapacityNormalization:
    """The copy an earlier release stored when a site's reference capacity was corrected."""
    source = saved_actuals(system, day)
    capacity_kw = system.binding.capacity_kw
    return ReferenceCapacityNormalization.objects.create(
        source_snapshot=source,
        snapshot=saved_actuals(system, day + timedelta(days=1)),
        target_binding=system.binding,
        source_capacity_kw=capacity_kw,
        target_capacity_kw=capacity_kw * 1000,
        factor=1000,
        authorized_by=system.admin,
        authorization_reference="stored-by-a-test",
        created_at=NOW,
    )


def estimated_actuals(
    system: ProviderSystem,
    day: date,
    power_kw: float,
    collected_at: datetime,
    *,
    hours: tuple[int, int] = (0, 24),
) -> ForecastSnapshot:
    start, _ = local_day_bounds(day, system.region.timezone)
    snapshot = snapshot_for(
        system,
        day,
        collected_at=collected_at,
        source_kind="estimated_actuals",
        available_at=collected_at,
        normalized_intervals=half_hours(
            start + timedelta(hours=hours[0]), start + timedelta(hours=hours[1]), power_kw
        ),
    )
    snapshot.job.endpoint, snapshot.job.status = "estimated_actuals", "succeeded"
    snapshot.job.save(update_fields=("endpoint", "status"))
    return snapshot
