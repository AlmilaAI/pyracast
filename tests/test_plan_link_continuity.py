import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.migrations.operations.special import RunSQL
from django.test import Client
from django.urls import reverse

from pyracast import schema_objects
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
    OfficialScheduleHour,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleSource,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_scheduler import request_official_schedule_recheck
from pyracast.metering.official_schedule_status import schedule_steps
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
    confirm_official_schedule_basis,
    discover_official_schedule_mapping,
    revoke_official_schedule,
)
from pyracast.plants.capacity import Values
from pyracast.plants.models import MeasurementBasis, PlantEvent, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ProductionChange, change_production
from tests.support.api import verified_admin
from tests.support.domain import NOW, make_system
from tests.support.official_schedule import (
    record_basis,
    record_link,
    stored_snapshot,
    verified_schedule,
)
from tests.support.plan_link import (
    DAYS,
    DISCOVERY,
    FIRST_DAY,
    LAST_DAY,
    MISTYPED_CODE,
    ORGANIZATION,
    OTHER_CODE,
    OTHER_REALTIME_ID,
    OTHER_UNIT,
    PLAN,
    PLANT_CODE,
    REALTIME_ID,
    RECONNECT_DAY,
    SECOND_UNIT,
    UNIT,
    PlanLinkWorld,
    WorkbookPlanDay,
    expected_differences,
    market_time,
    measured_noon,
    planned_noon,
)
from tests.support.plan_link import plan_link_world as plan_link_world
from tests.support.support_visits import editing_on, operator_in_visit, support_headers

pytestmark = pytest.mark.django_db(transaction=True)

CHANGED_UNIT_CODE = "40W000000000941X"
CATALOGUE_ROUND = [
    "power-plant-list-by-organization-id",
    "uevcb-list-by-power-plant-id",
    "organization-list",
    "uevcb-list-bulk",
]


def _basis_rows(mapping: OfficialScheduleMapping) -> list[tuple[object, ...]]:
    return list(
        OfficialScheduleBasis.objects.filter(mapping=mapping).values_list(
            "pk", "starts_on", "measurement_basis", "confirmed_by_id", "confirmed_at"
        )
    )


def _plan_link_events(world: PlanLinkWorld) -> list[tuple[str, object]]:
    events = PlantEvent.objects.filter(plant=world.plant, action__startswith="plan_link")
    return [(event.action, event.details["revision"]) for event in events.order_by("pk")]


def _assert_link_kept(
    world: PlanLinkWorld, mapping: OfficialScheduleMapping, confirmed: list[tuple[object, ...]]
) -> None:
    automatic = OfficialScheduleMapping.objects.filter(
        plant=world.plant, source=OfficialScheduleSource.EPIAS_PMS
    )
    assert list(automatic) == [mapping]
    mapping.refresh_from_db()
    current = world.connection()
    last = EpiasConnectionRevision.objects.get(connection=current, revision=current.revision)
    assert (
        mapping.connection_revision_id
        == EpiasConnectionRevision.objects.get(connection=current, revision=1).pk
    )
    assert mapping.verified_revision_id == last.pk
    assert (mapping.ends_before, mapping.revoked_at, mapping.revoked_by_id) == (None, None, None)
    assert _basis_rows(mapping) == confirmed
    assert _plan_link_events(world) == [
        ("plan_link_started", 1),
        ("plan_link_reverified", last.revision),
    ]


def _collect_rest_and_read(world: PlanLinkWorld) -> None:
    world.discover()
    for day in DAYS[1:]:
        world.collect(day)
    world.meter_readings()


