from datetime import timedelta

import pytest
from django.db import connection

from pyracast.epias import kgup_day_bounds
from pyracast.metering.models import (
    OfficialScheduleBasis,
    OfficialScheduleHour,
    OfficialScheduleMapping,
    OfficialScheduleSnapshot,
    OfficialScheduleUnit,
)
from pyracast.metering.official_schedules import official_schedule_hours
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import MeasurementBasis, MethodIssue, Plant
from pyracast.trash import purge_expired
from tests.support.domain import NOW
from tests.support.migrations import forward, leaf_nodes, migrate
from tests.support.plan_link import FIRST_DAY, PlanLinkWorld
from tests.support.plan_link import plan_link_world as plan_link_world

pytestmark = pytest.mark.django_db(transaction=True)
PREVIOUS = ("metering", "0018_plant_code_proposal")
KNOWLEDGE = ("metering", "0019_official_schedule_knowledge")


def test_migration_preserves_identities_and_withholds_uncertain_history_and_multi_unit_totals(
    plan_link_world: PlanLinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert ("metering", "0026_market_dispatch_cleanup") in leaf_nodes()
    from pyracast.metering.models import ScheduleKnowledge, ScheduleReceipt
    from tests.support.official_schedule import legacy_schedule_sites

    world = plan_link_world
    live = world.confirmed_link()
    lab, revised, multi, contradicted, connected = legacy_schedule_sites(world, monkeypatch)
    bounds = kgup_day_bounds(FIRST_DAY)
    supported = official_schedule_hours(world.plant, *bounds)
    assert len(supported) == 24
    assert supported[0].measurement_basis == MeasurementBasis.NET_EXPORT
    assert MethodIssue.objects.filter(plant=world.plant).exists()
    assert NotificationDelivery.objects.filter(prepared_message__isnull=False).exists()
    tables = (
        OfficialScheduleMapping,
        OfficialScheduleUnit,
        OfficialScheduleBasis,
        OfficialScheduleSnapshot,
        OfficialScheduleHour,
        MethodIssue,
        NotificationDelivery,
    )
    before = {model: list(model._default_manager.order_by("pk").values()) for model in tables}
    try:
        migrate(PREVIOUS)
        migrate(KNOWLEDGE)
        for model in tables:
            assert list(model._default_manager.order_by("pk").values()) == before[model]
        assert official_schedule_hours(world.plant, *bounds, known_by=NOW) == supported
        assert live.basis_confirmations.get().knowledge.available_at is not None
        receipt = ScheduleReceipt.objects.get(snapshot=multi)
        assert receipt.outcome == "withheld"
        assert receipt.proof_kind == "unproven"
        assert (
            official_schedule_hours(multi.mapping.plant, *kgup_day_bounds(multi.target_date)) == []
        )
        assert contradicted.states.filter(uncertain_before__isnull=False).exists()
        assert (
            official_schedule_hours(
                contradicted.plant, *kgup_day_bounds(contradicted.starts_on), known_by=connected
            )
            == []
        )
        assert ScheduleKnowledge.objects.filter(
            plant=revised, history_uncertain_before=connected
        ).exists()
        assert (
            official_schedule_hours(revised, *bounds, known_by=connected - timedelta(seconds=1))
            == []
        )
        assert official_schedule_hours(revised, *bounds, known_by=connected)[0].matches_meter
        forward()
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
        assert not Plant.objects.filter(pk=lab.pk).exists()
        assert official_schedule_hours(world.plant, *bounds) == supported
        migrate(PREVIOUS)
        assert "metering_scheduleknowledge" not in connection.introspection.table_names()
    finally:
        forward()


def test_migration_replays_dated_closure_reverification_and_veto_but_marks_incomplete_events(
    plan_link_world: PlanLinkWorld,
) -> None:
    from django.db import transaction

    from pyracast.metering.official_schedules import (
        OfficialScheduleUnitInput,
        configure_official_schedule,
        record_plan_link_event,
        revoke_official_schedule,
    )
    from pyracast.plants.models import PlantEventAction
    from pyracast.plants.operations import activate_configuration
    from pyracast.plants.parameters import PlantParameters
    from tests.support.plan_link import ORGANIZATION, RECONNECT_DAY, UNIT, market_time

    world = plan_link_world
    plant = world.plant
    auto = world.confirmed_link()
    original = world.clock.now
    world.operator_reconnect()
    world.discover()
    auto.refresh_from_db()
    assert auto.verified_revision_id != auto.connection_revision_id
    verified = world.clock.now
    world.clock.at(market_time(RECONNECT_DAY, 12))
    plant.refresh_from_db()
    config = plant.current_configuration
    assert config is not None
    with transaction.atomic():
        activate_configuration(
            world.system.member, plant, plant.region, PlantParameters.of(plant.name, config)
        )
    separate = OfficialScheduleMapping.objects.create(
        plant=plant,
        starts_on=FIRST_DAY - timedelta(days=5),
        ends_before=FIRST_DAY - timedelta(days=3),
    )
    before = OfficialScheduleMapping.objects.create(
        plant=plant, starts_on=FIRST_DAY - timedelta(days=1), ends_before=FIRST_DAY
    )

    def manual(offset: int) -> OfficialScheduleMapping:
        return configure_official_schedule(
            plant.pk,
            actor=world.operator,
            starts_on=FIRST_DAY + timedelta(days=offset),
            ends_before=None,
            units=[OfficialScheduleUnitInput(ORGANIZATION, *UNIT)],
        )

    first = manual(0)
    world.clock.at(market_time(RECONNECT_DAY, 13))
    second = manual(1)
    record_plan_link_event(
        PlantEventAction.PLAN_LINK_REVERIFIED,
        second,
        world.operator,
        previous_revision=998,
        revision=999,
    )
    assert revoke_official_schedule(auto.pk, actor=world.operator)
    world.remove_code()
    world.clock.at(NOW)
    try:
        migrate(PREVIOUS)
        migrate(KNOWLEDGE)
        states = auto.states.order_by("knowledge__sequence")
        assert list(states.values_list("verified_revision_id", "vetoed")) == [
            (auto.connection_revision_id, False),
            (auto.verified_revision_id, False),
            (auto.verified_revision_id, True),
        ]
        assert (
            states.get(knowledge__available_at=verified).verified_revision_id
            == auto.verified_revision_id
        )
        assert list(
            first.states.order_by("knowledge__sequence").values_list("ends_before", flat=True)
        ) == [None, RECONNECT_DAY]
        period = separate.states.get()
        assert period.uncertain_before is None
        assert period.ends_before == separate.ends_before
        for uncertain in (before, second):
            assert uncertain.states.get(uncertain_before__isnull=False).uncertain_before == NOW
        bounds = kgup_day_bounds(FIRST_DAY)
        assert len(official_schedule_hours(plant, *bounds, known_by=original)) == 24
        assert not official_schedule_hours(plant, *bounds, known_by=NOW)
    finally:
        forward()


def test_a_new_configuration_on_code_change_preserves_the_previous_run_at_its_cutoff(
    plan_link_world: PlanLinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime

    from django.utils import timezone

    from pyracast.metering.models import EpiasConnectionRevision
    from tests.support.plan_link import OTHER_CODE, RECONNECT_DAY, market_time

    world = plan_link_world
    world.confirmed_link()
    original = world.clock.now
    bounds = kgup_day_bounds(FIRST_DAY)
    supported = official_schedule_hours(world.plant, *bounds, known_by=original)
    assert len(supported) == 24
    assert supported[0].matches_meter
    world.clock.at(market_time(RECONNECT_DAY, 11))

    def advancing_clock() -> datetime:
        world.clock.at(world.clock.now + timedelta(milliseconds=1))
        return world.clock.now

    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", advancing_clock)
        world.save_code(OTHER_CODE)
        world.look_up()
    config = world.plant.current_configuration
    assert config is not None
    assert config.code_run == 2
    revision = EpiasConnectionRevision.objects.get(connection=world.connection(), revision=2)
    assert config.created_at < revision.connected_at
    world.clock.at(NOW)
    try:
        migrate(PREVIOUS)
        migrate(KNOWLEDGE)
        assert official_schedule_hours(world.plant, *bounds, known_by=original) == supported
        assert not official_schedule_hours(world.plant, *bounds, known_by=NOW)[0].matches_meter
    finally:
        forward()
