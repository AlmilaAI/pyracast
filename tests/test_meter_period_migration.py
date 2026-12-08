from datetime import date, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from pyracast.incidents.detection_state import (
    OutageReferenceDecision,
    OutageReferenceSource,
    current_outage_meter_revisions,
)
from pyracast.incidents.models import OutageCandidate
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
)
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.plants.models import Plant, PlantEvent
from tests.support.domain import NOW
from tests.support.meter_periods import (
    OTHER_CODE,
    Meter,
    attach,
    collected,
    detach,
    job_for,
    second_plant,
)
from tests.support.metering import unconnected
from tests.support.migrations import forward, migrate_schema

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = ("metering", "0014_plan_link_continuity")
PERIODS = ("metering", "0015_meter_periods")
HOUR = timedelta(hours=1)
REALTIME = "realtime_generation"
SETTLEMENT = "settlement_injection"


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


def reconnected_twice(
    monkeypatch: pytest.MonkeyPatch, plant: Plant, admin: User, at: datetime, code: str
) -> EpiasConnectionRevision:
    """Two revisions of one meter whose settlement jobs both name the connection's id 17."""
    attach(monkeypatch, plant, admin, at, Meter(code=code, settlement=17))
    detach(monkeypatch, plant, admin, at + HOUR / 4)
    attach(monkeypatch, plant, admin, at + HOUR / 2, Meter(code=code, settlement=17))
    return EpiasConnectionRevision.objects.get(connection__plant=plant, revision=2)


def rejected_candidate(plant: Plant, admin: User, evidence: dict[str, object]) -> None:
    observed_from, observed_through = NOW - 2 * HOUR, NOW - HOUR
    OutageCandidate.objects.create(
        plant=plant,
        kind="short_stop",
        status="recovered",
        priority="red",
        starts_at=observed_from,
        ends_at=observed_through,
        observed_through=observed_through,
        actual_mwh=0,
        expected_mwh=1,
        severity=1,
        evidence=evidence,
        evidence_start=observed_from,
        evidence_end=observed_through,
        evaluated_at=NOW,
        algorithm_version="outage-review-test",
        tracked_from=observed_from,
        tracked_through=observed_through,
        review_status="rejected",
        reviewed_at=NOW,
        reviewed_by=admin,
    )