def test_an_operator_disconnect_and_reconnect_keeps_the_plan_link_and_its_confirmed_basis(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    world.operator_reconnect()
    _collect_rest_and_read(world)

    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == expected_differences()
        assert all(
            plan and plan["measurement_basis_matches"] for plan in world.comparison(member).values()
        )
    _assert_link_kept(world, mapping, confirmed)


def test_a_mistyped_code_corrected_before_it_connects_keeps_the_plan_link(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.save_code(MISTYPED_CODE)
    world.look_up()
    world.save_code(PLANT_CODE)
    world.look_up()
    for day in DAYS[1:]:
        world.collect(day)
    world.meter_readings()

    assert not EpiasConnectionRevision.objects.filter(eic=MISTYPED_CODE).exists()
    assert world.connection().eic == PLANT_CODE
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == expected_differences()
    mapping.refresh_from_db()
    assert mapping.verified_revision_id == mapping.connection_revision_id
    assert (mapping.ends_before, mapping.revoked_at, mapping.revoked_by_id) == (None, None, None)
    assert _basis_rows(mapping) == confirmed
    assert _plan_link_events(world) == [("plan_link_started", 1)]


def test_a_new_realtime_id_for_the_same_plant_code_keeps_the_plan_link(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    world.meter_readings((FIRST_DAY,))
    replacement = REALTIME_ID + 2
    world.server.realtime = {replacement: PLANT_CODE}
    world.operator_reconnect()
    assert world.connection().provider_plant_id == replacement
    world.discover()
    for day in DAYS[1:]:
        world.collect(day)
    world.meter_readings(DAYS[1:])

    later = expected_differences(DAYS[1:], replacement)
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == {FIRST_DAY: None, **later}
    _assert_link_kept(world, mapping, confirmed)


KEPT = ("catalogue_plant_id", "unit_id", "organization")
CHANGED = ("unit_code", "unit_added", "unit_removed")


def _catalogue_change(world: PlanLinkWorld, change: str) -> None:
    organization, unit_id, unit_code = ORGANIZATION, *UNIT
    units = {
        "catalogue_plant_id": [(organization, unit_id, unit_code)],
        "unit_id": [(organization, 941, unit_code)],
        "organization": [(organization + 1, unit_id, unit_code)],
        "unit_code": [(organization, unit_id, CHANGED_UNIT_CODE)],
        "unit_added": [(organization, unit_id, unit_code), (organization, *SECOND_UNIT)],
        "unit_removed": [(organization, unit_id, unit_code)],
    }[change]
    world.server.plant_units(
        PLANT_CODE, *units, pms_id=81 if change == "catalogue_plant_id" else 71
    )


@pytest.mark.parametrize("change", KEPT + CHANGED)
def test_only_a_changed_plan_identity_element_starts_a_new_plan_link(
    plan_link_world: PlanLinkWorld, change: str
) -> None:
    world = plan_link_world
    if change == "unit_removed":
        world.server.plant_units(PLANT_CODE, (ORGANIZATION, *UNIT), (ORGANIZATION, *SECOND_UNIT))
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    _catalogue_change(world, change)
    world.operator_reconnect()
    world.discover()

    if change in KEPT:
        _assert_link_kept(world, mapping, confirmed)
        world.collect(RECONNECT_DAY)
        assert OfficialScheduleSnapshot.objects.filter(
            mapping=mapping, target_date=RECONNECT_DAY
        ).exists()
        return
    ended, started = OfficialScheduleMapping.objects.filter(plant=world.plant).order_by("pk")
    assert ended == mapping
    assert (ended.ends_before, ended.revoked_at, ended.revoked_by_id) == (RECONNECT_DAY, None, None)
    assert _basis_rows(ended) == confirmed
    assert started.starts_on == RECONNECT_DAY
    assert started.connection_revision_id == EpiasConnectionRevision.objects.get(revision=2).pk
    assert not OfficialScheduleBasis.objects.filter(mapping=started).exists()


def test_a_renumbered_unit_held_by_another_plant_of_the_workspace_goes_to_review(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    verified_schedule(
        world.system,
        FIRST_DAY - timedelta(days=30),
        world.clock.now,
        name="Neighbour",
        latitude=38,
        provider_plant_id=901,
        plant_eic="40W000000000901N",
        unit=OfficialScheduleUnitInput(31, 941, "40W000000000941N"),
    )
    _catalogue_change(world, "unit_id")
    world.operator_reconnect()
    world.discover()

    job = ScheduleDiscoveryJob.objects.get(connection_revision__revision=2)
    assert (job.status, job.last_error) == (
        EpiasJobStatus.FAILED,
        OfficialScheduleDiscoveryError.AMBIGUOUS,
    )
    assert list(OfficialScheduleMapping.objects.filter(plant=world.plant)) == [mapping]
    assert schedule_steps([world.plant.pk], world.clock.now)[world.plant.pk].review


def test_daily_collection_uses_the_dated_organization_of_an_unchanged_unit(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    _catalogue_change(world, "organization")
    world.collect(RECONNECT_DAY)

    snapshot = OfficialScheduleSnapshot.objects.get(mapping=mapping, target_date=RECONNECT_DAY)
    assert [series["organization_id"] for series in snapshot.unit_series] == [ORGANIZATION + 1]


def _assert_plan_kept_without_difference(world: PlanLinkWorld, member: User, day: date) -> None:
    from pyracast.metering.official_schedules import official_schedule_hours

    day_start = market_time(day, 0)
    stored_hours = official_schedule_hours(
        world.plant, day_start, day_start + timedelta(days=1), known_by=NOW
    )
    noon = next(h for h in stored_hours if h.interval_start == market_time(day, 12))
    assert float(noon.planned_mwh) == float(planned_noon(day))
    assert noon.matches_meter is False
    assert world.comparison(member)[day] is None
    assert world.workbook_plans(member)[day] == WorkbookPlanDay(None, None, None)


@pytest.mark.parametrize("discovered", [False, True], ids=["unchecked", "checked"])
def test_a_switch_to_another_plant_and_back_asks_again_and_never_mixes_plants(
    plan_link_world: PlanLinkWorld, discovered: bool
) -> None:
    world = plan_link_world
    first = world.confirmed_link()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.save_code(OTHER_CODE)
    world.look_up()
    assert world.connection().eic == OTHER_CODE
    if discovered:
        world.discover()
        other = OfficialScheduleMapping.objects.get(plant=world.plant, plant_eic=OTHER_CODE)
        world.confirm_basis(other)
        world.collect(RECONNECT_DAY)
    world.meter_readings(DAYS[:2])

    own_plan = float(planned_noon(RECONNECT_DAY, OTHER_UNIT[0]))
    own_difference = own_plan - measured_noon(RECONNECT_DAY, OTHER_REALTIME_ID)
    between = {
        FIRST_DAY: None,
        RECONNECT_DAY: own_difference if discovered else None,
        LAST_DAY: None,
    }
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == between
        _assert_plan_kept_without_difference(world, member, FIRST_DAY)
        own_day = world.workbook_plans(member)[RECONNECT_DAY]
        if discovered:
            assert own_day == WorkbookPlanDay(own_plan, own_difference, (own_plan, own_difference))
        else:
            assert own_day == WorkbookPlanDay(None, None, None)

    world.clock.at(market_time(LAST_DAY, 11))
    world.save_code(PLANT_CODE)
    world.look_up()
    world.discover()
    returned = OfficialScheduleMapping.objects.filter(plant=world.plant).order_by("pk").last()
    assert returned is not None
    assert returned.pk != first.pk
    assert (returned.plant_eic, returned.starts_on) == (PLANT_CODE, LAST_DAY)
    assert returned.connection_revision_id == EpiasConnectionRevision.objects.get(revision=3).pk
    assert not OfficialScheduleBasis.objects.filter(mapping=returned).exists()
    first.refresh_from_db()
    assert first.ends_before == (RECONNECT_DAY if discovered else LAST_DAY)


def test_a_plan_is_not_compared_with_production_entered_while_another_code_awaits_its_check(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.confirmed_link()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    _store_other_code_configuration_disconnected(world)
    assert not world.connection().enabled
    _reading_under_current_configuration(world, FIRST_DAY)

    for member in (world.system.member, world.viewer):
        _assert_plan_kept_without_difference(world, member, FIRST_DAY)


def _store_other_code_configuration_disconnected(world: PlanLinkWorld) -> None:
    from pyracast.metering.models import EpiasConnection
    from pyracast.plants.models import Plant, PlantConfiguration

    world.plant.refresh_from_db()
    current = world.plant.current_configuration
    assert current is not None
    other_cfg = PlantConfiguration.objects.create(
        plant=world.plant,
        region=current.region,
        binding=current.binding,
        region_revision=current.region_revision,
        latitude=current.latitude,
        longitude=current.longitude,
        timezone=current.timezone,
        created_by=world.system.member,
        revision=current.revision + 1,
        production_start=current.production_start,
        measurement_basis=current.measurement_basis,
        eic=OTHER_CODE,
        code_run=0,
    )
    Plant.objects.filter(pk=world.plant.pk).update(current_configuration=other_cfg)
    world.plant.refresh_from_db()
    EpiasConnection.objects.filter(plant=world.plant).update(enabled=False)
    from django.db import transaction

    from pyracast.metering.official_schedule_knowledge import record_knowledge

    with transaction.atomic():
        record_knowledge(world.plant.pk)


def _reading_under_current_configuration(world: PlanLinkWorld, day: date) -> None:
    world.plant.refresh_from_db()
    configuration = world.plant.current_configuration
    assert configuration is not None
    assert configuration.eic == OTHER_CODE
    noon = market_time(day, 12)
    ProductionObservation.objects.create(
        plant=world.plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        code_run=configuration.code_run,
        starts_at=noon,
        ends_at=noon + timedelta(hours=1),
        energy_mwh=float(measured_noon(day, OTHER_REALTIME_ID)),
        recorded_by=world.system.member,
        source="meter",
        quality="valid",
    )


@pytest.mark.parametrize("connected", [False, True], ids=["awaiting_check", "connected"])
def test_a_manual_plan_is_compared_only_with_production_of_the_plant_code_it_was_set_for(
    plan_link_world: PlanLinkWorld, connected: bool
) -> None:
    world = plan_link_world
    world.connect()
    world.clock.at(market_time(FIRST_DAY, 10))
    configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=FIRST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *UNIT),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    world.collect(FIRST_DAY)
    world.meter_readings((FIRST_DAY,))
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member)[FIRST_DAY] == expected_differences()[FIRST_DAY]
    world.collect(RECONNECT_DAY)

    world.clock.at(market_time(RECONNECT_DAY, 17))
    if connected:
        world.save_code(OTHER_CODE)
        world.look_up()
        assert world.connection().eic == OTHER_CODE
        world.meter_readings((RECONNECT_DAY,))
    else:
        _store_other_code_configuration_disconnected(world)
        assert not world.connection().enabled
        _reading_under_current_configuration(world, RECONNECT_DAY)

    for member in (world.system.member, world.viewer):
        for day in (FIRST_DAY, RECONNECT_DAY):
            _assert_plan_kept_without_difference(world, member, day)


def test_a_manual_plan_whose_plant_code_was_never_recorded_is_not_compared(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.clock.at(market_time(FIRST_DAY, 10))
    legacy = OfficialScheduleMapping.objects.create(
        plant=world.plant,
        starts_on=FIRST_DAY,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        configured_by=world.operator,
    )
    legacy.units.create(organization_id=ORGANIZATION, uevcb_id=UNIT[0], uevcb_eic=UNIT[1])
    record_link(legacy)
    world.collect(FIRST_DAY)
    world.meter_readings((FIRST_DAY,))

    for member in (world.system.member, world.viewer):
        _assert_plan_kept_without_difference(world, member, FIRST_DAY)


@pytest.mark.parametrize("purge", ["before", "between", "after", "never"])
@pytest.mark.parametrize("discovered", [False, True], ids=["unchecked", "checked"])
def test_another_workspace_cannot_break_or_heal_a_plan_link(
    plan_link_world: PlanLinkWorld, discovered: bool, purge: str
) -> None:
    from pyracast.trash import purge_expired, trash_region

    world = plan_link_world
    first = world.confirmed_link()
    basis = _basis_rows(first)
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.remove_code()
    other = world.other_workspace_plant(PLANT_CODE)
    world.connect_verified(other, REALTIME_ID, PLANT_CODE)
    assert world.connection(other).enabled
    if discovered:
        world.discover()
        assert OfficialScheduleMapping.objects.filter(plant=other).exists()

    def purge_other() -> None:
        tenant = other.region.tenant_id
        owner = Membership.objects.get(tenant_id=tenant, role=WorkspaceRole.ADMIN).user
        trash_region(Member(owner), tenant, other.region_id)
        assert purge_expired(world.clock.now + timedelta(days=31))["plants"] == 1
        assert not OfficialScheduleMapping.objects.filter(plant=other).exists()

    world.clock.at(market_time(RECONNECT_DAY, 14))
    world.remove_code(other)
    if purge == "before":
        purge_other()
    world.save_code(PLANT_CODE)
    world.look_up()
    assert world.connection().enabled
    if purge == "between":
        purge_other()
    _collect_rest_and_read(world)
    if purge == "after":
        purge_other()
    _assert_link_kept(world, first, basis)
    assert world.plan_differences(world.viewer) == expected_differences()
    assert not OfficialScheduleMapping.objects.filter(plant=other, pk=first.pk).exists()


@pytest.mark.parametrize("interruption", ["backward", "tied", "gap"])
def test_rediscovery_requires_an_unbroken_local_revision_range(
    plan_link_world: PlanLinkWorld, interruption: str
) -> None:
    from pyracast.metering.models import EpiasConnection

    world = plan_link_world
    first = world.confirmed_link()
    if interruption == "gap":
        world.remove_code()
        EpiasConnection.objects.filter(plant=world.plant).update(revision=2)
    else:
        world.clock.at(market_time(RECONNECT_DAY, 15 if interruption == "backward" else 11))
        world.save_code(OTHER_CODE)
        world.look_up()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.save_code(PLANT_CODE)
    world.look_up()
    world.discover()
    new = OfficialScheduleMapping.objects.get(plant=world.plant, ends_before=None)
    assert new.pk != first.pk
    assert new.connection_revision is not None
    assert new.connection_revision.revision == 3
    assert not OfficialScheduleBasis.objects.filter(mapping=new).exists()


def test_simultaneous_readers_keep_separate_plan_hours_and_basis(
    plan_link_world: PlanLinkWorld,
) -> None:
    from pyracast.metering.operations import code_held_continuously

    world = plan_link_world
    first = world.confirmed_link()
    basis = _basis_rows(first)
    other = world.other_workspace_plant(PLANT_CODE)
    world.connect_verified(other, REALTIME_ID, PLANT_CODE)
    world.discover()
    second = OfficialScheduleMapping.objects.get(plant=other)
    assert not _basis_rows(second)
    assert _basis_rows(first) == basis
    left, right = first.connection_revision, second.connection_revision
    assert left is not None
    assert right is not None
    assert not code_held_continuously(world.plant, PLANT_CODE, since=left, through=right)
    assert not code_held_continuously(other, PLANT_CODE, since=left, through=left)
    assert not code_held_continuously(world.plant, OTHER_CODE, since=left, through=left)
    world.collect(RECONNECT_DAY)
    world.run(PLAN)

    def hours(mapping: OfficialScheduleMapping) -> list[tuple[object, ...]]:
        return list(
            OfficialScheduleHour.objects.filter(
                snapshot__mapping=mapping, snapshot__target_date=RECONNECT_DAY
            )
            .order_by("interval_start")
            .values_list("interval_start", "planned_mwh")
        )

    original = hours(first)
    assert len(original) == 24
    assert hours(second) == original
    world.remove_code(other)
    assert hours(first) == original
    assert _basis_rows(first) == basis
    world.disconnect()
    world.reconnect()
    latest = EpiasConnectionRevision.objects.get(connection=world.connection(), revision=2)
    assert code_held_continuously(world.plant, PLANT_CODE, since=left, through=latest)
    assert not code_held_continuously(world.plant, PLANT_CODE, since=latest, through=left)


def test_a_removed_plan_link_stays_removed_across_a_reconnect(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    mapping = OfficialScheduleMapping.objects.get(plant=world.plant)
    assert revoke_official_schedule(mapping.pk, actor=world.operator)
    mapping.refresh_from_db()
    assert mapping.revoked_by_id == world.operator.pk
    removal = PlantEvent.objects.get(plant=world.plant, action="plan_link_revoked")
    assert (removal.actor_id, removal.details["mapping_id"]) == (world.operator.pk, mapping.pk)
    rounds = len(world.server.catalogue_calls())
    assert discover_official_schedule_mapping(world.connection().pk, 1, now=world.clock.now) is None
    world.settle()
    assert len(world.server.catalogue_calls()) == rounds

    world.operator_reconnect()
    world.discover()
    job = ScheduleDiscoveryJob.objects.get(connection_revision__revision=2)
    assert (job.status, job.last_error) == (EpiasJobStatus.FAILED, "revoked")
    assert world.server.catalogue_calls()[rounds:] == CATALOGUE_ROUND
    assert not OfficialScheduleMapping.objects.filter(revoked_at__isnull=True).exists()
    world.clock.at(market_time(RECONNECT_DAY, 12))
    assert DISCOVERY not in world.settle()
    assert world.server.catalogue_calls()[rounds:] == CATALOGUE_ROUND
    assert schedule_steps([world.plant.pk], world.clock.now)[world.plant.pk].review


def test_a_same_day_automatic_closure_does_not_veto_its_plan_identity(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    changed = (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE)
    for hour, units in ((11, changed), (13, (ORGANIZATION, *UNIT)), (15, changed)):
        world.server.plant_units(PLANT_CODE, units)
        world.operator_reconnect(hour)
        world.discover()

    rows = list(OfficialScheduleMapping.objects.filter(plant=world.plant).order_by("pk"))
    assert len(rows) == 4
    closed = rows[1]
    assert closed.revoked_at is not None
    assert closed.revoked_by_id is None
    current = rows[3]
    assert current.revoked_at is None
    assert list(current.units.values_list("uevcb_eic", flat=True)) == [CHANGED_UNIT_CODE]


def test_a_bounded_manual_override_leaves_the_automatic_basis_outside_its_dates(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=RECONNECT_DAY - timedelta(days=5),
        ends_before=FIRST_DAY,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *UNIT),),
    )
    world.operator_reconnect()
    _collect_rest_and_read(world)

    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == expected_differences()
    automatic = OfficialScheduleMapping.objects.get(source=OfficialScheduleSource.EPIAS_PMS)
    assert automatic == mapping
    assert _basis_rows(automatic) == confirmed


@pytest.mark.parametrize("ending", ["expiry", "removal"])
def test_an_override_covering_the_reconnect_day_defers_the_check_until_it_ends(
    plan_link_world: PlanLinkWorld, ending: str
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    world.clock.at(market_time(RECONNECT_DAY, 10))
    manual = configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=RECONNECT_DAY,
        ends_before=LAST_DAY,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *UNIT),),
    )
    rounds = len(world.server.catalogue_calls())
    world.operator_reconnect()
    world.clock.at(market_time(RECONNECT_DAY, 12))
    assert DISCOVERY not in world.settle()
    assert world.server.catalogue_calls()[rounds:] == [
        "power-plant-list-by-organization-id",
        "uevcb-list-by-power-plant-id",
    ]
    assert (
        not OfficialScheduleSnapshot.objects.filter(mapping=mapping)
        .exclude(target_date=FIRST_DAY)
        .exists()
    )
    world.meter_readings()
    assert world.plan_differences(world.viewer)[FIRST_DAY] == expected_differences()[FIRST_DAY]

    if ending == "removal":
        assert revoke_official_schedule(manual.pk, actor=world.operator)
        resumed = RECONNECT_DAY
    else:
        resumed = LAST_DAY
    world.clock.at(market_time(resumed, 11))
    after_override = len(world.server.catalogue_calls())
    world.discover()
    world.collect(resumed)

    assert world.server.catalogue_calls()[after_override : after_override + 4] == CATALOGUE_ROUND
    assert list(OfficialScheduleMapping.objects.filter(source="epias_pms")) == [mapping]
    mapping.refresh_from_db()
    assert (
        OfficialScheduleMapping.objects.values_list("verified_revision__revision", flat=True).get(
            pk=mapping.pk
        )
        == 2
    )
    assert _basis_rows(mapping) == confirmed
    assert OfficialScheduleSnapshot.objects.filter(mapping=mapping, target_date=resumed).exists()
    assert world.plan_differences(world.viewer)[resumed] == expected_differences()[resumed]


@pytest.mark.parametrize("catalogue", ["restored", "changed"])
def test_a_mapping_change_hold_survives_a_reconnect(
    plan_link_world: PlanLinkWorld, catalogue: str
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE))
    world.collect(RECONNECT_DAY)
    hold = ScheduleDiscoveryJob.objects.get(connection_revision=mapping.connection_revision)
    assert hold.last_error == OfficialScheduleDiscoveryError.MAPPING_CHANGED
    if catalogue == "restored":
        world.server.plant_units(PLANT_CODE, (ORGANIZATION, *UNIT))
    world.operator_reconnect(18)
    world.discover()
    world.clock.at(market_time(LAST_DAY, 11))
    for _ in range(6):
        world.step()

    hold.refresh_from_db()
    assert hold.last_error == OfficialScheduleDiscoveryError.MAPPING_CHANGED
    if catalogue == "changed":
        ended, started = OfficialScheduleMapping.objects.order_by("pk")
        assert (ended, ended.ends_before) == (mapping, RECONNECT_DAY)
        assert not ScheduleDiscoveryJob.objects.filter(
            connection_revision=started.connection_revision,
            last_error=OfficialScheduleDiscoveryError.MAPPING_CHANGED,
        ).exists()
        assert OfficialScheduleSnapshot.objects.filter(
            mapping=started, target_date=LAST_DAY
        ).exists()
        world.meter_readings((LAST_DAY,))
        assert world.plan_differences(world.viewer)[LAST_DAY] is None
        assert schedule_steps([world.plant.pk], world.clock.now)[world.plant.pk].basis
        return
    assert list(OfficialScheduleMapping.objects.all()) == [mapping]
    mapping.refresh_from_db()
    assert (
        OfficialScheduleMapping.objects.values_list("verified_revision__revision", flat=True).get(
            pk=mapping.pk
        )
        == 2
    )
    assert not OfficialScheduleSnapshot.objects.filter(
        mapping=mapping, target_date__in=(RECONNECT_DAY, LAST_DAY)
    ).exists()
    assert not OfficialScheduleJob.objects.filter(
        mapping=mapping, target_date=LAST_DAY, status=EpiasJobStatus.RUNNING
    ).exists()
    assert schedule_steps([world.plant.pk], world.clock.now)[world.plant.pk].review
    assert request_official_schedule_recheck(
        world.operator, world.plant.pk, FIRST_DAY, now=world.clock.now
    )
    world.run(PLAN)
    recheck = OfficialScheduleJob.objects.get(mapping=mapping, target_date=FIRST_DAY)
    assert recheck.status == EpiasJobStatus.SUCCEEDED


def _event_rows(world: PlanLinkWorld) -> list[tuple[str, int | None, dict[str, Any]]]:
    return [
        (event.action, event.actor_id, event.details)
        for event in PlantEvent.objects.filter(plant=world.plant)
        .filter(action__startswith="plan_")
        .order_by("pk")
    ]


def _revoke_then_fail(world: PlanLinkWorld, mapping: OfficialScheduleMapping) -> None:
    with transaction.atomic():
        revoke_official_schedule(mapping.pk, actor=world.operator)
        raise RuntimeError


def test_each_plan_link_transition_records_one_event_in_its_transaction(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    first = OfficialScheduleMapping.objects.get()
    assert (
        discover_official_schedule_mapping(world.connection().pk, 1, now=world.clock.now) == first
    )
    world.clock.at(market_time(FIRST_DAY, 10))
    world.confirm_basis(first)
    world.confirm_basis(first)
    with pytest.raises(RuntimeError):
        _revoke_then_fail(world, first)
    world.operator_reconnect()
    world.discover()
    assert (
        discover_official_schedule_mapping(world.connection().pk, 2, now=world.clock.now) == first
    )
    world.operator_reconnect(13)
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE))
    world.discover()
    second = OfficialScheduleMapping.objects.exclude(pk=first.pk).get()
    assert revoke_official_schedule(second.pk, actor=world.operator)
    manual = configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=LAST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )

    operator = world.operator.pk
    link = {"source": "epias_pms", "measurement_basis": None}
    assert _event_rows(world) == [
        (
            "plan_link_started",
            None,
            {
                **link,
                "mapping_id": first.pk,
                "starts_on": first.starts_on.isoformat(),
                "ends_before": None,
                "revision": 1,
            },
        ),
        (
            "plan_basis_confirmed",
            operator,
            {
                "mapping_id": first.pk,
                "starts_on": first.starts_on.isoformat(),
                "measurement_basis": "net_export",
            },
        ),
        (
            "plan_link_reverified",
            None,
            {
                **link,
                "mapping_id": first.pk,
                "starts_on": first.starts_on.isoformat(),
                "ends_before": None,
                "revision": 2,
                "previous_revision": 1,
            },
        ),
        (
            "plan_link_ended",
            None,
            {
                **link,
                "mapping_id": first.pk,
                "starts_on": first.starts_on.isoformat(),
                "ends_before": RECONNECT_DAY.isoformat(),
                "revision": 2,
            },
        ),
        (
            "plan_link_started",
            None,
            {
                **link,
                "mapping_id": second.pk,
                "starts_on": RECONNECT_DAY.isoformat(),
                "ends_before": None,
                "revision": 3,
            },
        ),
        (
            "plan_link_revoked",
            operator,
            {
                **link,
                "mapping_id": second.pk,
                "starts_on": RECONNECT_DAY.isoformat(),
                "ends_before": None,
                "revision": 3,
            },
        ),
        (
            "plan_link_started",
            operator,
            {
                "source": "manual",
                "measurement_basis": "net_export",
                "mapping_id": manual.pk,
                "starts_on": LAST_DAY.isoformat(),
                "ends_before": None,
                "revision": None,
            },
        ),
    ]


