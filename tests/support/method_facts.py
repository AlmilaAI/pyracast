from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth.models import User

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.plants.capacity import CapacityArray, Row, Values, record_capacity
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MountingType,
    MountKind,
    Plant,
    PlantConfiguration,
    ThermalClass,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.approvals import approve_region
from tests.support.hosted_weather import seed_hosted_run
from tests.support.immutable_rows import replace_rows
from tests.support.method_issues import capacity_of

QUIET_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
START = date(2025, 10, 23)
CELL_A = (39.0, 35.0)


def seed_run(
    latitude: float,
    longitude: float,
    *,
    elevation_m: float = 812.0,
    fetched_at: datetime = QUIET_NOW - timedelta(hours=1),
    mode: str = "paid",
    first_hour: datetime = datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
    model: str = "icon_global",
    version: int = 1,
    legacy: bool = False,
) -> HostedRun:
    lat = coordinate_decimal(latitude)
    lon = coordinate_decimal(longitude)
    return seed_hosted_run(
        legacy=legacy,
        model=model,
        kind="fixed_24h",
        first_hour=first_hour,
        hour_count=24,
        latitude=lat,
        longitude=lon,
        mode=mode,
        cell_latitude=float(lat),
        cell_longitude=float(lon),
        elevation_m=elevation_m,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=fetched_at,
        sha256="a" * 64,
        version=version,
    )


def make_site(
    *,
    latitude: float = CELL_A[0],
    longitude: float = CELL_A[1],
    first_day: date = START,
    capacity_start: date | None = None,
    mounting_type: str = MountingType.TRACKING,
    fixed_declared: bool = False,
    approved: bool = True,
    approved_at: datetime = QUIET_NOW - timedelta(days=2),
    label: str = "plant",
) -> tuple[User, User, Tenant, Region, Plant]:
    member = User.objects.create(username=f"member-{label}")
    admin = User.objects.create(username=f"admin-{label}", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=f"Tenant {label}")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        Member(member),
        tenant.pk,
        name=f"Site {label}",
        latitude=latitude,
        longitude=longitude,
    )
    plant = create_plant(
        Member(member),
        tenant.pk,
        region.pk,
        PlantParameters(production_start=first_day, name=f"Plant {label}"),
        Values(80, 100, capacity_start or first_day, mounting_type=mounting_type),
    )
    if approved:
        approve_region(admin, region.pk, approved_at, verified_market_code=False)
        region.refresh_from_db()
        plant.refresh_from_db()
    if fixed_declared:
        assert plant.current_configuration_id is not None
        replace_rows(
            PlantConfiguration.objects.filter(pk=plant.current_configuration_id),
            measurement_basis=MeasurementBasis.AC_GENERATION,
        )
        plant.refresh_from_db()
        roof = (
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=15.0,
                azimuth=180.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
        )
        record_capacity(
            plant,
            (
                Row(
                    entry=1,
                    first_day=first_day,
                    export_limit_mw=None,
                    dc_capacity_mw=14.0,
                    inverter_capacity_mw=14.0,
                    arrays=roof,
                ),
            ),
            actor=admin,
            origin=CapacityOrigin.PLATFORM,
            recorded_at=approved_at,
            revision=capacity_of(plant).revision + 1,
        )
    return member, admin, tenant, region, plant
