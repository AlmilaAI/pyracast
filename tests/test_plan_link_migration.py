from datetime import date, timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction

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
LINK_EVENTS = ("plants", "0024_plan_link_continuity")
PLAN_LINK_ACTIONS = (
    "plan_link_started",
    "plan_link_reverified",
    "plan_link_ended",
    "plan_link_revoked",
    "plan_basis_confirmed",
)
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


def test_reversing_the_migration_leaves_only_rows_the_earlier_checks_accept(
    plan_link_world: PlanLinkWorld,
) -> None:
    world = plan_link_world
    world.connect()
    world.operator_reconnect(8, FIRST_DAY)
    world.operator_reconnect()
    first, second, third = EpiasConnectionRevision.objects.order_by("revision")
    plant_id, operator = world.plant.pk, world.operator.pk
    try:
        apps = migrate_schema(LINK, LINK_EVENTS)
        mappings = apps.get_model("metering", "OfficialScheduleMapping")._default_manager
        coded = mappings.create(
            plant_id=plant_id, starts_on=FIRST_DAY, ends_before=RECONNECT_DAY, plant_eic=PLANT_CODE
        )
        blank = mappings.create(plant_id=plant_id, starts_on=RECONNECT_DAY, plant_eic="")
        automatic = {"plant_id": plant_id, "source": "epias_pms", "plant_eic": PLANT_CODE}
        reverified = mappings.create(
            starts_on=FIRST_DAY,
            ends_before=RECONNECT_DAY,
            connection_revision_id=first.pk,
            verified_revision_id=first.pk,
            pms_plant_id=71,
            **automatic,
        )
        mappings.filter(pk=reverified.pk).update(verified_revision_id=second.pk)
        revoked = mappings.create(
            starts_on=RECONNECT_DAY,
            connection_revision_id=second.pk,
            verified_revision_id=second.pk,
            pms_plant_id=71,
            **automatic,
        )
        mappings.filter(pk=revoked.pk).update(
            revoked_at=market_time(RECONNECT_DAY, 12), revoked_by_id=operator
        )
        jobs = apps.get_model("metering", "ScheduleDiscoveryJob")._default_manager
        for revision, error in ((second, "unmatched"), (third, "revoked")):
            jobs.update_or_create(
                connection_revision_id=revision.pk,
                defaults={
                    "available_at": market_time(RECONNECT_DAY, 12),
                    "status": "failed",
                    "last_error": error,
                    "lease_token": None,
                    "lease_expires_at": None,
                },
            )
        kept = list(jobs.exclude(last_error="revoked").order_by("id").values())
        events = apps.get_model("plants", "PlantEvent")._default_manager
        for action in PLAN_LINK_ACTIONS:
            events.create(plant_id=plant_id, actor_id=operator, action=action)
        control = events.create(
            plant_id=plant_id, actor_id=operator, action="outage_history_rechecked"
        )

        apps = migrate_schema(*PREVIOUS)
        mappings = apps.get_model("metering", "OfficialScheduleMapping")._default_manager
        assert dict(mappings.filter(source="manual").values_list("id", "plant_eic")) == {
            coded.pk: None,
            blank.pk: None,
        }
        assert set(mappings.filter(source="epias_pms").values_list("id", flat=True)) == {
            reverified.pk,
            revoked.pk,
        }
        with pytest.raises(IntegrityError) as refusal, transaction.atomic():
            mappings.filter(pk=blank.pk).update(starts_on=LAST_DAY)
        assert getattr(refusal.value.__cause__, "sqlstate", None) == "23514"
        assert "identity is immutable" in str(refusal.value)
        jobs = apps.get_model("metering", "ScheduleDiscoveryJob")._default_manager
        assert not jobs.filter(last_error="revoked").exists()
        assert jobs.get(connection_revision_id=second.pk).last_error == "unmatched"
        assert list(jobs.order_by("id").values()) == kept
        events = apps.get_model("plants", "PlantEvent")._default_manager
        assert not events.filter(action__in=PLAN_LINK_ACTIONS).exists()
        assert events.filter(pk=control.pk).exists()
    finally:
        forward()
