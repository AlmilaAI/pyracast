from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from uuid import uuid4

import pytest
from allauth.account.models import EmailAddress
from astral import Observer
from astral.sun import elevation
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.connections.models import Provider, ProviderAccount, SiteBinding
from pyracast.connections.secrets import encrypt_secret
from pyracast.forecasts.models import (
    CollectionEndpoint,
    CollectionJob,
    CollectionJobStatus,
    ForecastSnapshot,
    SnapshotSourceKind,
)
from pyracast.incidents.detection_state import DetectionDataStatus, OutageDetectionScan
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.outage_reference_runtime import eligible_plants
from pyracast.method_forecasts.outage_runtime import (
    _due_scans,
    deliver_outage_detection,
)
from pyracast.method_forecasts.outage_sources import HALF_HOUR, MIN_ELEVATION_DEGREES
from pyracast.method_forecasts.weather_requests import morning_forecast_active
from pyracast.openmeteo.satellite import HOUR
from pyracast.plants.capacity import (
    CapacityArray,
    Row,
    Values,
    capacity_rows,
    current_capacity,
    record_capacity,
)
from pyracast.plants.models import (
    CapacityOrigin,
    MountingType,
    ObservationQuality,
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.transfer import irradiance_power_mw, satellite_transfer_model
from pyracast.regions.models import Region
from tests.support.approvals import approve_region
from tests.support.domain import make_system
from tests.support.sites import submit_site

DAY = timedelta(days=1)


@dataclass(frozen=True)
class PlantHarness:
    tenant: Tenant
    region: Region
    plant: Plant
    member: User
    admin: User
    client: Client
    binding: SiteBinding | None = None
    account: ProviderAccount | None = None

    @property
    def configuration(self) -> PlantConfiguration:
        self.plant.refresh_from_db()
        configuration = self.plant.current_configuration
        assert configuration is not None
        return configuration

    @property
    def candidates_url(self) -> str:
        return (
            f"/api/tenants/{self.tenant.pk}/regions/{self.region.pk}"
            f"/plants/{self.plant.pk}/outage-candidates/"
        )


def make_unbound_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    approved_at: datetime,
    first_day: date,
    label: str = "",
    latitude: float = 39.0,
    longitude: float = 35.0,
    timezone_name: str = "Europe/Istanbul",
    mounting_type: str = MountingType.FIXED,
    arrays: tuple[CapacityArray, ...] | None = None,
    dc_mw: float = 100.0,
    cap_mw: float = 100.0,
    admin: User | None = None,
) -> PlantHarness:
    """Create and approve a site-free plant without a Solcast binding or market meter."""
    suffix = f"-{label}" if label else f"-{uuid4().hex[:8]}"
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    member = User.objects.create_user(username=f"wa{suffix}", email=f"wa{suffix}@example.com")
    EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)
    tenant = Tenant.objects.create(name=f"Workspace{suffix}")
    Membership.objects.create(tenant=tenant, user=member, role=WorkspaceRole.ADMIN)
    operator = admin or User.objects.create_user(
        username=f"pa{suffix}",
        email=f"pa{suffix}@example.com",
        is_staff=True,
        is_superuser=True,
    )
    region = submit_site(
        Member(member),
        tenant.pk,
        PlantParameters(production_start=first_day, name=f"Plant{suffix}"),
        Values(cap_mw, dc_mw, first_day, mounting_type=mounting_type),
        latitude=latitude,
        longitude=longitude,
    )
    approve_region(operator, region.pk, None, approved_at, verified_market_code=None)
    region.refresh_from_db()
    plant = Plant.objects.get(region=region)
    if arrays is not None:
        record_capacity(
            plant,
            rows=(Row(1, first_day, cap_mw, dc_mw, arrays=arrays),),
            origin=CapacityOrigin.WORKSPACE,
            revision=current_capacity(plant.pk).revision + 1,
            recorded_at=approved_at,
            actor=member,
        )
    client = Client()
    client.force_login(member)
    return PlantHarness(tenant, region, plant, member, operator, client)


