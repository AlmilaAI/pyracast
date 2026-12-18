from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.db.models import Q
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.epias import TIMEZONE, EpiasPlant
from pyracast.incidents.candidates import sync_signals
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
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
    EpiasMeterEvidence,
    PlantCodeProposal,
    ScheduleKnowledge,
)
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from pyracast.method_forecasts.outage_runtime import _claim, _publish, evaluate_claim
from pyracast.plants.models import Plant, PlantEvent
from pyracast.plants.operations import revise_plant
from pyracast.plants.outage_signals import OutageSignal
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System
from tests.support.meter_periods import (
    OTHER_CODE,
    Meter,
    attach,
    collected,
    detach,
    job_for,
    release,
    second_plant,
)
from tests.support.metering import day_data, run_admitted_epias_job, unconnected
from tests.support.metering_settlement import month_data
from tests.support.migrations import forward, migrate_schema
from tests.support.outage_scan import decision_evidence, reference_series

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


def record_periods(capsys: pytest.CaptureFixture[str]) -> str:
    """Take the schema back before the meter periods and forward through them; what the
    migration printed. The caller restores the leaf schema."""
    PlantCodeProposal.objects.all().delete()
    capsys.readouterr()
    migrate_schema(BEFORE)
    call_command("migrate", *PERIODS, interactive=False, verbosity=0)
    return capsys.readouterr().out


def line(plant: Plant, revision: int, outcome: str) -> str:
    link = EpiasConnection.objects.get(plant=plant)
    return f"EPIAS meter periods: connection {link.pk} revision {revision} {outcome}."


def without_settlement_jobs(plant: Plant) -> list[date]:
    """Delete the current revision's settlement jobs; the months they requested."""
    linked = EpiasConnection.objects.get(plant=plant)
    jobs = EpiasCollectionJob.objects.filter(
        connection=linked, connection_revision=linked.revision, source_kind=SETTLEMENT
    )
    months = list(jobs.values_list("target_date", flat=True))
    jobs.delete()
    return months


def naming_in_a_settlement_job(revision: EpiasConnectionRevision, settlement_id: object) -> None:
    """One settlement job of the revision names the id instead."""
    job = EpiasCollectionJob.objects.filter(
        connection_id=revision.connection_id,
        connection_revision=revision.revision,
        source_kind=SETTLEMENT,
    ).earliest("pk")
    EpiasCollectionJob.objects.filter(pk=job.pk).update(
        provider_plant=job.provider_plant | {"id": settlement_id}
    )


def reconnected_twice(
    monkeypatch: pytest.MonkeyPatch,
    plant: Plant,
    admin: User,
    at: datetime,
    code: str,
    *,
    skipped: dict[str, object] | None = None,
) -> EpiasConnectionRevision:
    """Two revisions of one meter whose settlement jobs both name the connection's id 17, with
    the details of a connection event 0005 skipped recorded between them when given."""
    attach(monkeypatch, plant, admin, at, Meter(code=code, settlement=17))
    detach(monkeypatch, plant, admin, at + HOUR / 4)
    if skipped is not None:
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda: at + 3 * HOUR / 8)
            PlantEvent.objects.create(
                plant=plant, actor=admin, action="epias_connected", details=skipped
            )
    attach(monkeypatch, plant, admin, at + HOUR / 2, Meter(code=code, settlement=17))
    return EpiasConnectionRevision.objects.get(connection__plant=plant, revision=2)


def scope_of(plant: Plant, meter: object) -> dict[str, object]:
    """The scope a satellite scan of the plant's current configuration gives its signals."""
    configuration = plant.current_configuration
    assert configuration is not None
    return {
        "configuration_id": configuration.pk,
        "measurement_basis": configuration.measurement_basis,
        "meter_identity_revision_id": meter,
        **reference_series(configuration, OutageReferenceSource.SATELLITE),
    }