CONSOLE_TEXTS = {
    "en": (
        (
            "Plan link started",
            "Plan link checked again",
            "Plan link ended",
            "Plan link removed",
            "What the plan measures was confirmed",
        ),
        "A platform administrator removed this plan link",
        "Removes every automatic link of this plant EIC to exactly these market units, "
        "for all dates. "
        "Automatic matching will not add them again.",
    ),
    "tr": (
        (
            "Plan ba\u011flant\u0131s\u0131 ba\u015flad\u0131",
            "Plan ba\u011flant\u0131s\u0131 yeniden do\u011fruland\u0131",
            "Plan ba\u011flant\u0131s\u0131 bitti",
            "Plan ba\u011flant\u0131s\u0131 kald\u0131r\u0131ld\u0131",
            "Plan\u0131n neyi \u00f6l\u00e7t\u00fc\u011f\u00fc onayland\u0131",
        ),
        "Bu plan ba\u011flant\u0131s\u0131n\u0131 bir platform y\u00f6neticisi kald\u0131rd\u0131",
        "Bu santral EIC kodunun tam olarak bu piyasa birimlerine olan t\u00fcm otomatik "
        "ba\u011flant\u0131lar\u0131n\u0131 t\u00fcm tarihler i\u00e7in kald\u0131r\u0131r. "
        "Otomatik e\u015fle\u015ftirme onlar\u0131 yeniden eklemez.",
    ),
}


