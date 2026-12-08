from datetime import timedelta

import pytest
from django.db import connection
from django.utils import timezone

from pyracast.metering.models import EpiasCollectionJob, EpiasConnection
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.plants.models import Plant, PlantEvent
from tests.support.domain import NOW
from tests.support.meter_periods import OTHER_CODE, Meter, attach, detach, second_plant
from tests.support.metering import unconnected
from tests.support.migrations import forward, migrate, migrate_schema

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = ("metering", "0014_plan_link_continuity")
PERIODS = ("metering", "0015_meter_periods")
HOUR = timedelta(hours=1)


def stored_starts(plant: Plant) -> list[tuple[int, int]]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT revision.revision, revision.meter_period_start "
            "FROM metering_epiasconnectionrevision AS revision "
            "JOIN metering_epiasconnection AS link ON link.id = revision.connection_id "
            "WHERE link.plant_id = %s ORDER BY revision.revision",
            [plant.pk],
        )
        return [tuple(row) for row in cursor.fetchall()]


def without_settlement_jobs(plant: Plant) -> None:
    linked = EpiasConnection.objects.get(plant=plant)
    EpiasCollectionJob.objects.filter(
        connection=linked,
        connection_revision=linked.revision,
        source_kind="settlement_injection",
    ).delete()


def test_the_migration_joins_only_revisions_the_stored_evidence_proves_continuous(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    system, replaced = unconnected(monkeypatch)
    admin = system.admin
    first, replacement = Meter(settlement=17), Meter(realtime=8, settlement=17)
    attach(monkeypatch, replaced, admin, NOW - 30 * HOUR, first)
    detach(monkeypatch, replaced, admin, NOW - 29 * HOUR)
    attach(monkeypatch, replaced, admin, NOW - 28 * HOUR, first)
    attach(monkeypatch, replaced, admin, NOW - 27 * HOUR, replacement)
    detach(monkeypatch, replaced, admin, NOW - 26 * HOUR)
    attach(monkeypatch, replaced, admin, NOW - 25 * HOUR, replacement)

    handed = second_plant(system, monkeypatch, name="Handed")
    holder = second_plant(system, monkeypatch, name="Holder")
    frozen = NOW - 20 * HOUR
    shared = Meter(code=OTHER_CODE, settlement=17)
    attach(monkeypatch, handed, admin, frozen, shared)
    detach(monkeypatch, handed, admin, frozen)
    attach(monkeypatch, holder, admin, frozen, shared)
    detach(monkeypatch, holder, admin, frozen)
    attach(monkeypatch, handed, admin, frozen, shared)

    unproven = second_plant(system, monkeypatch, name="Unproven")
    unproven_code = "40X0000000000003"
    attach(monkeypatch, unproven, admin, NOW - 10 * HOUR, Meter(code=unproven_code, settlement=17))
    detach(monkeypatch, unproven, admin, NOW - 9 * HOUR)
    attach(monkeypatch, unproven, admin, NOW - 8 * HOUR, Meter(code=unproven_code, settlement=17))
    without_settlement_jobs(unproven)

    vetoed = second_plant(system, monkeypatch, name="Vetoed")
    vetoed_code = "40X0000000000004"
    attach(monkeypatch, vetoed, admin, NOW - 6 * HOUR, Meter(code=vetoed_code, settlement=17))
    detach(monkeypatch, vetoed, admin, NOW - 5 * HOUR)
    attach(monkeypatch, vetoed, admin, NOW - 4 * HOUR, Meter(code=vetoed_code, settlement=17))
    PlantEvent.objects.create(
        plant=vetoed,
        actor=admin,
        action="epias_connected",
        details={"provider_plant_id": 7, "eic": "", "revision": 9},
    )
    capsys.readouterr()

    try:
        migrate_schema(BEFORE)
        migrate(PERIODS)
        printed = capsys.readouterr().out
        assert stored_starts(replaced) == [(1, 1), (2, 1), (3, 3), (4, 3)]
        assert stored_starts(handed) == [(1, 1), (2, 2)]
        assert stored_starts(holder) == [(1, 1)]
        assert stored_starts(unproven) == [(1, 1), (2, 2)]
        assert stored_starts(vetoed) == [(1, 1), (2, 2)]
    finally:
        forward()

    replaced_link = EpiasConnection.objects.get(plant=replaced)
    assert f"EPIAS meter periods: connection {replaced_link.pk} revision 2 joined revision 1." in (
        printed
    )
    assert "EPIAS meter periods: 2 joined, 4 kept apart." in printed
    for plant in (handed, unproven, vetoed):
        link = EpiasConnection.objects.get(plant=plant)
        assert f"EPIAS meter periods: connection {link.pk} revision 2 kept apart: " in printed

    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    queued = enqueue_due_epias_jobs(now=NOW + HOUR)
    assert enqueue_due_epias_jobs(now=NOW + HOUR) == []
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == identifiers | set(queued)