def candidate(
    plant: Plant, admin: User, evidence: object, *, review: str = "rejected"
) -> OutageCandidate:
    observed_from, observed_through = NOW - 2 * HOUR, NOW - HOUR
    reviewed = {"reviewed_at": NOW, "reviewed_by": admin} if review != "pending" else {}
    return OutageCandidate.objects.create(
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
        review_status=review,
        **reviewed,
    )


def replayed(stored: OutageCandidate, meter: int | None) -> None:
    """The scan finds the stored stop again under the plant's current outage meter."""
    sync_signals(
        stored.plant_id,
        signals=[
            OutageSignal(
                "short_stop",
                stored.starts_at,
                stored.ends_at,
                stored.observed_through,
                stored.severity,
                stored.actual_mwh,
                stored.expected_mwh,
                "recovered",
                stored.evidence | {"meter_identity_revision_id": meter},
                stored.algorithm_version,
            )
        ],
        evaluated_at=NOW + HOUR,
        evidence_start=stored.evidence_start,
        evidence_end=stored.evidence_end,
    )


class Market:
    """The market directory and readings service; records every request a worker makes."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, int, date]] = []

    def fetch_day(self, plant: EpiasPlant, day: date, *, deadline: float | None = None) -> Any:
        self.requests.append((REALTIME, plant.id, day))
        return day_data(plant, day)

    def fetch_settlement(
        self, plant: EpiasPlant, start: date, end: date, *, deadline: float | None = None
    ) -> Any:
        self.requests.append((SETTLEMENT, plant.id, start))
        return month_data(plant, start, end)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"No other market request is expected: {name}")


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


def held_with_earlier_facts(
    monkeypatch: pytest.MonkeyPatch, system: System, plant: Plant
) -> tuple[OutageReferenceDecision, OutageCandidate, OutageDetectionScan]:
    """The live plant without a hole: revision 1 under an earlier configuration with its
    reference decision and a stop keyed to it, revision 2 under the current configuration with
    its whole initial batch and a scan checkpoint keyed to it that has processed no day."""
    meter = Meter(code="40X0000000000002", settlement=17)
    linked = attach(monkeypatch, plant, system.admin, NOW - 4 * HOUR, meter)
    collected(EpiasCollectionJob.objects.filter(connection=linked), NOW - 4 * HOUR)
    earlier = plant.current_configuration
    assert earlier is not None
    first = EpiasConnectionRevision.objects.get(connection=linked, revision=1)
    decision = OutageReferenceDecision.objects.create(
        configuration=earlier,
        meter_identity_id=first.pk,
        source=OutageReferenceSource.SATELLITE,
        evidence=decision_evidence(earlier),
    )
    stop = candidate(plant, system.admin, scope_of(plant, first.pk), review="pending")
    detach(monkeypatch, plant, system.admin, NOW - 7 * HOUR / 2)
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: NOW - 13 * HOUR / 4)
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            plant.region_id,
            plant.pk,
            PlantParameters(
                production_start=date(2025, 10, 22),
                name=plant.name,
            ),
        )
    attach(monkeypatch, plant, system.admin, NOW - 3 * HOUR, meter)
    plant.refresh_from_db()
    current = plant.current_configuration
    assert current is not None
    assert current.pk != earlier.pk
    scan = OutageDetectionScan.objects.create(
        plant=plant,
        configuration=current,
        next_scan_at=NOW,
        checkpoint={
            "meter_identity": EpiasConnectionRevision.objects.get(connection=linked, revision=2).pk
        },
    )
    return decision, stop, scan


def held_before(monkeypatch: pytest.MonkeyPatch, plant: Plant, admin: User, code: str) -> None:
    """The plant connected the code and let it go before another plant took it."""
    attach(monkeypatch, plant, admin, NOW - 12 * HOUR, Meter(code=code, settlement=17))
    release(monkeypatch, plant, admin, NOW - 23 * HOUR / 2)


def test_another_plants_connection_event_without_its_revision_keeps_the_code_apart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    system, _ = unconnected(monkeypatch)
    admin = system.admin
    stray_code, matched_code = "40X0000000000010", "40X0000000000011"
    stray_holder = second_plant(system, monkeypatch, name="Stray holder")
    held_before(monkeypatch, stray_holder, admin, stray_code)
    PlantEvent.objects.create(
        plant=stray_holder,
        actor=admin,
        action="epias_connected",
        details={"provider_plant_id": 0, "eic": stray_code, "revision": 1},
    )
    stray_pair = second_plant(system, monkeypatch, name="Stray pair")
    reconnected_twice(monkeypatch, stray_pair, admin, NOW - 10 * HOUR, stray_code)

    matched_holder = second_plant(system, monkeypatch, name="Matched holder")
    held_before(monkeypatch, matched_holder, admin, matched_code)
    matched_pair = second_plant(system, monkeypatch, name="Matched pair")
    reconnected_twice(monkeypatch, matched_pair, admin, NOW - 9 * HOUR, matched_code)

    covered_before_cutover: set[tuple[int, str, date]] = set()
    for link in EpiasConnection.objects.filter(enabled=True).select_related("plant"):
        covered_before_cutover.update(
            EpiasCollectionJob.objects.filter(
                connection=link,
                configuration_id=link.plant.current_configuration_id,
            )
            .filter(Q(connection_revision=link.revision) | Q(status=EpiasJobStatus.SUCCEEDED))
            .exclude(status=EpiasJobStatus.SUPERSEDED)
            .values_list("connection_id", "source_kind", "target_date")
        )

    try:
        printed = record_periods(capsys)
        assert stored_starts(stray_pair) == [(1, 1), (2, 2)]
        assert stored_starts(matched_pair) == [(1, 1), (2, 1)]
    finally:
        forward()

    assert line(stray_pair, 2, "kept apart: connection event without a revision") in printed
    assert line(matched_pair, 2, "joined revision 1") in printed
    assert "EPIAS meter periods: 1 joined, 1 kept apart." in printed


def test_a_skipped_connection_event_between_two_revisions_keeps_them_apart(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    system, _ = unconnected(monkeypatch)
    codes = {
        "Unusable revision": "40X0000000000012",
        "Other identity": "40X0000000000013",
        "No code": "40X0000000000014",
        "Joined": "40X0000000000015",
    }
    skipped: dict[str, dict[str, object]] = {
        "Unusable revision": {"provider_plant_id": 7, "eic": "40X0000000000012", "revision": 0},
        "Other identity": {"provider_plant_id": 7, "eic": "40X0000000000016", "revision": 1},
        "No code": {"provider_plant_id": 7, "eic": "", "revision": 1},
    }
    plants: dict[str, Plant] = {}
    for hours, (name, code) in enumerate(codes.items(), start=6):
        plants[name] = second_plant(system, monkeypatch, name=name)
        reconnected_twice(
            monkeypatch,
            plants[name],
            system.admin,
            NOW - hours * HOUR,
            code,
            skipped=skipped.get(name),
        )

    covered_before_cutover: set[tuple[int, str, date]] = set()
    for link in EpiasConnection.objects.filter(enabled=True).select_related("plant"):
        covered_before_cutover.update(
            EpiasCollectionJob.objects.filter(
                connection=link,
                configuration_id=link.plant.current_configuration_id,
            )
            .filter(Q(connection_revision=link.revision) | Q(status=EpiasJobStatus.SUCCEEDED))
            .exclude(status=EpiasJobStatus.SUPERSEDED)
            .values_list("connection_id", "source_kind", "target_date")
        )

    try:
        printed = record_periods(capsys)
        starts = {name: stored_starts(plant) for name, plant in plants.items()}
    finally:
        forward()

    assert starts == {name: [(1, 1), (2, 2)] for name in skipped} | {"Joined": [(1, 1), (2, 1)]}
    for name in skipped:
        assert line(plants[name], 2, "kept apart: connection event without a revision") in printed
    assert line(plants["Joined"], 2, "joined revision 1") in printed
    assert "EPIAS meter periods: 1 joined, 3 kept apart." in printed


def test_the_migration_keeps_apart_what_the_stored_rows_cannot_prove(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    system, _ = unconnected(monkeypatch)
    admin = system.admin
    outcomes = {
        "Two ids": "kept apart: settlement evidence not one id",
        "Text id": "kept apart: settlement evidence not one id",
        "Replaced id": "kept apart: not the connection's settlement id",
        "Out of order": "kept apart: stored out of order",
        "Rowless": "kept apart: connection event without a revision",
        "Listed evidence": "joined revision 1",
    }
    plants: dict[str, Plant] = {}
    latest: dict[str, EpiasConnectionRevision] = {}
    for hours, name in enumerate(outcomes, start=6):
        plants[name] = second_plant(system, monkeypatch, name=name)
        at, code = NOW - hours * HOUR, f"40X00000000000{hours + 11}"
        latest[name] = reconnected_twice(monkeypatch, plants[name], admin, at, code)
        if name == "Rowless":
            detach(monkeypatch, plants[name], admin, at + 5 * HOUR / 8)
            attach(
                monkeypatch, plants[name], admin, at + 3 * HOUR / 4, Meter(code=code, settlement=17)
            )
    naming_in_a_settlement_job(latest["Two ids"], 29)
    naming_in_a_settlement_job(latest["Text id"], "17")
    EpiasConnection.objects.filter(plant=plants["Replaced id"]).update(settlement_plant_id=29)
    first = EpiasConnectionRevision.objects.get(
        connection_id=latest["Out of order"].connection_id, revision=1
    )
    rowless = EpiasConnectionRevision.objects.get(connection__plant=plants["Rowless"], revision=3)
    EpiasMeterEvidence.objects.filter(connection_revision__in=(first, rowless)).delete()
    ScheduleKnowledge.objects.filter(enabled_connection_revision__in=(first, rowless)).delete()
    first.delete()
    first.save(force_insert=True)
    rowless.delete()
    candidate(plants["Listed evidence"], admin, [latest["Listed evidence"].pk])

    covered_before_cutover: set[tuple[int, str, date]] = set()
    for link in EpiasConnection.objects.filter(enabled=True).select_related("plant"):
        covered_before_cutover.update(
            EpiasCollectionJob.objects.filter(
                connection=link,
                configuration_id=link.plant.current_configuration_id,
            )
            .filter(Q(connection_revision=link.revision) | Q(status=EpiasJobStatus.SUCCEEDED))
            .exclude(status=EpiasJobStatus.SUPERSEDED)
            .values_list("connection_id", "source_kind", "target_date")
        )

    try:
        printed = record_periods(capsys)
        starts = {name: stored_starts(plant) for name, plant in plants.items()}
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE metering_epiasconnection SET revision = 2 WHERE plant_id = %s",
                [plants["Rowless"].pk],
            )
            cursor.execute(
                "UPDATE plants_plantconfiguration SET eic = '' WHERE plant_id = %s",
                [plants["Out of order"].pk],
            )
        forward()

    assert first.pk > latest["Out of order"].pk
    assert starts == {name: [(1, 1), (2, 2)] for name in outcomes} | {
        "Listed evidence": [(1, 1), (2, 1)]
    }
    for name, outcome in outcomes.items():
        assert line(plants[name], 2, outcome) in printed
    assert "EPIAS meter periods: 1 joined, 5 kept apart." in printed


def restore_test_calendars(
    now: datetime, covered_before_cutover: set[tuple[int, str, date]]
) -> list[int]:
    from pyracast.metering.market_calendar import entry_floor
    from pyracast.metering.meter_periods import meter_period_start
    from pyracast.metering.models import MeterCollection, MeterRequirement, MeterSubscription
    from pyracast.metering.requirements import seed_collection
    from pyracast.metering.subscriptions import project_held

    # Align the cutover calendars with the fixture's pre-cutover coverage before projecting.
    queued: list[int] = []
    for link in EpiasConnection.objects.filter(enabled=True).select_related("plant"):
        day = link.updated_at.astimezone(TIMEZONE).date()
        for kind, number in (
            (REALTIME, link.provider_plant_id),
            (SETTLEMENT, link.settlement_plant_id),
        ):
            if number is None:
                continue
            feed, created = MeterCollection.objects.get_or_create(
                eic=link.eic,
                source_kind=kind,
                provider_plant_id=number,
                defaults={"opened_at": link.updated_at},
            )
            if created:
                seed_collection(feed, link.updated_at)
            covered_days = {
                target
                for conn_id, job_kind, target in covered_before_cutover
                if conn_id == link.pk and job_kind == kind
            }
            MeterRequirement.objects.filter(
                Q(period__period_start__in=covered_days) | Q(period__period_start__gte=day),
                period__collection=feed,
            ).update(status="superseded")
            sub, _ = MeterSubscription.objects.get_or_create(
                connection=link,
                source_kind=kind,
                meter_period_start=meter_period_start(link),
                defaults={
                    "plant_id": link.plant_id,
                    "collection": feed,
                    "entered_at": link.updated_at,
                    "entry_market_day": day,
                    "entry_floor_day": entry_floor(day, settlement=kind == SETTLEMENT),
                },
            )
            queued.extend(project_held(sub.pk, now))
    return queued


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
    release(monkeypatch, handed, admin, frozen)
    attach(monkeypatch, holder, admin, frozen, shared)
    release(monkeypatch, holder, admin, frozen)
    attach(monkeypatch, handed, admin, frozen, shared)

    unproven = second_plant(system, monkeypatch, name="Unproven")
    reconnected_twice(monkeypatch, unproven, admin, NOW - 10 * HOUR, "40X0000000000003")
    unproven_months = without_settlement_jobs(unproven)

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
    candidate(legacy, admin, {"meter_identity_revision_id": {"id": 1}})

    decided = second_plant(system, monkeypatch, name="Decided")
    decided_revision = reconnected_twice(
        monkeypatch, decided, admin, NOW - 7 * HOUR, "40X0000000000006"
    )
    assert decided.current_configuration is not None
    decision = OutageReferenceDecision.objects.create(
        configuration=decided.current_configuration,
        meter_identity_id=decided_revision.pk,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(decided.current_configuration),
    )

    rejected = second_plant(system, monkeypatch, name="Rejected")
    rejected_revision = reconnected_twice(
        monkeypatch, rejected, admin, NOW - 6 * HOUR, "40X0000000000007"
    )
    rejected_stop = candidate(rejected, admin, scope_of(rejected, rejected_revision.pk))

    live = second_plant(system, monkeypatch, name="Live")
    hole = live_shape(monkeypatch, live, admin)
    held = second_plant(system, monkeypatch, name="Held")
    earlier_decision, earlier_stop, held_scan = held_with_earlier_facts(monkeypatch, system, held)

    covered_before_cutover: set[tuple[int, str, date]] = set()
    for link in EpiasConnection.objects.filter(enabled=True).select_related("plant"):
        covered_before_cutover.update(
            EpiasCollectionJob.objects.filter(
                connection=link,
                configuration_id=link.plant.current_configuration_id,
            )
            .filter(Q(connection_revision=link.revision) | Q(status=EpiasJobStatus.SUCCEEDED))
            .exclude(status=EpiasJobStatus.SUPERSEDED)
            .values_list("connection_id", "source_kind", "target_date")
        )

    try:
        printed = record_periods(capsys)
        assert stored_starts(replaced) == [(1, 1), (2, 1), (3, 3), (4, 3)]
        assert stored_starts(handed) == [(1, 1), (2, 2)]
        assert stored_starts(holder) == [(1, 1)]
        for kept in (unproven, vetoed, legacy, decided, rejected):
            assert stored_starts(kept) == [(1, 1), (2, 2)]
        assert stored_starts(live) == [(1, 1), (2, 1)]
        assert stored_starts(held) == [(1, 1), (2, 1)]
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE plants_plantconfiguration SET eic = '' WHERE plant_id IN (%s, %s)",
                [handed.pk, holder.pk],
            )
        forward()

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
        (held, 2, "joined revision 1"),
    ):
        assert line(plant, revision, outcome) in printed
    assert "EPIAS meter periods: 4 joined, 7 kept apart." in printed

    for plant, fact in ((decided, decided_revision), (rejected, rejected_revision)):
        assert plant.current_configuration is not None
        assert list(
            current_outage_meter_revisions(plant.current_configuration).values_list("pk", flat=True)
        ) == [fact.pk]
    assert OutageReferenceDecision.objects.get(meter_identity_id=decided_revision.pk) == decision

    rejected_stop.refresh_from_db()
    assert (rejected_stop.review_status, rejected_stop.evidence) == (
        "rejected",
        scope_of(rejected, rejected_revision.pk),
    )
    replayed(rejected_stop, rejected_revision.pk)
    assert list(OutageCandidate.objects.filter(plant=rejected).values_list("pk", flat=True)) == [
        rejected_stop.pk
    ]

    after_release = NOW + HOUR
    monkeypatch.setattr(timezone, "now", lambda: after_release)
    market = Market()
    for module in ("acquisition", "market_directory", "official_schedules"):
        monkeypatch.setattr(f"pyracast.metering.{module}.get_epias_client", lambda: market)
    superseded = EpiasCollectionJob.objects.get(
        plant=live,
        connection_revision=2,
        source_kind=SETTLEMENT,
        target_date=date(2026, 8, 1),
        status=EpiasJobStatus.SUPERSEDED,
    )
    assert superseded.target_date == date(2026, 8, 1)
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    queued = restore_test_calendars(after_release, covered_before_cutover)
    superseded.refresh_from_db()
    assert superseded.status == EpiasJobStatus.SUPERSEDED
    added = EpiasCollectionJob.objects.exclude(pk__in=identifiers)
    assert set(added.values_list("pk", flat=True)) <= set(queued)
    assert sorted(
        added.values_list("plant__name", "connection_revision", "source_kind", "target_date")
    ) == sorted(
        [("Live", 2, REALTIME, hole), ("Live", 2, SETTLEMENT, superseded.target_date)]
        + [("Unproven", 2, SETTLEMENT, month) for month in unproven_months]
    )
    assert market.requests == []
    assert enqueue_due_epias_jobs(now=after_release) == []
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == identifiers | set(queued)
    for job in list(added.values_list("pk", flat=True)):
        run_admitted_epias_job(job, now=after_release)
    assert sorted(market.requests) == sorted(
        [(REALTIME, 7, hole), (SETTLEMENT, 17, superseded.target_date)]
        + [(SETTLEMENT, 17, month) for month in unproven_months]
    )

    current = held.current_configuration
    assert current is not None
    held_first = EpiasConnectionRevision.objects.get(connection__plant=held, revision=1)
    OutageDetectionScan.objects.filter(pk=held_scan.pk).update(next_scan_at=after_release)
    claim = _claim(held_scan.pk, after_release)
    assert claim is not None
    assert (claim.measured_identity, claim.previous) == (held_first.pk, None)
    assert claim.start_day == current.created_at.astimezone(TIMEZONE).date()
    _publish(claim, evaluate_claim(claim, after_release), after_release)
    held_scan.refresh_from_db()
    assert held_scan.data_status == DetectionDataStatus.REFERENCE_UNVERIFIED
    assert not OutageReferenceDecision.objects.filter(configuration=current).exists()
    assert (
        OutageReferenceDecision.objects.get(pk=earlier_decision.pk).meter_identity_id
        == held_first.pk
    )
    unchanged = OutageCandidate.objects.get(pk=earlier_stop.pk)
    assert (unchanged.review_status, unchanged.retired_at, unchanged.revision) == (
        "pending",
        None,
        earlier_stop.revision,
    )


def test_migration_dates_only_what_the_connection_head_proves(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from pyracast.irradiance import local_day_bounds
    from pyracast.metering.meter_periods import meter_identity_at
    from pyracast.plants.measurements import select_measurements
    from tests.support.meter_periods import CODE

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    job = EpiasCollectionJob.objects.get(
        connection=link, source_kind=SETTLEMENT, target_date=date(2026, 9, 1)
    )
    assert job.period_end_day
    data = month_data(
        EpiasPlant(21, CODE, "Solar plant", "Solar"), job.target_date, job.period_end_day
    )
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=NOW)
    start, end = local_day_bounds(job.target_date, job.configuration.timezone)
    cutoff = NOW + HOUR / 2
    original = select_measurements(job.configuration, start, end, cutoff)
    assert len(original[0]) == 24
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    link = attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR, Meter(11, 21))
    detach(monkeypatch, plant, system.admin, NOW + 3 * HOUR)
    second = second_plant(system, monkeypatch)
    neighbour = attach(monkeypatch, second, system.admin, NOW, Meter(13, code=OTHER_CODE))
    third = second_plant(system, monkeypatch, name="Third")
    broken = attach(monkeypatch, third, system.admin, NOW, Meter(14, code="40X0000000000002"))
    candidates = [{"directory": "settlement", "id": i, "name": "One"} for i in (28, 27)]
    EpiasConnection.objects.filter(pk=neighbour.pk).update(settlement_candidates=candidates)
    EpiasConnection.objects.filter(pk=broken.pk).update(provider_plant_id=15)
    malformed = attach(
        monkeypatch,
        second_plant(system, monkeypatch, name="Legacy"),
        system.admin,
        NOW,
        Meter(16, code="40X0000000000003"),
    )
    EpiasConnection.objects.filter(pk=malformed.pk).update(settlement_candidates=candidates[:1])
    missing = attach(
        monkeypatch,
        second_plant(system, monkeypatch, name="Held"),
        system.admin,
        NOW,
        Meter(17, code="40X0000000000004"),
    )
    EpiasMeterEvidence.objects.filter(connection=missing).delete()
    ScheduleKnowledge.objects.filter(enabled_connection_revision__connection=missing).delete()
    EpiasConnectionRevision.objects.filter(connection=missing).delete()
    pre_collection_fields = [
        f.attname
        for f in EpiasCollectionJob._meta.concrete_fields
        if f.attname not in ("subscription_id", "requirement_id", "receipt_id")
    ]
    jobs = [
        {
            **row,
            "status": "superseded",
            "lease_token": None,
            "lease_expires_at": None,
            "dispatched_at": None,
            "active_meter_request_id": None,
        }
        if row["status"] in ("pending", "awaiting_publication", "running")
        or row["lease_token"] is not None
        or row["lease_expires_at"] is not None
        else row
        for row in EpiasCollectionJob.objects.order_by("pk").values(*pre_collection_fields)
    ]
    stamp = NOW + 4 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: stamp)
    try:
        migrate_schema(("metering", "0021_market_confirmation"))
        capsys.readouterr()
    finally:
        forward()
    output = capsys.readouterr().out
    assert f"connection {broken.pk} head mismatch" in output
    assert f"connection {missing.pk} head mismatch without a revision" in output
    assert f"connection {malformed.pk} malformed settlement candidates" in output
    rows = EpiasMeterEvidence.objects.order_by("connection_revision__revision")
    assert list(
        rows.filter(connection=link).values_list("outcome", "settlement_plant_id", "known_at")
    ) == [("unknown", None, stamp), ("established", 21, stamp)]
    assert rows.get(connection=neighbour).settlement_candidates == list(reversed(candidates))
    assert rows.get(connection=broken).outcome == "unknown"
    assert rows.get(connection=malformed).outcome == "unknown"
    assert not rows.filter(connection=missing).exists()
    assert select_measurements(job.configuration, start, end, cutoff) == original
    assert list(EpiasCollectionJob.objects.order_by("pk").values(*pre_collection_fields)) == jobs
    earlier = meter_identity_at(plant.pk, effective_at=NOW + 2 * HOUR, known_at=NOW + 2 * HOUR)
    assert earlier
    assert earlier.legacy_unknown
    later = meter_identity_at(plant.pk, effective_at=NOW + 2 * HOUR, known_at=stamp)
    assert later
    assert later.settlement_id == 21