def test_the_console_shows_plan_link_records_and_what_a_removal_stops_in_both_languages(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    first = world.confirmed_link()
    world.operator_reconnect()
    world.discover()
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE))
    world.operator_reconnect(13)
    world.discover()
    assert revoke_official_schedule(
        OfficialScheduleMapping.objects.exclude(pk=first.pk).get().pk, actor=world.operator
    )
    world.operator_reconnect(15)
    world.discover()
    configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=FIRST_DAY - timedelta(days=10),
        ends_before=FIRST_DAY - timedelta(days=5),
        units=(OfficialScheduleUnitInput(ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE),),
    )
    console, _ = verified_admin()
    records = reverse("admin:plants_plantevent_changelist")
    schedule = reverse("admin:workspace_official_schedules", args=(world.plant.region_id,))
    for language, (labels, revoked, removal) in CONSOLE_TEXTS.items():
        headers = {"Accept-Language": language}
        listing = console.get(records, headers=headers)
        assert listing.status_code == 200
        assert all(label in listing.content.decode() for label in labels)
        page = console.get(f"{schedule}?advanced=1", headers=headers)
        assert page.status_code == 200
        content = page.content.decode()
        assert revoked in content
        assert content.count(removal) == 1
        assert content.count(f'aria-describedby="revoke-help-{first.pk}"') == 1


