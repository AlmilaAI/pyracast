from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime

from django.contrib.auth.models import User

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.market_admission import manual_request
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
)
from pyracast.metering.official_schedules import OfficialScheduleUnitInput, SchedulePublication
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.sites import submit_site
from tests.support.domain import FakeAdapter, System, plant_today, seed_binding

_DEFAULT_UNIT = OfficialScheduleUnitInput(31, 843, "40W000000000843U")


@contextmanager
def permit_without_job_lease(actor: User, now: datetime) -> Iterator[SchedulePublication]:
    with manual_request(actor.pk):
        token = MarketAccount.objects.get(pk=1).lease_token
        assert token is not None
        yield SchedulePublication(token, Clock(now), lambda _at: False)


def automatic_mapping(
    system: System,
    plant: Plant,
    first: date,
    now: datetime,
    *,
    provider_plant_id: int = 788,
    plant_eic: str = "40W000000000788C",
    unit: OfficialScheduleUnitInput = _DEFAULT_UNIT,
) -> OfficialScheduleMapping:
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=provider_plant_id,
        eic=plant_eic,
        name=plant.region.name,
        connected_by=system.admin,
    )
    revision = EpiasConnectionRevision.objects.create(
        connection=connection,
        revision=connection.revision,
        meter_period_start=connection.revision,
        code_run_start=connection.revision,
        provider_plant_id=connection.provider_plant_id,
        eic=connection.eic,
        connected_at=now,
    )
    mapping = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=first,
        source=OfficialScheduleSource.EPIAS_PMS,
        connection_revision=revision,
        verified_revision=revision,
        plant_eic=revision.eic,
        pms_plant_id=provider_plant_id,
    )
    mapping.units.create(
        organization_id=unit.organization_id,
        uevcb_id=unit.uevcb_id,
        uevcb_eic=unit.uevcb_eic,
        name=plant.region.name,
    )
    return mapping


def stored_snapshot(
    mapping: OfficialScheduleMapping, day: date, now: datetime
) -> OfficialScheduleSnapshot:
    return OfficialScheduleSnapshot.objects.create(
        mapping=mapping, target_date=day, retrieved_at=now, content_sha256="0" * 64
    )


def verified_schedule(
    system: System,
    first: date,
    now: datetime,
    *,
    name: str,
    site_id: str,
    latitude: float,
    provider_plant_id: int,
    plant_eic: str,
    unit: OfficialScheduleUnitInput,
) -> OfficialScheduleMapping:
    region = submit_site(
        Member(system.member),
        system.tenant.pk,
        PlantParameters(production_start=plant_today(), name=name),
        Values(10, 15, mounting_type="fixed"),
        latitude=latitude,
        longitude=29,
    )
    binding = seed_binding(
        system.admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id=site_id,
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), now)
    approve_region(system.admin, region.pk, binding.pk, now, verified_market_code=False)
    return automatic_mapping(
        system,
        Plant.objects.get(region=region),
        first,
        now,
        provider_plant_id=provider_plant_id,
        plant_eic=plant_eic,
        unit=unit,
    )
