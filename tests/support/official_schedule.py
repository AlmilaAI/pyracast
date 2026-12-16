from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import TYPE_CHECKING

import pytest
from django.contrib.auth.models import User
from django.db import transaction

from pyracast.accounts.authorization import Member
from pyracast.background.clock import Clock
from pyracast.epias import (
    OfficialKgupDay,
    OfficialKgupHour,
    OfficialKgupPage,
    PublicationProof,
    kgup_page_digest,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.metering.market_admission import manual_request
from pyracast.metering.models import (
    EpiasConnection,
    EpiasConnectionRevision,
    MarketAccount,
    OfficialScheduleBasis,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleReceipt,
)
from pyracast.metering.official_schedule_knowledge import record_knowledge, record_mapping_state
from pyracast.metering.official_schedules import OfficialScheduleUnitInput, SchedulePublication
from pyracast.plants.approval import approve_region
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import FakeAdapter, System, plant_today, seed_binding
from tests.support.sites import submit_site

if TYPE_CHECKING:
    from tests.support.plan_link import PlanLinkWorld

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
    record_link(mapping)
    return mapping


def single_page_kgup_day(
    org: int,
    unit: int,
    day: date,
    stamp: datetime,
    hours: tuple[OfficialKgupHour, ...],
    *,
    proof: PublicationProof | None = None,
) -> OfficialKgupDay:
    page = OfficialKgupPage(1, 100, len(hours), stamp, hours, kgup_page_digest(hours))
    return OfficialKgupDay(org, unit, day, stamp, hours, (page,), proof)


@transaction.atomic
def record_link(mapping: OfficialScheduleMapping) -> None:
    record_mapping_state(record_knowledge(mapping.plant_id), mapping)


@transaction.atomic
def record_basis(basis: OfficialScheduleBasis) -> OfficialScheduleBasis:
    record_knowledge(basis.mapping.plant_id, basis=basis)
    return basis


@transaction.atomic
def stored_snapshot(
    mapping: OfficialScheduleMapping, day: date, now: datetime, *, digest: str = "0" * 64
) -> OfficialScheduleSnapshot:
    knowledge = record_knowledge(mapping.plant_id)
    if not mapping.states.exists():
        record_mapping_state(knowledge, mapping)
    snapshot = OfficialScheduleSnapshot.objects.create(
        mapping=mapping, target_date=day, retrieved_at=now, content_sha256=digest
    )
    ScheduleReceipt.objects.create(
        knowledge=knowledge,
        mapping=mapping,
        snapshot=snapshot,
        target_date=day,
        retrieved_at=now,
        content_sha256=digest,
        completeness="complete",
        outcome="coherent",
        proof_kind="single_response",
    )
    return snapshot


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


def legacy_schedule_sites(
    world: PlanLinkWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[Plant, Plant, OfficialScheduleSnapshot, OfficialScheduleMapping, datetime]:
    from datetime import timedelta

    from django.utils import timezone

    from pyracast.epias import kgup_day_bounds
    from pyracast.metering.models import OfficialScheduleHour
    from pyracast.metering.official_schedules import record_plan_link_event
    from pyracast.notifications.models import NotificationDelivery
    from pyracast.plants.approval import decide_review
    from pyracast.plants.models import PlantEventAction, PlantMethodFacts
    from pyracast.plants.operations import activate_configuration
    from pyracast.trash import trash_region
    from tests.support.domain import NOW
    from tests.support.meter_periods import Meter, attach
    from tests.support.method_email import issue
    from tests.support.method_issues import neutral_plant
    from tests.support.notifications import freeze, prepare_without_wait, save_forecast_schedule
    from tests.support.plan_link import FIRST_DAY, OTHER_CODE

    at = NOW - timedelta(hours=1)
    world.clock.at(NOW)
    facts = PlantMethodFacts.objects.get(plant=world.plant)
    issue(facts, NOW.date() + timedelta(days=1), at, 10)
    schedule = save_forecast_schedule(world.system, ["operator@example.com"])
    delivery = NotificationDelivery.objects.create(
        schedule=schedule,
        scheduled_for=NOW,
        available_at=NOW,
        region_revision=world.system.region.revision,
        preparation_deadline=NOW + timedelta(minutes=15),
    )
    freeze(delivery, ["operator@example.com"])
    delivery.refresh_from_db()
    with transaction.atomic():
        prepare_without_wait(delivery, NOW)
    lab_system, lab = neutral_plant(monkeypatch, label="Lab")
    assert decide_review(world.operator, lab.region_id, "suspend", reason="Not active")
    trash_region(Member(lab_system.member), lab_system.tenant.pk, lab.region_id)
    system, revised = neutral_plant(monkeypatch, label="Revised")
    connected = NOW - timedelta(minutes=15)
    monkeypatch.setattr(timezone, "now", lambda: at)
    initial = revised.current_configuration
    assert initial is not None
    with transaction.atomic():
        config = activate_configuration(
            system.member, revised, system.region, PlantParameters.of(revised.name, initial)
        )
    assert config.revision == 2
    attach(monkeypatch, revised, system.admin, connected, Meter(799, code=OTHER_CODE))
    config.refresh_from_db()
    assert config.code_run == 1

    def legacy(offset: int, units: int) -> OfficialScheduleSnapshot:
        day = FIRST_DAY + timedelta(days=offset)
        mapping = OfficialScheduleMapping.objects.create(
            plant=revised, starts_on=day, ends_before=day + timedelta(days=1), plant_eic=OTHER_CODE
        )
        record_plan_link_event(PlantEventAction.PLAN_LINK_STARTED, mapping, system.admin)
        for i in range(units):
            mapping.units.create(
                organization_id=31, uevcb_id=841 + i, uevcb_eic=f"40W00000000084{i}Z"
            )
        snapshot = OfficialScheduleSnapshot.objects.create(
            mapping=mapping, target_date=day, retrieved_at=at, content_sha256="a" * 64
        )
        start, _ = kgup_day_bounds(day)
        OfficialScheduleHour.objects.bulk_create(
            OfficialScheduleHour(
                snapshot=snapshot, interval_start=start + timedelta(hours=i), planned_mwh=units
            )
            for i in range(24)
        )
        return snapshot

    legacy(0, 1)
    multi = legacy(1, 2)
    contradicted = legacy(2, 1).mapping
    contradicted.catalogue_contradicted_on = contradicted.starts_on
    contradicted.save(update_fields=("catalogue_contradicted_on",))
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return lab, revised, multi, contradicted, connected