def make_bound_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    approved_at: datetime,
    first_day: date,
    label: str = "",
    mounting_type: str = MountingType.FIXED,
    dc_mw: float = 100.0,
    cap_mw: float = 100.0,
    binding_dc_kw: float | None = 100_000.0,
) -> PlantHarness:
    """Create and approve a bound plant with a verified Solcast site binding."""
    suffix = label or uuid4().hex[:8]
    monkeypatch.setattr(timezone, "now", lambda: approved_at)
    system = make_system(approved=True, label=suffix)
    ProviderAccount.objects.filter(pk=system.account.pk).update(
        provider=Provider.SOLCAST,
        encrypted_api_key=encrypt_secret("solcast-test-key"),
        authorization_reference="auth-ref",
        authorized_by=system.admin,
        authorized_at=approved_at,
        enabled=True,
    )
    system.account.refresh_from_db()
    SiteBinding.objects.filter(pk=system.binding.pk).update(
        installation_date=first_day,
        capacity_kw=cap_mw * 1000.0,
        dc_capacity_kw=binding_dc_kw,
        losses_percent=0.0,
        capacity_semantics_verified=True,
        settings_verification_reference="verified-ref",
        validated_at=approved_at,
        validated_credential_revision=system.account.credential_revision,
    )
    system.binding.refresh_from_db()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=first_day, name=f"Bound {suffix}"),
        Values(cap_mw, dc_mw, first_day, mounting_type=mounting_type),
    )
    client = Client()
    client.force_login(system.member)
    return PlantHarness(
        system.tenant,
        system.region,
        plant,
        system.member,
        system.admin,
        client,
        binding=system.binding,
        account=system.account,
    )


def daylight_utc_hours(configuration: PlantConfiguration, day: date) -> list[datetime]:
    start, end = local_day_bounds(day, configuration.timezone)
    observer = Observer(configuration.latitude, configuration.longitude)
    first = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if first < start:
        first += HOUR
    hours: list[datetime] = []
    cursor = first
    while cursor + HOUR <= end:
        if elevation(observer, cursor + HALF_HOUR, with_refraction=False) >= MIN_ELEVATION_DEGREES:
            hours.append(cursor)
        cursor += HOUR
    return hours


def seed_satellite_matched_production(
    harness: PlantHarness,
    days: Iterable[date],
    *,
    ghi_wm2: Callable[[datetime], float] | float = 600.0,
    ratio_for_day: Callable[[date, int], float] | float = 0.80,
    quality: str = ObservationQuality.VALID,
    recorded_at: datetime | None = None,
) -> int:
    """Seed hourly ProductionObservation rows scaled against satellite expected power."""
    configuration = harness.configuration
    rows = capacity_rows(current_capacity(harness.plant.pk))
    transfer = satellite_transfer_model(rows)
    dc_mw = rows[0].dc_capacity_mw
    ghi_fn = ghi_wm2 if callable(ghi_wm2) else (lambda _h: ghi_wm2)
    ratio_fn = ratio_for_day if callable(ratio_for_day) else (lambda _d, _i: ratio_for_day)
    observations: list[ProductionObservation] = []
    for day in days:
        for index, hour in enumerate(daylight_utc_hours(configuration, day)):
            ghi = ghi_fn(hour)
            expected_mw = irradiance_power_mw(
                configuration,
                hour,
                hour + HOUR,
                ghi,
                model_version=transfer,
                dc_capacity_mw=dc_mw,
            )
            energy = max(0.0, expected_mw * ratio_fn(day, index))
            kwargs: dict[str, Any] = {
                "plant": harness.plant,
                "configuration": configuration,
                "measurement_basis": configuration.measurement_basis,
                "code_run": configuration.code_run,
                "starts_at": hour,
                "ends_at": hour + HOUR,
                "energy_mwh": energy,
                "quality": quality,
                "recorded_by": harness.member,
                "source": "tenant-entered",
            }
            if recorded_at is not None:
                kwargs["created_at"] = recorded_at
            observations.append(ProductionObservation(**kwargs))
    created = ProductionObservation.objects.bulk_create(observations)
    return len(created)


