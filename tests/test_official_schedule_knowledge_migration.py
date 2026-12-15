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
    assert KNOWLEDGE in leaf_nodes()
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
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1
        assert not Plant.objects.filter(pk=lab.pk).exists()
        assert official_schedule_hours(world.plant, *bounds) == supported
        migrate(PREVIOUS)
        assert "metering_scheduleknowledge" not in connection.introspection.table_names()
    finally:
        forward()