def test_plan_differences_stay_inside_their_workspace_and_support_visits_read_them(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.confirmed_link()
    world.operator_reconnect()
    _collect_rest_and_read(world)
    outsider = world.other_workspace_plant(OTHER_CODE)
    stranger = Membership.objects.get(tenant=outsider.region.tenant, role=WorkspaceRole.ADMIN).user
    world.clock.at(NOW)
    reader = Client()
    reader.force_login(stranger)
    assert reader.get(world.performance_path()).status_code == 403

    client, visit = operator_in_visit(world.system.tenant)
    headers = support_headers(client, visit)
    assert world.plan_differences(visit.user, client=client, headers=headers) == (
        expected_differences()
    )
    editing_on(client, visit)
    assert world.plan_differences(visit.user, client=client, headers=headers) == (
        expected_differences()
    )


def test_after_a_closure_a_confirmation_inside_the_reviewed_period_succeeds(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    ended = OfficialScheduleMapping.objects.get()
    world.server.plant_units(PLANT_CODE, (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE))
    world.operator_reconnect()
    world.discover()
    ended.refresh_from_db()
    assert ended.ends_before == RECONNECT_DAY

    inside = confirm_official_schedule_basis(
        ended.pk,
        actor=world.operator,
        starts_on=FIRST_DAY,
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    assert inside.mapping_id == ended.pk
    with pytest.raises(EpiasError, match="invalid_epias_schedule_period"):
        confirm_official_schedule_basis(
            ended.pk,
            actor=world.operator,
            starts_on=RECONNECT_DAY,
            measurement_basis=MeasurementBasis.NET_EXPORT,
        )


def _live_shape(world: PlanLinkWorld) -> tuple[OfficialScheduleMapping, OfficialScheduleMapping]:
    world.connect()
    world.operator_reconnect(8, FIRST_DAY)
    first, second = EpiasConnectionRevision.objects.order_by("revision")
    mappings = []
    for revision, starts_on, ends_before in (
        (first, RECONNECT_DAY - timedelta(days=30), RECONNECT_DAY),
        (second, RECONNECT_DAY, None),
    ):
        mapping = OfficialScheduleMapping.objects.create(
            plant=world.plant,
            starts_on=starts_on,
            ends_before=ends_before,
            source=OfficialScheduleSource.EPIAS_PMS,
            connection_revision=revision,
            verified_revision=revision,
            plant_eic=PLANT_CODE,
            pms_plant_id=71,
        )
        mapping.units.create(organization_id=ORGANIZATION, uevcb_id=UNIT[0], uevcb_eic=UNIT[1])
        record_basis(
            OfficialScheduleBasis.objects.create(
                mapping=mapping,
                starts_on=starts_on,
                measurement_basis=MeasurementBasis.NET_EXPORT,
                confirmed_by=world.operator,
                confirmed_at=market_time(FIRST_DAY, 9),
            )
        )
        record_link(mapping)
        mappings.append(mapping)
    return mappings[0], mappings[1]


def test_removing_an_ended_plan_link_removes_every_period_of_its_market_units(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    ended, current = _live_shape(world)
    world.clock.at(market_time(FIRST_DAY, 12))
    world.collect(FIRST_DAY)
    world.server.before_plan = lambda: revoke_official_schedule(ended.pk, actor=world.operator)
    world.collect(RECONNECT_DAY)
    world.server.before_plan = lambda: None

    removals = PlantEvent.objects.filter(action="plan_link_revoked").order_by("details__mapping_id")
    assert [(event.details["mapping_id"], event.actor_id) for event in removals] == [
        (ended.pk, world.operator.pk),
        (current.pk, world.operator.pk),
    ]
    assert not OfficialScheduleMapping.objects.filter(revoked_by__isnull=True).exists()
    job = OfficialScheduleJob.objects.get(mapping=current, target_date=RECONNECT_DAY)
    assert job.status == EpiasJobStatus.SUPERSEDED
    assert not OfficialScheduleSnapshot.objects.filter(target_date=RECONNECT_DAY).exists()
    world.meter_readings()
    assert world.comparison(world.viewer) == dict.fromkeys(DAYS)

    world.operator_reconnect(14)
    world.discover()
    discovery = ScheduleDiscoveryJob.objects.get(connection_revision__revision=3)
    assert discovery.last_error == "revoked"


def test_removing_a_manual_link_leaves_the_automatic_links(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    ended, current = _live_shape(world)
    manual = configure_official_schedule(
        world.plant.pk,
        actor=world.operator,
        starts_on=LAST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *UNIT),),
    )
    assert revoke_official_schedule(manual.pk, actor=world.operator)
    assert set(OfficialScheduleMapping.objects.filter(revoked_at__isnull=True)) == {ended, current}
    manual.refresh_from_db()
    assert manual.revoked_by_id == world.operator.pk


def _refused(update: Any) -> None:
    with pytest.raises(IntegrityError) as refusal, transaction.atomic():
        update()
    assert getattr(refusal.value.__cause__, "sqlstate", None) == "23514"


def test_the_plan_link_identity_guard_allows_only_a_later_check_of_the_same_plant_code(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    mapping = OfficialScheduleMapping.objects.get()
    world.operator_reconnect()
    world.clock.at(market_time(RECONNECT_DAY, 13))
    world.save_code(OTHER_CODE)
    world.look_up()
    first, second, other_code = EpiasConnectionRevision.objects.order_by("revision")
    neighbour = verified_schedule(
        world.system,
        FIRST_DAY,
        world.clock.now,
        name="Neighbour",
        latitude=38,
        provider_plant_id=OTHER_REALTIME_ID + 1,
        plant_eic="40W000000000801N",
        unit=OfficialScheduleUnitInput(31, 971, "40W000000000971N"),
    )
    rows = OfficialScheduleMapping.objects.filter(pk=mapping.pk)

    _refused(
        lambda: OfficialScheduleMapping.objects.create(
            plant=world.plant,
            starts_on=LAST_DAY + timedelta(days=5),
            revoked_at=world.clock.now,
            source=OfficialScheduleSource.EPIAS_PMS,
            connection_revision=first,
            verified_revision=second,
            plant_eic=PLANT_CODE,
            pms_plant_id=71,
        )
    )
    rows.update(verified_revision=second)
    _refused(lambda: rows.update(verified_revision=first))
    _refused(lambda: rows.update(verified_revision=neighbour.connection_revision))
    _refused(lambda: rows.update(verified_revision=other_code))
    _refused(lambda: rows.update(revoked_by=world.operator))
    rows.update(revoked_at=world.clock.now, revoked_by=world.operator)
    _refused(lambda: rows.update(revoked_by=world.system.member))
    _refused(lambda: rows.update(revoked_by=None))
    assert OfficialScheduleMapping.objects.get(pk=mapping.pk).verified_revision_id == second.pk


def test_p16_removed_code_keeps_plan_comparison_and_unconnected_manual_link_compares(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.confirmed_link()
    world.clock.at(NOW)
    world.plant.refresh_from_db()
    assert world.plant.current_configuration_id is not None
    day_changes = [
        ProductionChange(
            market_time(FIRST_DAY, hour),
            market_time(FIRST_DAY, hour) + timedelta(hours=1),
            None,
            "set",
            Decimal(str(5.0 if hour == 12 else 0.0)),
        )
        for hour in range(24)
    ]
    change_production(
        Member(world.system.member),
        world.system.tenant.pk,
        world.system.region.pk,
        world.plant.pk,
        configuration_id=world.plant.current_configuration_id,
        unit="MWh",
        changes=day_changes,
    )
    expected_diff = float(planned_noon(FIRST_DAY)) - 5.0
    client = Client()
    client.force_login(world.system.member)
    plant_url = (
        f"/api/tenants/{world.system.tenant.pk}/regions/{world.system.region.pk}"
        f"/plants/{world.plant.pk}/"
    )

    # Companion baseline defect check: old PUT with eic="" cleared config.eic and blanked plan.
    put_blank = client.put(
        plant_url,
        {
            "name": world.plant.name,
            "expected_revision": world.plant.parameters_revision,
            "production_start": date(2025, 10, 23).isoformat(),
            "mounting_type": "fixed",
            "eic": "",
        },
        content_type="application/json",
    )
    assert world.plan_differences(world.system.member)[FIRST_DAY] == expected_diff
    assert put_blank.status_code == 400

    # Dedicated remove keeps configuration.eic=PLANT_CODE so entries still compare with A's plan.
    code_url = f"{plant_url}code/"
    state = client.get(code_url)
    assert state.status_code == 200, state.content
    removed = client.post(
        code_url,
        {
            "operation": "remove",
            "code": PLANT_CODE,
            "expected_version": state.json()["version"],
        },
        content_type="application/json",
    )
    assert removed.status_code == 200, removed.content
    assert not world.connection().enabled
    world.plant.refresh_from_db()
    assert world.plant.current_configuration is not None
    assert world.plant.current_configuration.eic == PLANT_CODE
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member)[FIRST_DAY] == expected_diff

    # Unconnected plant with a manual schedule compares its entries with its manual plan.
    manual_sys = make_system(approved=True, label="p16-manual")
    manual_plant = create_plant(
        Member(manual_sys.member),
        manual_sys.tenant.pk,
        manual_sys.region.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Manual"),
        Values(100, 130, date(2025, 10, 23)),
    )
    assert manual_plant.current_configuration_id is not None
    manual_link = configure_official_schedule(
        manual_plant.pk,
        actor=manual_sys.admin,
        starts_on=FIRST_DAY,
        ends_before=None,
        units=(OfficialScheduleUnitInput(ORGANIZATION, *UNIT),),
        measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    snap = stored_snapshot(manual_link, FIRST_DAY, NOW)
    for hour in range(24):
        OfficialScheduleHour.objects.create(
            snapshot=snap,
            interval_start=market_time(FIRST_DAY, hour),
            planned_mwh=planned_noon(FIRST_DAY) if hour == 12 else 0,
        )
    change_production(
        Member(manual_sys.member),
        manual_sys.tenant.pk,
        manual_sys.region.pk,
        manual_plant.pk,
        configuration_id=manual_plant.current_configuration_id,
        unit="MWh",
        changes=day_changes,
    )
    manual_client = Client()
    manual_client.force_login(manual_sys.member)
    perf = manual_client.get(
        f"/api/tenants/{manual_sys.tenant.pk}/regions/{manual_sys.region.pk}"
        f"/plants/{manual_plant.pk}/performance/",
        {
            "start_date": FIRST_DAY.isoformat(),
            "end_date": FIRST_DAY.isoformat(),
        },
    )
    assert perf.status_code == 200, perf.content
    noon = next(
        row
        for row in perf.json()["days"][0]["hours"]
        if datetime.fromisoformat(row["start"]).astimezone(MARKET_ZONE).hour == 12
    )
    assert noon["planned_energy_mwh"] - noon["actual_energy_mwh"] == expected_diff


def test_manual_plan_links_accept_null_blank_and_valid_plant_eic_values(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    first = OfficialScheduleMapping.objects.create(
        plant=world.plant, starts_on=FIRST_DAY, ends_before=RECONNECT_DAY, plant_eic=None
    )
    second = OfficialScheduleMapping.objects.create(
        plant=world.plant, starts_on=RECONNECT_DAY, ends_before=LAST_DAY, plant_eic=""
    )
    third = OfficialScheduleMapping.objects.create(
        plant=world.plant, starts_on=LAST_DAY, plant_eic=PLANT_CODE
    )
    assert (first.plant_eic, second.plant_eic, third.plant_eic) == (None, "", PLANT_CODE)


@pytest.mark.parametrize("bad_eic", ["not-an-eic", "40w000000000841z"])
@pytest.mark.parametrize("revoked", [False, True], ids=["active", "revoked"])
def test_manual_plan_links_reject_malformed_plant_eic_even_when_revoked(
    plan_link_world: PlanLinkWorld, bad_eic: str, revoked: bool
) -> None:
    world = plan_link_world
    with pytest.raises(IntegrityError) as refusal, transaction.atomic():
        OfficialScheduleMapping.objects.create(
            plant=world.plant,
            starts_on=FIRST_DAY,
            plant_eic=bad_eic,
            revoked_at=market_time(FIRST_DAY, 12) if revoked else None,
        )
    assert getattr(refusal.value.__cause__, "sqlstate", None) == "23514"


def test_provenance_check_forbids_manual_connection_revision_and_automatic_contradiction(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    revision = EpiasConnectionRevision.objects.get()
    with pytest.raises(IntegrityError) as manual_refusal, transaction.atomic():
        OfficialScheduleMapping.objects.create(
            plant=world.plant,
            starts_on=FIRST_DAY,
            source=OfficialScheduleSource.MANUAL,
            connection_revision=revision,
            plant_eic=PLANT_CODE,
        )
    assert getattr(manual_refusal.value.__cause__, "sqlstate", None) == "23514"

    with pytest.raises(IntegrityError) as automatic_refusal, transaction.atomic():
        OfficialScheduleMapping.objects.create(
            plant=world.plant,
            starts_on=FIRST_DAY,
            source=OfficialScheduleSource.EPIAS_PMS,
            connection_revision=revision,
            verified_revision=revision,
            plant_eic=PLANT_CODE,
            pms_plant_id=71,
            catalogue_contradicted_on=FIRST_DAY,
        )
    assert getattr(automatic_refusal.value.__cause__, "sqlstate", None) == "23514"


def test_catalogue_contradiction_date_is_write_once_while_allowing_close_and_revoke(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = OfficialScheduleMapping.objects.create(
        plant=world.plant, starts_on=FIRST_DAY, plant_eic=PLANT_CODE
    )
    mapping.catalogue_contradicted_on = FIRST_DAY
    mapping.save(update_fields=("catalogue_contradicted_on",))

    for replacement in (LAST_DAY, None):
        with pytest.raises(IntegrityError) as refusal, transaction.atomic():
            OfficialScheduleMapping.objects.filter(pk=mapping.pk).update(
                catalogue_contradicted_on=replacement
            )
        assert getattr(refusal.value.__cause__, "sqlstate", None) == "23514"

    mapping.ends_before = RECONNECT_DAY
    mapping.save(update_fields=("ends_before",))
    mapping.revoked_at = market_time(RECONNECT_DAY, 12)
    mapping.revoked_by = world.operator
    mapping.save(update_fields=("revoked_at", "revoked_by"))
    mapping.refresh_from_db()
    assert (
        mapping.catalogue_contradicted_on,
        mapping.ends_before,
        mapping.revoked_by_id,
    ) == (FIRST_DAY, RECONNECT_DAY, world.operator.pk)


@pytest.mark.parametrize(
    ("app_label", "migration", "expected_digest"),
    [
        (
            "metering",
            "0006_official_plant_schedules",
            "f0600228ef16698485e4b40b37641fd6dfd7853cda54f15dc56ff99147faaa74",
        ),
        (
            "metering",
            "0014_plan_link_continuity",
            "8ec196ca69613281613b7c5827de769b001b478eed03b360f1b63515fe943035",
        ),
        (
            "forecasts",
            "0003_lease_import_and_archive_checks",
            "34553f317cc6626dc22924c82b32293d9a59133f2ff02475c93c0087feb1d1de",
        ),
        (
            "forecasts",
            "0007_remove_weather_reference",
            "dc1e498bb8a8b68c03a75c296e90e56fba809aa203d8aad6f5e3cf058ba7646e",
        ),
    ],
)
def test_earlier_trigger_migrations_keep_identical_forward_and_reverse_sql(
    app_label: str, migration: str, expected_digest: str
) -> None:
    ops = schema_objects.operations(app_label, migration)
    assert len(ops) == 1
    (operation,) = ops
    assert isinstance(operation, RunSQL)
    digest = sha256(json.dumps([(operation.sql, operation.reverse_sql)]).encode()).hexdigest()
    assert digest == expected_digest