def live_shape(monkeypatch: pytest.MonkeyPatch, plant: Plant, admin: User) -> date:
    """The live plant: one meter reconnected, the reconnect's batch with an enrichment batch at
    another time, a day revision 1 collected and a day nothing collected missing from it."""
    meter = Meter(code="40X0000000000008", settlement=17)
    linked = attach(monkeypatch, plant, admin, NOW - 3 * HOUR, meter)
    first = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=1)
    realtime = list(first.filter(source_kind=REALTIME).order_by("-target_date"))
    covered, hole = realtime[20], realtime[30]
    months = list(first.filter(source_kind=SETTLEMENT).order_by("-target_date"))
    enriched = months[:3]
    collected([job for job in realtime if job != hole], NOW - 3 * HOUR)
    collected(months[3:], NOW - 3 * HOUR)
    EpiasCollectionJob.objects.filter(pk=hole.pk).update(status=EpiasJobStatus.FAILED)
    detach(monkeypatch, plant, admin, NOW - 5 * HOUR / 2)
    attach(monkeypatch, plant, admin, NOW - 2 * HOUR, meter)
    second = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=2)
    second.filter(
        source_kind=REALTIME, target_date__in=(covered.target_date, hole.target_date)
    ).delete()
    second.filter(
        source_kind=SETTLEMENT, target_date__in=[month.target_date for month in enriched]
    ).delete()
    linked.refresh_from_db()
    configuration = plant.current_configuration
    assert configuration is not None
    for month, status in zip(
        enriched,
        (EpiasJobStatus.PENDING, EpiasJobStatus.FAILED, EpiasJobStatus.SUPERSEDED),
        strict=True,
    ):
        job_for(
            linked,
            configuration,
            SETTLEMENT,
            month.target_date,
            NOW - HOUR,
            status=status,
            period_end_day=month.period_end_day,
        )
    return hole.target_date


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
    reconnected_twice(monkeypatch, unproven, admin, NOW - 10 * HOUR, "40X0000000000003")
    without_settlement_jobs(unproven)

    vetoed = second_plant(system, monkeypatch, name="Vetoed")
    reconnected_twice(monkeypatch, vetoed, admin, NOW - 9 * HOUR, "40X0000000000004")
    PlantEvent.objects.create(
        plant=vetoed,
        actor=admin,
        action="epias_connected",
        details={"provider_plant_id": 7, "eic": "", "revision": 9},
    )

    legacy = second_plant(system, monkeypatch, name="Legacy")
    legacy_code = "40X0000000000005"
    reconnected_twice(monkeypatch, legacy, admin, NOW - 8 * HOUR, legacy_code)
    PlantEvent.objects.create(
        plant=legacy,
        actor=admin,
        action="epias_connected",
        details={"provider_plant_id": 7, "eic": [legacy_code], "revision": 9},
    )
    rejected_candidate(legacy, admin, {"meter_identity_revision_id": {"id": 1}})

    decided = second_plant(system, monkeypatch, name="Decided")
    decided_revision = reconnected_twice(
        monkeypatch, decided, admin, NOW - 7 * HOUR, "40X0000000000006"
    )
    assert decided.current_configuration is not None
    decision = OutageReferenceDecision.objects.create(
        configuration=decided.current_configuration,
        meter_identity_id=decided_revision.pk,
        source=OutageReferenceSource.SOLCAST,
        evidence={},
    )

    rejected = second_plant(system, monkeypatch, name="Rejected")
    rejected_revision = reconnected_twice(
        monkeypatch, rejected, admin, NOW - 6 * HOUR, "40X0000000000007"
    )
    rejected_candidate(rejected, admin, {"meter_identity_revision_id": rejected_revision.pk})

    live = second_plant(system, monkeypatch, name="Live")
    hole = live_shape(monkeypatch, live, admin)
    capsys.readouterr()

    try:
        migrate_schema(BEFORE)
        call_command("migrate", *PERIODS, interactive=False, verbosity=0)
        printed = capsys.readouterr().out
        assert stored_starts(replaced) == [(1, 1), (2, 1), (3, 3), (4, 3)]
        assert stored_starts(handed) == [(1, 1), (2, 2)]
        assert stored_starts(holder) == [(1, 1)]
        for kept in (unproven, vetoed, legacy, decided, rejected):
            assert stored_starts(kept) == [(1, 1), (2, 2)]
        assert stored_starts(live) == [(1, 1), (2, 1)]
    finally:
        forward()

    def line(plant: Plant, revision: int, outcome: str) -> str:
        link = EpiasConnection.objects.get(plant=plant)
        return f"EPIAS meter periods: connection {link.pk} revision {revision} {outcome}."

    for plant, revision, outcome in (
        (replaced, 2, "joined revision 1"),
        (replaced, 3, "kept apart: different meter"),
        (replaced, 4, "joined revision 3"),
        (handed, 2, "kept apart: code held by another connection in between"),
        (unproven, 2, "kept apart: no settlement evidence"),
        (vetoed, 2, "kept apart: connection event without a revision"),
        (legacy, 2, "kept apart: connection event without a revision"),
        (decided, 2, "kept apart: outage fact keyed to it"),
        (rejected, 2, "kept apart: outage fact keyed to it"),
        (live, 2, "joined revision 1"),
    ):
        assert line(plant, revision, outcome) in printed
    assert "EPIAS meter periods: 3 joined, 7 kept apart." in printed

    for plant, fact in ((decided, decided_revision), (rejected, rejected_revision)):
        assert plant.current_configuration is not None
        assert list(
            current_outage_meter_revisions(plant.current_configuration).values_list("pk", flat=True)
        ) == [fact.pk]
    assert OutageReferenceDecision.objects.get(meter_identity_id=decided_revision.pk) == decision

    monkeypatch.setattr(timezone, "now", lambda: NOW + HOUR)
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    enqueue_due_epias_jobs(now=NOW + HOUR)
    added = EpiasCollectionJob.objects.exclude(pk__in=identifiers)
    assert list(
        added.filter(plant=live).values_list("connection_revision", "source_kind", "target_date")
    ) == [(2, REALTIME, hole)]
    queued = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    assert enqueue_due_epias_jobs(now=NOW + HOUR) == []
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == queued
