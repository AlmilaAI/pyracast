from datetime import date, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.urls import reverse

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.epias import EpiasError
from pyracast.metering.models import (
    EpiasConnectionRevision,
    EpiasJobStatus,
    OfficialScheduleBasis,
    OfficialScheduleDiscoveryError,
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
from pyracast.plants.models import MeasurementBasis, PlantEvent
from tests.support.api import verified_admin
from tests.support.domain import NOW
from tests.support.migrations import forward, migrate, migrate_schema
from tests.support.official_schedule import verified_schedule
from tests.support.plan_link import (
    DAYS,
    DISCOVERY,
    FIRST_DAY,
    LAST_DAY,
    MISTYPED_CODE,
    ORGANIZATION,
    OTHER_CODE,
    OTHER_REALTIME_ID,
    PLAN,
    PLANT_CODE,
    REALTIME_ID,
    RECONNECT_DAY,
    SECOND_UNIT,
    TODAY,
    UNIT,
    PlanLinkWorld,
    expected_differences,
    market_time,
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


def _revisions() -> list[EpiasConnectionRevision]:
    return list(EpiasConnectionRevision.objects.order_by("connection_id", "revision"))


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


def _operator_reconnect(world: PlanLinkWorld, hour: int = 11, day: date = RECONNECT_DAY) -> None:
    world.clock.at(market_time(day, hour))
    world.disconnect()
    world.reconnect()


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
    _operator_reconnect(world)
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
    _collect_rest_and_read(world)

    assert not EpiasConnectionRevision.objects.filter(eic=MISTYPED_CODE).exists()
    assert world.connection().eic == PLANT_CODE
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == expected_differences()
    _assert_link_kept(world, mapping, confirmed)


def test_a_new_realtime_id_for_the_same_plant_code_keeps_the_plan_link(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    confirmed = _basis_rows(mapping)
    world.meter_readings((FIRST_DAY,))
    replacement = REALTIME_ID + 2
    world.server.realtime = {replacement: PLANT_CODE}
    _operator_reconnect(world)
    world.connect_verified(world.plant, replacement, PLANT_CODE)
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
    _operator_reconnect(world)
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
        site_id="neighbour",
        latitude=38,
        provider_plant_id=901,
        plant_eic="40W000000000901N",
        unit=OfficialScheduleUnitInput(31, 941, "40W000000000941N"),
    )
    _catalogue_change(world, "unit_id")
    _operator_reconnect(world)
    world.discover()

    job = ScheduleDiscoveryJob.objects.get(connection_revision__revision=2)
    assert (job.status, job.last_error) == (
        EpiasJobStatus.FAILED,
        OfficialScheduleDiscoveryError.AMBIGUOUS,
    )
    assert list(OfficialScheduleMapping.objects.filter(plant=world.plant)) == [mapping]
    assert schedule_steps(world.plant, world.clock.now).review


def test_daily_collection_uses_the_dated_organization_of_an_unchanged_unit(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    mapping = world.confirmed_link()
    _catalogue_change(world, "organization")
    world.collect(RECONNECT_DAY)

    snapshot = OfficialScheduleSnapshot.objects.get(mapping=mapping, target_date=RECONNECT_DAY)
    assert [series["organization_id"] for series in snapshot.unit_series] == [ORGANIZATION + 1]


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

    own_day = planned_noon(RECONNECT_DAY) - (4 + 2 + 1)
    between = {
        FIRST_DAY: None,
        RECONNECT_DAY: float(own_day) if discovered else None,
        LAST_DAY: None,
    }
    for member in (world.system.member, world.viewer):
        assert world.plan_differences(member) == between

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


@pytest.mark.parametrize("discovered", [False, True], ids=["unchecked", "checked"])
def test_a_code_held_by_another_workspace_in_between_asks_again(
    plan_link_world: PlanLinkWorld, discovered: bool
) -> None:
    world = plan_link_world
    first = world.confirmed_link()
    world.clock.at(market_time(RECONNECT_DAY, 11))
    world.disconnect()
    other = world.other_workspace_plant(PLANT_CODE)
    world.connect_verified(other, REALTIME_ID, PLANT_CODE)
    assert world.connection(other).enabled
    if discovered:
        world.discover()
        assert OfficialScheduleMapping.objects.filter(plant=other).exists()
    world.clock.at(market_time(RECONNECT_DAY, 14))
    world.disconnect(other)
    world.reconnect()
    world.discover()

    own = list(OfficialScheduleMapping.objects.filter(plant=world.plant).order_by("pk"))
    assert len(own) == 2
    assert own[0] == first
    assert own[1].starts_on == RECONNECT_DAY
    assert not OfficialScheduleBasis.objects.filter(mapping=own[1]).exists()
    assert not OfficialScheduleMapping.objects.filter(
        plant=other, pk__in=[mapping.pk for mapping in own]
    ).exists()
    assert set(
        OfficialScheduleMapping.objects.filter(plant=other).values_list("plant_id", flat=True)
    ) <= {other.pk}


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

    _operator_reconnect(world)
    world.discover()
    job = ScheduleDiscoveryJob.objects.get(connection_revision__revision=2)
    assert (job.status, job.last_error) == (EpiasJobStatus.FAILED, "revoked")
    assert world.server.catalogue_calls()[rounds:] == CATALOGUE_ROUND
    assert not OfficialScheduleMapping.objects.filter(revoked_at__isnull=True).exists()
    world.clock.at(market_time(RECONNECT_DAY, 12))
    assert DISCOVERY not in world.settle()
    assert world.server.catalogue_calls()[rounds:] == CATALOGUE_ROUND
    assert schedule_steps(world.plant, world.clock.now).review


def test_a_same_day_automatic_closure_does_not_veto_its_plan_identity(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    changed = (ORGANIZATION, UNIT[0], CHANGED_UNIT_CODE)
    for hour, units in ((11, changed), (13, (ORGANIZATION, *UNIT)), (15, changed)):
        world.server.plant_units(PLANT_CODE, units)
        _operator_reconnect(world, hour)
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
    _operator_reconnect(world)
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
    _operator_reconnect(world)
    world.clock.at(market_time(RECONNECT_DAY, 12))
    world.settle()
    assert len(world.server.catalogue_calls()) == rounds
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
    world.discover()
    world.collect(resumed)

    assert world.server.catalogue_calls()[rounds : rounds + 4] == CATALOGUE_ROUND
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
    _operator_reconnect(world, 18)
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
        assert schedule_steps(world.plant, world.clock.now).basis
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
    assert schedule_steps(world.plant, world.clock.now).review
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
    _operator_reconnect(world)
    world.discover()
    assert (
        discover_official_schedule_mapping(world.connection().pk, 2, now=world.clock.now) == first
    )
    _operator_reconnect(world, 13)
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


def test_the_console_shows_plan_link_records_and_what_a_removal_stops_in_both_languages(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.discover()
    console, _ = verified_admin()
    records = reverse("admin:plants_plantevent_changelist")
    schedule = reverse("admin:workspace_official_schedules", args=(world.plant.region_id,))
    for language, label, removal in (
        ("en", "Plan link started", "Automatic matching will not add them again."),
        (
            "tr",
            "Plan ba\u011flant\u0131s\u0131 ba\u015flad\u0131",
            "Otomatik e\u015fle\u015ftirme onlar\u0131 yeniden eklemez.",
        ),
    ):
        headers = {"Accept-Language": language}
        listing = console.get(records, headers=headers)
        assert listing.status_code == 200
        assert label in listing.content.decode()
        page = console.get(f"{schedule}?advanced=1", headers=headers)
        assert page.status_code == 200
        assert removal in page.content.decode()


def test_plan_differences_stay_inside_their_workspace_and_support_visits_read_them(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.confirmed_link()
    _operator_reconnect(world)
    _collect_rest_and_read(world)
    outsider = world.other_workspace_plant(OTHER_CODE)
    stranger = Membership.objects.get(tenant=outsider.region.tenant, role=WorkspaceRole.ADMIN).user
    world.clock.at(NOW)
    from django.test import Client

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
    _operator_reconnect(world)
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
    _operator_reconnect(world, 8, FIRST_DAY)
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
        OfficialScheduleBasis.objects.create(
            mapping=mapping,
            starts_on=starts_on,
            measurement_basis=MeasurementBasis.NET_EXPORT,
            confirmed_by=world.operator,
            confirmed_at=market_time(FIRST_DAY, 9),
        )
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

    _operator_reconnect(world, 14)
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
    _operator_reconnect(world)
    world.clock.at(market_time(RECONNECT_DAY, 13))
    world.save_code(OTHER_CODE)
    world.look_up()
    first, second, other_code = EpiasConnectionRevision.objects.order_by("revision")
    neighbour = verified_schedule(
        world.system,
        FIRST_DAY,
        world.clock.now,
        name="Neighbour",
        site_id="neighbour",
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


PREVIOUS = [("metering", "0013_background_collection"), ("plants", "0023_background_service")]
LINK = ("metering", "0014_plan_link_continuity")
LEGACY_REMOVED = (ORGANIZATION, 861, "40W000000000861Z")
LEGACY_CLOSED = (ORGANIZATION, *SECOND_UNIT)


def _legacy_mapping(
    apps: Any,
    plant_id: int,
    revision_id: int,
    starts_on: date,
    unit: tuple[int, int, str],
    **values: object,
) -> Any:
    mapping = apps.get_model("metering", "OfficialScheduleMapping")._default_manager.create(
        plant_id=plant_id,
        starts_on=starts_on,
        source="epias_pms",
        connection_revision_id=revision_id,
        plant_eic=PLANT_CODE,
        pms_plant_id=71,
        **values,
    )
    apps.get_model("metering", "OfficialScheduleUnit")._default_manager.create(
        mapping=mapping, organization_id=unit[0], uevcb_id=unit[1], uevcb_eic=unit[2]
    )
    return mapping


def _legacy_plans(apps: Any, mapping: Any, days: list[date]) -> None:
    from tests.support.plan_link import MARKET_ZONE

    snapshots = apps.get_model("metering", "OfficialScheduleSnapshot")._default_manager
    hours = apps.get_model("metering", "OfficialScheduleHour")._default_manager
    for day in days:
        snapshot = snapshots.create(
            mapping=mapping,
            target_date=day,
            retrieved_at=market_time(day, 1),
            content_sha256="b" * 64,
        )
        start = market_time(day, 0).astimezone(MARKET_ZONE)
        for index in range(24):
            hours.create(
                snapshot=snapshot,
                interval_start=start + timedelta(hours=index),
                planned_mwh=planned_noon(day) if index == 12 else 0,
            )


def test_the_migration_records_each_automatic_link_as_checked_by_its_first_revision(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    _operator_reconnect(world, 8, FIRST_DAY)
    first, second = EpiasConnectionRevision.objects.order_by("revision")
    window = [RECONNECT_DAY - timedelta(days=offset) for offset in (3, 2, 1)] + [
        RECONNECT_DAY,
        LAST_DAY,
    ]
    world.meter_readings(tuple(window))
    plant_id, operator = world.plant.pk, world.operator.pk
    try:
        apps = migrate_schema(*PREVIOUS)
        ended = _legacy_mapping(
            apps,
            plant_id,
            first.pk,
            RECONNECT_DAY - timedelta(days=30),
            (ORGANIZATION, *UNIT),
            ends_before=RECONNECT_DAY,
        )
        current = _legacy_mapping(apps, plant_id, second.pk, RECONNECT_DAY, (ORGANIZATION, *UNIT))
        removed = _legacy_mapping(
            apps,
            plant_id,
            first.pk,
            RECONNECT_DAY - timedelta(days=60),
            LEGACY_REMOVED,
            ends_before=RECONNECT_DAY - timedelta(days=40),
            revoked_at=market_time(FIRST_DAY, 1),
        )
        closed = _legacy_mapping(
            apps,
            plant_id,
            second.pk,
            RECONNECT_DAY,
            LEGACY_CLOSED,
            revoked_at=market_time(RECONNECT_DAY, 1),
        )
        manual = apps.get_model("metering", "OfficialScheduleMapping")._default_manager.create(
            plant_id=plant_id, starts_on=LAST_DAY + timedelta(days=30)
        )
        confirmations = apps.get_model("metering", "OfficialScheduleBasis")._default_manager
        for mapping, starts_on in (
            (ended, window[1]),
            (ended, window[2]),
            (current, RECONNECT_DAY),
        ):
            confirmations.create(
                mapping=mapping,
                starts_on=starts_on,
                measurement_basis="net_export",
                confirmed_by_id=operator,
                confirmed_at=market_time(FIRST_DAY, 2),
            )
        _legacy_plans(apps, ended, window[:3])
        _legacy_plans(apps, current, window[3:])

        migrate(LINK)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, verified_revision_id, revoked_by_id "
                "FROM metering_officialschedulemapping ORDER BY id"
            )
            assert cursor.fetchall() == [
                (ended.pk, first.pk, None),
                (current.pk, second.pk, None),
                (removed.pk, first.pk, None),
                (closed.pk, second.pk, None),
                (manual.pk, None, None),
            ]
    finally:
        forward()

    differences = world.plan_differences(world.viewer, first=window[0], last=window[-1])
    assert differences == {window[0]: None, **expected_differences(tuple(window[1:]))}
    world.clock.at(market_time(TODAY, 8))
    world.step()
    assert not ScheduleDiscoveryJob.objects.filter(connection_revision=second).exists()
    assert OfficialScheduleJob.objects.filter(mapping_id=current.pk, target_date=TODAY).exists()

    world.server.plant_units(PLANT_CODE, LEGACY_REMOVED)
    _operator_reconnect(world, 11, TODAY)
    world.discover()
    rediscovered = OfficialScheduleMapping.objects.get(revoked_at__isnull=True, starts_on=TODAY)
    assert not OfficialScheduleBasis.objects.filter(mapping=rediscovered).exists()
    assert revoke_official_schedule(rediscovered.pk, actor=world.operator)
    _operator_reconnect(world, 12, TODAY)
    world.discover()
    assert ScheduleDiscoveryJob.objects.get(connection_revision__revision=4).last_error == "revoked"
