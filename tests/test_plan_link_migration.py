from datetime import date, timedelta
from typing import Any

import pytest
from django.db import connection

from pyracast.metering.models import (
    EpiasConnectionRevision,
    OfficialScheduleBasis,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedules import revoke_official_schedule
from tests.support.migrations import forward, migrate, migrate_schema
from tests.support.plan_link import (
    FIRST_DAY,
    LAST_DAY,
    MARKET_ZONE,
    ORGANIZATION,
    PLANT_CODE,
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

pytestmark = pytest.mark.django_db(transaction=True)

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
    world.operator_reconnect(8, FIRST_DAY)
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
    world.operator_reconnect(11, TODAY)
    world.discover()
    rediscovered = OfficialScheduleMapping.objects.get(revoked_at__isnull=True, starts_on=TODAY)
    assert not OfficialScheduleBasis.objects.filter(mapping=rediscovered).exists()
    assert revoke_official_schedule(rediscovered.pk, actor=world.operator)
    world.operator_reconnect(12, TODAY)
    world.discover()
    assert ScheduleDiscoveryJob.objects.get(connection_revision__revision=4).last_error == "revoked"