def seed_solcast_actuals(
    harness: PlantHarness,
    days: Iterable[date],
    *,
    power_kw_for_hour: Callable[[date, datetime, int], float],
    collected_at: datetime,
) -> ForecastSnapshot:
    """Seed one succeeded Solcast estimated-actuals snapshot covering the requested days."""
    assert harness.binding is not None
    day_list = sorted(days)
    assert day_list
    configuration = harness.configuration
    start = local_day_bounds(day_list[0], configuration.timezone)[0].astimezone(UTC)
    end = local_day_bounds(day_list[-1], configuration.timezone)[1].astimezone(UTC)
    intervals: list[dict[str, Any]] = []
    for day in day_list:
        for index, hour in enumerate(daylight_utc_hours(configuration, day)):
            kw = power_kw_for_hour(day, hour, index)
            for offset in (timedelta(), HALF_HOUR):
                left = hour + offset
                right = left + HALF_HOUR
                intervals.append(
                    {
                        "start": left.isoformat(),
                        "end": right.isoformat(),
                        "power_kw": kw,
                    }
                )
    job = CollectionJob.objects.create(
        binding=harness.binding,
        endpoint=CollectionEndpoint.ESTIMATED_ACTUALS,
        scheduled_for=collected_at,
        target_date=day_list[-1],
        available_at=collected_at,
        status=CollectionJobStatus.SUCCEEDED,
    )
    return ForecastSnapshot.objects.create(
        binding=harness.binding,
        job=job,
        source_kind=SnapshotSourceKind.ESTIMATED_ACTUALS,
        issued_at=None,
        coverage_start=start,
        coverage_end=end,
        collected_at=collected_at,
        available_at=collected_at,
        normalized_intervals=intervals,
        raw_payload={"estimated_actuals": []},
    )


def due_scans(now: datetime) -> list[int]:
    """Give each eligible plant its scan and reserve those due at `now`, outside morning work."""
    if morning_forecast_active(now, LEASE):
        return []
    new = (
        eligible_plants()
        .filter(outagedetectionscan__isnull=True)
        .order_by("pk")
        .values_list("pk", "current_configuration_id")
    )
    OutageDetectionScan.objects.bulk_create(
        OutageDetectionScan(
            plant_id=plant_id,
            configuration_id=configuration_id,
            next_scan_at=now,
            data_status=DetectionDataStatus.REFERENCE_UNVERIFIED,
        )
        for plant_id, configuration_id in new
    )
    due = list(_due_scans(now).order_by("next_scan_at", "pk").values_list("pk", flat=True))
    OutageDetectionScan.objects.filter(pk__in=due).update(next_scan_at=now + DISPATCH_RESERVATION)
    return due


def drain_outage_queue(
    monkeypatch: pytest.MonkeyPatch,
    now: datetime,
) -> int:
    """Deliver every scan due at `now`."""
    monkeypatch.setattr(timezone, "now", lambda: now)
    due = due_scans(now)
    for scan_id in due:
        deliver_outage_detection(scan_id)
    return len(due)


def cycle_outage_until(
    monkeypatch: pytest.MonkeyPatch,
    start_now: datetime,
    stop: Callable[[], bool],
    *,
    max_cycles: int = 80,
    max_clock: datetime | None = None,
) -> tuple[int, datetime]:
    """Cycle dispatch + deliver advancing the explicit clock to due scan times outside morning."""
    from pyracast.update_clock import update_windows

    now = start_now
    cycles = 0
    for _ in range(max_cycles):
        if stop():
            return cycles, now
        windows = update_windows(now, timedelta(minutes=5))
        if windows:
            now = windows[0][1] + timedelta(seconds=1)
        if max_clock is not None and now > max_clock:
            break
        delivered = drain_outage_queue(monkeypatch, now)
        cycles += 1
        if stop():
            return cycles, now
        if delivered == 0:
            next_due = (
                OutageDetectionScan.objects.order_by("next_scan_at")
                .values_list("next_scan_at", flat=True)
                .first()
            )
            if next_due is None or next_due <= now:
                break
            if max_clock is not None and next_due > max_clock:
                break
            now = next_due
        else:
            next_due = (
                OutageDetectionScan.objects.order_by("next_scan_at")
                .values_list("next_scan_at", flat=True)
                .first()
            )
            if next_due is not None and next_due > now:
                if max_clock is not None and next_due > max_clock:
                    break
                now = next_due
            else:
                now = now + timedelta(seconds=1)
    raise AssertionError(
        f"cycle_outage_until did not reach expected state after {cycles} cycles "
        f"(clock={now.isoformat()})"
    )


def day_range(first: date, last: date) -> list[date]:
    return [first + offset * DAY for offset in range((last - first).days + 1)]


def midday(day: date) -> datetime:
    return datetime.combine(day, time(12), UTC)
