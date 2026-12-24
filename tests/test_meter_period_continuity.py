from collections.abc import Collection
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx
import pytest
from django.contrib.auth.models import User
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.models import F
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.epias import TIMEZONE, EpiasClient, EpiasDay, EpiasPlant
from pyracast.hosted_weather.points import rounded_point
from pyracast.local_time import local_day_bounds
from pyracast.metering.code_state import plant_code_state
from pyracast.metering.market_priority import METER
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasJobStatus,
    EpiasMeterEvidence,
    EpiasSnapshot,
    EpiasSourceKind,
    LookupOutcome,
    OfficialScheduleJob,
    PlantCodeProposal,
    ScheduleDiscoveryJob,
    SettlementEvidenceOutcome,
)
from pyracast.metering.operations import disconnect_epias, reconnect_epias
from pyracast.metering.plant_codes import connect_proposal
from pyracast.metering.scheduler import (
    enqueue_due_epias_jobs,
    enqueue_settlement_backfill,
)
from pyracast.method_forecasts.weather_history_eligibility import HistorySite, meter_evidence
from pyracast.plants import training
from pyracast.plants.activation import record_activation
from pyracast.plants.forecast_archive import prepare_forecast_issuances
from pyracast.plants.measurements import production_identity_at, production_identity_current
from pyracast.plants.models import (
    CalibrationRun,
    CalibrationStatus,
    Plant,
    PlantEvent,
)
from pyracast.plants.preparation import prepare_calibration
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW, System, with_provider_site
from tests.support.historical_production_identity import record_identity
from tests.support.market_directory import check_proposal
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_periods import (
    CODE,
    EVIDENCE_INSERT_GUARD,
    OTHER_CODE,
    Meter,
    attach,
    collected,
    detach,
    job_for,
    legacy_staging,
    record_settlement_identity,
    release,
    revision_rows,
    second_plant,
    seed_revision,
    snapshot_of,
)
from tests.support.metering import (
    NEXT_NIGHT,
    connected,
    day_data,
    repair_jobs,
    run_admitted_epias_job,
    unconnected,
)
from tests.support.plant_capacity import MORNING, CapacitySite
from tests.support.plant_capacity import capacity_site as capacity_site
from tests.support.plant_operations import make_plant, snapshot_for
from tests.support.plant_training import actual_snapshot_for
from tests.support.provisional_measurements import DAY as SNAPSHOT_DAY
from tests.support.provisional_measurements import hourly_readings
from tests.support.settlement_calibration import settlement

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
DAY = timedelta(days=1)
REALTIME = EpiasSourceKind.REALTIME_GENERATION
SETTLEMENT = EpiasSourceKind.SETTLEMENT_INJECTION


def at(day: date, hour: int) -> datetime:
    return datetime.combine(day, time(hour), UTC)


def starts(connection: EpiasConnection) -> list[tuple[int, int]]:
    return list(revision_rows(connection).values_list("revision", "meter_period_start"))


def refused(error: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    return getattr(error.value.__cause__, "sqlstate", None)


def market_day(moment: datetime) -> date:
    return moment.astimezone(TIMEZONE).date()


def pending_initial(connection: EpiasConnection) -> set[tuple[str, date]]:
    return set(
        EpiasCollectionJob.objects.filter(
            connection=connection, connection_revision=connection.revision, status="pending"
        ).values_list("source_kind", "target_date")
    )


# M8 · The writer records where each meter period starts; the database refuses another value.


def test_the_writer_continues_a_meter_period_only_for_the_same_meter_held_without_a_break(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    admin = system.admin
    moment = NOW

    def step(meter: Meter, *, reconnect: bool = True) -> EpiasConnection:
        nonlocal moment
        moment += HOUR
        if reconnect:
            detach(monkeypatch, plant, admin, moment)
            moment += HOUR
        return attach(monkeypatch, plant, admin, moment, meter)

    step(Meter())
    step(Meter(settlement=17))
    step(Meter(settlement=29), reconnect=False)
    step(Meter(realtime=8, settlement=29))
    step(Meter(settlement=29))
    step(Meter(code=OTHER_CODE))
    step(Meter())
    EpiasConnection.objects.filter(pk=linked.pk).update(revision=F("revision") + 1)
    current = step(Meter())

    assert starts(current) == [
        (1, 1),
        (2, 1),
        (3, 1),
        (4, 4),
        (5, 5),
        (6, 6),
        (7, 7),
        (8, 8),
        (10, 10),
    ]


@pytest.mark.parametrize("frozen", [True, False], ids=["same_instant", "apart"])
def test_an_intervening_plant_keeps_the_local_meter_period_and_run(
    monkeypatch: pytest.MonkeyPatch, frozen: bool
) -> None:
    system, plant, _linked = connected(monkeypatch)
    neighbour = second_plant(system, monkeypatch)
    moments = iter([NOW] * 5 if frozen else [NOW + offset * HOUR for offset in range(1, 6)])
    release(monkeypatch, plant, system.admin, next(moments))
    attach(monkeypatch, neighbour, system.admin, next(moments))
    release(monkeypatch, neighbour, system.admin, next(moments))
    current = attach(monkeypatch, plant, system.admin, next(moments))

    assert starts(current) == [(1, 1), (2, 1)]
    assert list(
        EpiasConnectionRevision.objects.filter(connection=current)
        .order_by("revision")
        .values_list("code_run_start", flat=True)
    ) == [1, 1]
    if frozen:
        assert len(set(EpiasConnectionRevision.objects.values_list("connected_at", flat=True))) == 1


def test_plan_connection_write_matches_what_the_writer_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.acting import ActingRole
    from pyracast.accounts.authorization import ActedBy
    from pyracast.metering.operations import (
        ConnectionWrite,
        EvidenceUpdateWrite,
        NewRevisionWrite,
        NoConnectionWrite,
        VerifiedMeter,
        _apply_connection_write,
        evidence_head,
        locked_connection,
        locked_metering_plant,
        plan_connection_write,
        planned_run,
    )

    system, plant = unconnected(monkeypatch)
    neighbour = second_plant(system, monkeypatch)
    admin = system.admin
    moment = NOW

    def snapshot(
        target: Plant,
    ) -> tuple[tuple[object, ...] | None, list[tuple[int, int, int]], int, int]:
        row = (
            EpiasConnection.objects.filter(plant=target)
            .values_list(
                "revision",
                "eic",
                "provider_plant_id",
                "settlement_plant_id",
                "enabled",
                "reconnect_required",
            )
            .first()
        )
        revisions = list(
            EpiasConnectionRevision.objects.filter(connection__plant=target)
            .order_by("revision")
            .values_list("revision", "meter_period_start", "code_run_start")
        )
        events = PlantEvent.objects.filter(plant=target).count()
        jobs = EpiasCollectionJob.objects.filter(plant=target).count()
        return row, revisions, events, jobs

    def apply(
        target: Plant,
        meter: Meter,
        *,
        replace: bool = True,
        reconnect: bool = False,
    ) -> ConnectionWrite:
        nonlocal moment
        moment += HOUR
        if reconnect:
            detach(monkeypatch, target, admin, moment)
            moment += HOUR
        assert meter.identity.eic is not None
        verified = VerifiedMeter(
            meter.identity.eic, meter.identity.id, meter.settlement, meter.identity.name
        )
        with monkeypatch.context() as clock, transaction.atomic():
            clock.setattr(timezone, "now", lambda: moment)
            locked = locked_metering_plant(target.pk)
            assert locked is not None
            existing = locked_connection(locked)
            before = snapshot(target)
            plan = plan_connection_write(
                existing, verified, prior=evidence_head(existing), replace=replace
            )
            run = planned_run(existing, plan)
            assert snapshot(target) == before
            written = _apply_connection_write(
                locked, existing, verified, plan, ActedBy(admin, ActingRole.PLATFORM)
            )
        after_row, after_revisions, after_events, after_jobs = snapshot(target)
        assert after_row is not None
        match plan:
            case NoConnectionWrite():
                assert not written
                assert (after_row, after_revisions, after_events, after_jobs) == before
                assert (plan.revision, plan.settlement_plant_id, plan.meter_period_start) == (
                    after_row[0],
                    after_row[3],
                    None,
                )
                assert run == after_revisions[-1][2]
            case EvidenceUpdateWrite():
                assert written
                assert after_revisions == before[1]
                assert (plan.revision, plan.settlement_plant_id, plan.meter_period_start) == (
                    after_row[0],
                    after_row[3],
                    None,
                )
                assert run == after_revisions[-1][2]
            case NewRevisionWrite():
                assert written
                assert len(after_revisions) == len(before[1]) + 1
                assert (plan.revision, plan.settlement_plant_id, plan.meter_period_start) == (
                    after_row[0],
                    after_row[3],
                    after_revisions[-1][1],
                )
                assert after_revisions[-1] == (
                    plan.revision,
                    plan.meter_period_start,
                    plan.code_run_start,
                )
                assert run == plan.code_run_start
        return plan

    first = apply(plant, Meter())
    assert first == NewRevisionWrite(1, None, 1, 1)
    for replace_flag, candidate in (
        (True, Meter()),
        (False, Meter()),
        (False, Meter(realtime=8)),
        (False, Meter(code=OTHER_CODE)),
    ):
        noop = apply(plant, candidate, replace=replace_flag)
        assert noop == NoConnectionWrite(1, None)

    assert apply(plant, Meter(), reconnect=True).meter_period_start == 1
    learned = apply(plant, Meter(settlement=17), reconnect=True)
    assert learned == NewRevisionWrite(3, 17, 1, 1)
    for replace_flag, candidate in (
        (True, Meter(settlement=17)),
        (False, Meter(settlement=29)),
        (False, Meter(realtime=8, settlement=29)),
    ):
        skipped = apply(plant, candidate, replace=replace_flag)
        assert skipped == NoConnectionWrite(3, 17)

    assert apply(plant, Meter()) == EvidenceUpdateWrite(3, 17, SettlementEvidenceOutcome.ABSENT)
    assert apply(plant, Meter(settlement=29)).meter_period_start == 4
    assert apply(plant, Meter(realtime=8, settlement=29), reconnect=True).meter_period_start == 5
    assert apply(plant, Meter(settlement=29), reconnect=True).meter_period_start == 6
    assert apply(plant, Meter(code=OTHER_CODE), reconnect=True).meter_period_start == 7
    assert apply(plant, Meter(), reconnect=True).meter_period_start == 8
    enriched = apply(plant, Meter(settlement=17), replace=False)
    assert enriched == EvidenceUpdateWrite(8, 17)
    EpiasConnection.objects.filter(plant=plant).update(revision=F("revision") + 1)
    assert apply(plant, Meter(), reconnect=True).meter_period_start == 10

    moment += HOUR
    release(monkeypatch, plant, admin, moment)
    neighbour_write = apply(neighbour, Meter())
    assert neighbour_write == NewRevisionWrite(1, None, 1, 1)
    moment += HOUR
    release(monkeypatch, neighbour, admin, moment)
    continued = apply(plant, Meter())
    assert continued == NewRevisionWrite(11, 17, 10, 10)


def bare_connection(
    plant_id: int, actor: User, code: str = CODE, *, enabled: bool = True
) -> EpiasConnection:
    return EpiasConnection.objects.create(
        plant_id=plant_id,
        provider_plant_id=7,
        eic=code,
        name="Plant",
        enabled=enabled,
        connected_by=actor,
    )


def stored(connection: EpiasConnection, revision: int, start: int, **values: Any) -> Any:
    return seed_revision(
        **{
            "connection": connection,
            "revision": revision,
            "provider_plant_id": 7,
            "eic": connection.eic,
            "connected_at": NOW,
            "meter_period_start": start,
            "code_run_start": start,
        }
        | values
    )


@pytest.mark.parametrize(
    ("period", "run", "identifier", "reason", "outcome", "source", "scenario", "accepted"),
    [
        (2, 1, 10, "", "established", "activation", "direct", False),
        (2, 1, 10, "settlement_changed", "established", "activation", "direct", False),
        (1, 1, 20, "", "established", "activation", "direct", False),
        (1, 1, 20, "settlement_changed", "established", "activation", "direct", False),
        (2, 1, 20, "", "established", "activation", "direct", False),
        (2, 2, 20, "settlement_changed", "established", "activation", "direct", False),
        (1, 1, None, "", "absent", "activation", "direct", False),
        (2, 1, None, "settlement_changed", "absent", "activation", "direct", False),
        (2, 1, 10, "settlement_changed", "absent", "activation", "direct", False),
        (1, 1, 20, "settlement_changed", "absent", "activation", "direct", False),
        (2, 1, 20, "", "absent", "activation", "direct", False),
        (2, 2, 20, "settlement_changed", "absent", "activation", "direct", False),
        (2, 1, 20, "settlement_changed", "absent", "contradiction_resolution", "hold", False),
        (2, 1, 20, "settlement_changed", "established", "activation", "direct", True),
        (2, 1, 20, "settlement_changed", "established", "contradiction_resolution", "hold", True),
        (2, 1, 20, "settlement_changed", "absent", "activation", "direct", True),
        (2, 1, 20, "settlement_changed", "absent", "activation", "hold", True),
        (2, 1, 20, "settlement_changed", "absent", "activation", "anonymous", False),
        (1, 1, 10, "", "established", "activation", "inverted", False),
    ],
    ids=[
        "split",
        "split-with-reason",
        "continuation",
        "continuation-with-reason",
        "missing-reason",
        "wrong-code-run",
        "lost-id",
        "retained-dropped-id",
        "retained-same-id-split",
        "retained-continuation",
        "retained-missing-reason",
        "retained-wrong-code-run",
        "contradiction-resolution-absent",
        "verified-settlement-switch",
        "contradiction-resolution-verified-switch",
        "confirmed-retry-retained-settlement",
        "confirmed-retry-retained-settlement-with-hold",
        "anonymous-retained-settlement",
        "inverted-knowledge",
    ],
)
def test_opening_evidence_must_agree_with_the_enriched_predecessor(
    monkeypatch: pytest.MonkeyPatch,
    period: int,
    run: int,
    identifier: int | None,
    reason: str,
    outcome: str,
    source: str,
    scenario: str,
    accepted: bool,
) -> None:
    from pyracast.metering.meter_periods import settlement_collection_eligible

    system, plant = unconnected(monkeypatch)
    meter = attach(monkeypatch, plant, system.admin, NOW, Meter())
    record_settlement_identity(meter, 10, at=NOW + HOUR)
    hold_id: int | None = None
    if scenario == "hold":
        hold_at = NOW + 90 * MINUTE
        hold_id = EpiasMeterEvidence.objects.create(
            connection=meter,
            connection_revision=revision_rows(meter).get(revision=1),
            entry_kind="update",
            source="scheduled_settlement",
            outcome="contradicted",
            settlement_plant_id=10,
            settlement_candidates=[{"directory": "settlement", "id": 20, "name": "New"}],
            effective_at=hold_at,
            observed_at=hold_at,
            known_at=hold_at,
        ).pk
    EpiasConnection.objects.filter(pk=meter.pk).update(revision=2, settlement_plant_id=identifier)
    meter.refresh_from_db()
    at = NOW + (30 * MINUTE if scenario == "inverted" else 2 * HOUR)

    def write() -> None:
        with transaction.atomic():
            revision = EpiasConnectionRevision.objects.create(
                connection=meter,
                revision=2,
                provider_plant_id=7,
                eic=CODE,
                meter_period_start=period,
                code_run_start=run,
                connected_at=at,
            )
            EpiasMeterEvidence.objects.create(
                connection=meter,
                connection_revision=revision,
                entry_kind="opening",
                source=source,
                outcome=outcome,
                settlement_plant_id=identifier,
                local_replacement_reason=reason,
                resolves_id=hold_id,
                operator=None if scenario == "anonymous" else system.admin,
                effective_at=at,
                observed_at=at,
                known_at=at,
            )

    if not accepted:
        with pytest.raises(IntegrityError) as error:
            write()
        assert refused(error) == "23514"
        if scenario == "inverted":
            assert "advance in knowledge order" in str(error.value)
        if source == "contradiction_resolution" or scenario == "anonymous":
            assert (
                "Unconfirmed settlement switch requires activation by a recorded operator"
                in str(error.value)
            )
        return
    write()
    assert starts(meter) == [(1, 1), (2, 2)]
    assert revision_rows(meter).get(revision=2).code_run_start == 1
    assert settlement_collection_eligible(meter) is (outcome == "established")


@pytest.mark.parametrize("immediate", [False, True])
def test_a_revision_requires_opening_evidence_at_commit(
    monkeypatch: pytest.MonkeyPatch, immediate: bool
) -> None:
    system, plant = unconnected(monkeypatch)
    meter = bare_connection(plant.pk, system.admin)

    def write_without_opening() -> None:
        with transaction.atomic():
            EpiasConnectionRevision.objects.create(
                connection=meter,
                revision=1,
                provider_plant_id=7,
                eic=CODE,
                meter_period_start=1,
                code_run_start=1,
                connected_at=NOW,
            )
            assert revision_rows(meter).exists()
            if immediate:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SET CONSTRAINTS epiasconnectionrevision_opening_evidence_chk IMMEDIATE"
                    )

    with pytest.raises(IntegrityError) as error:
        write_without_opening()
    assert refused(error) == "23514"
    assert not revision_rows(meter).exists()


@pytest.mark.parametrize(
    "case",
    [
        "fixed",
        "past",
        "missing_head",
        "seed",
        "unknown",
        "backdated",
        "out_of_order",
        "resolution",
        "unresolved_hold",
    ],
)
def test_evidence_requires_the_current_revision_and_a_valid_source(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    system, plant = unconnected(monkeypatch)
    initial_settlement = 10 if case == "unresolved_hold" else None
    meter = attach(monkeypatch, plant, system.admin, NOW, Meter(settlement=initial_settlement))
    first = revision_rows(meter).get()
    if case == "past":
        detach(monkeypatch, plant, system.admin, NOW)
        attach(monkeypatch, plant, system.admin, NOW)
    elif case == "missing_head":
        EpiasConnection.objects.filter(pk=meter.pk).update(revision=2)
    elif case == "out_of_order":
        record_settlement_identity(meter, 10, at=NOW + HOUR)
    elif case == "unresolved_hold":
        EpiasMeterEvidence.objects.create(
            connection=meter,
            connection_revision=first,
            entry_kind="update",
            source="scheduled_settlement",
            outcome="contradicted",
            settlement_plant_id=10,
            settlement_candidates=[{"directory": "settlement", "id": 99, "name": "Other"}],
            effective_at=NOW + HOUR,
            observed_at=NOW + HOUR,
            known_at=NOW + HOUR,
        )
    source = {"seed": "migration_seed", "resolution": "contradiction_resolution"}.get(
        case, "scheduled_settlement"
    )
    outcome = "unknown" if case == "unknown" else "established"
    settlement_id = None if case == "unknown" else 10
    effective_at = (
        NOW - HOUR
        if case == "backdated"
        else (NOW + 2 * HOUR if case == "unresolved_hold" else NOW)
    )
    known_at = NOW + 2 * HOUR if case == "unresolved_hold" else NOW

    def insert_evidence() -> None:
        with transaction.atomic():
            if case == "fixed":
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            EpiasMeterEvidence.objects.create(
                connection=meter,
                connection_revision=first,
                entry_kind="update",
                source=source,
                outcome=outcome,
                settlement_plant_id=settlement_id,
                effective_at=effective_at,
                observed_at=effective_at,
                known_at=known_at,
            )

    with pytest.raises(DatabaseError) as error:
        insert_evidence()
    assert getattr(error.value.__cause__, "sqlstate", None) == (
        "25001" if case == "fixed" else "23514"
    )


def test_the_database_refuses_a_meter_period_the_stored_revisions_do_not_support(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, _ = connected(monkeypatch)
    code, replacement = "40X0000000000005", "40X0000000000006"
    own = bare_connection(second_plant(system, monkeypatch).pk, system.admin, code)
    other = bare_connection(
        second_plant(system, monkeypatch, name="Third").pk, system.admin, code, enabled=False
    )
    first = stored(own, 1, 1)

    def refusal(**values: Any) -> str | None:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            stored(**values)
        return refused(error)

    EpiasConnection.objects.filter(pk=own.pk).update(revision=2)
    assert refusal(connection=own, revision=2, start=0) == "23514"
    assert refusal(connection=own, revision=2, start=3) == "23514"
    assert refusal(connection=own, revision=2, start=1, provider_plant_id=8) == "23514"
    assert refusal(connection=own, revision=2, start=1, eic=replacement) == "23514"
    assert refusal(connection=own, revision=2, start=2) == "23514"
    stored(other, 1, 1)
    second = stored(own, 2, 1)
    assert second.code_run_start == first.code_run_start
    EpiasConnection.objects.filter(pk=own.pk).update(revision=3)
    stored(own, 3, 3, eic=replacement)
    EpiasConnection.objects.filter(pk=own.pk).update(revision=4)
    assert refusal(connection=own, revision=4, start=2) == "23514"
    assert stored(own, 4, 4).meter_period_start == 4

    with pytest.raises(IntegrityError) as error, transaction.atomic():
        EpiasConnectionRevision.objects.filter(pk=second.pk).update(connected_at=NOW + HOUR)
    assert refused(error) == "23514"
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        EpiasConnectionRevision.objects.filter(pk=second.pk).update(meter_period_start=2)
    assert refused(error) == "23514"


@pytest.mark.parametrize("revision", [2, 3])
def test_a_revision_must_match_its_parent(monkeypatch: pytest.MonkeyPatch, revision: int) -> None:
    _, _, linked = connected(monkeypatch)
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        stored(linked, revision, 1 if revision == 2 else 3)
    assert refused(error) == "23514"


def test_a_gap_only_permits_a_fresh_period_and_run(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(revision=3)
    for period, run in ((1, 1), (3, 1), (1, 3)):
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            stored(linked, 3, period, code_run_start=run)
        assert refused(error) == "23514"
    stored(linked, 3, 3)
    assert starts(linked) == [(1, 1), (3, 3)]


def test_the_guard_checks_the_parent_before_the_deferred_foreign_key() -> None:
    with transaction.atomic(), pytest.raises(IntegrityError) as error, transaction.atomic():
        stored(EpiasConnection(pk=-1, eic=CODE), 1, 1)
    assert refused(error) == "23503"


def test_a_revision_cannot_use_a_fixed_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = unconnected(monkeypatch)

    def insert() -> None:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            meter = EpiasConnection.objects.create(plant=plant, eic=CODE, provider_plant_id=7)
            stored(meter, 1, 1)

    with pytest.raises(DatabaseError) as error:
        insert()
    assert getattr(error.value.__cause__, "sqlstate", None) == "25001"


def test_global_id_order_does_not_constrain_independent_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    own = bare_connection(plant.pk, system.admin)
    other = bare_connection(second_plant(system, monkeypatch).pk, system.admin, enabled=False)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT nextval(pg_get_serial_sequence('metering_epiasconnectionrevision','id'))"
        )
        row = cursor.fetchone()
        assert row is not None
        (reserved,) = row
    later = stored(other, 1, 1)
    first = stored(own, 1, 1, id=reserved)
    assert first.pk < later.pk


def test_concurrent_revision_writers_see_the_tail_after_the_parent_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    own = bare_connection(plant.pk, system.admin)

    def append() -> None:
        with transaction.atomic():
            EpiasConnection.objects.filter(pk=own.pk).update(revision=2)
            stored(own, 2, 1)

    behind_open_transaction(lambda: stored(own, 1, 1), append, expect_waiter="blocks")
    assert starts(own) == [(1, 1), (2, 1)]
    with pytest.raises(IntegrityError) as error, transaction.atomic():
        stored(own, 2, 1)
    assert refused(error) == "23514"


def test_a_waiting_insert_checks_the_new_tail_before_uniqueness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    own = bare_connection(plant.pk, system.admin)

    def repeat() -> str | None:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            stored(own, 1, 1)
        return refused(error)

    _, state = behind_open_transaction(lambda: stored(own, 1, 1), repeat, expect_waiter="blocks")
    assert state == "23514"
    assert starts(own) == [(1, 1)]


def test_own_revision_ignores_an_uncommitted_foreign_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, own = connected(monkeypatch)
    other = bare_connection(second_plant(system, monkeypatch).pk, system.admin, enabled=False)
    EpiasConnection.objects.filter(pk=own.pk).update(revision=2)
    behind_open_transaction(
        lambda: stored(other, 1, 1), lambda: stored(own, 2, 1), expect_waiter="returns"
    )
    assert starts(own) == [(1, 1), (2, 1)]


def test_two_identical_reconnect_requests_queue_one_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _linked = connected(monkeypatch)
    access = Platform(system.admin)
    assert disconnect_epias(
        plant.pk,
        access=access,
        expected_version=plant_code_state(plant).version,
    )
    requests = [
        reconnect_epias(
            plant.pk,
            access=access,
            expected_version=plant_code_state(plant).version,
        )
        for _ in range(2)
    ]
    assert requests == [True, False]


def test_two_verified_reconnects_applied_together_write_one_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, _ = connected(monkeypatch)
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    first, second = behind_open_transaction(
        lambda: attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR),
        lambda: attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR),
    )
    assert first.revision == second.revision == 2
    assert starts(first) == [(1, 1), (2, 1)]


def verify_reconnect(
    monkeypatch: pytest.MonkeyPatch, plant_id: int, actor: User, meter: Meter
) -> None:
    """Run the queued verification in the afternoon via stubbed market HTTP transport."""
    import httpx

    from pyracast.epias import AUTH_URL
    from tests.support.epias import PASSWORD, TICKET, USERNAME

    plant = EpiasConnection.objects.select_related("plant__region").get(plant_id=plant_id).plant
    lookup = PlantCodeProposal.objects.open().filter(plant=plant, manual_only=True).first()
    if lookup is None:
        return
    afternoon = timezone.now() + 8 * HOUR
    later = afternoon + DAY
    for waiting in (ScheduleDiscoveryJob, OfficialScheduleJob):
        waiting.objects.update(available_at=later)
    EpiasCollectionJob.objects.filter(status="pending").update(available_at=later)
    realtime_item = {
        "id": meter.identity.id,
        "eic": meter.identity.eic,
        "name": meter.identity.name,
        "shortName": meter.identity.short_name,
    }
    settlement_items = (
        [{**realtime_item, "id": meter.settlement}] if meter.settlement is not None else []
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if request.url.path.endswith("/powerplant-list"):
            return httpx.Response(200, json={"items": [realtime_item]})
        if request.url.path.endswith("/injection-quantity-powerplant-list"):
            return httpx.Response(
                200,
                json={
                    "items": settlement_items
                    or [
                        {"id": 33, "eic": "40W000000000788C", "name": "Other", "shortName": "Other"}
                    ]
                },
            )
        raise AssertionError(f"Unexpected market URL: {request.url}")

    with (
        monkeypatch.context() as clock,
        httpx.Client(transport=httpx.MockTransport(respond)) as transport,
    ):
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        clock.setattr(timezone, "now", lambda: afternoon)
        check_proposal(lookup.pk, client=client)
        lookup.refresh_from_db()
        if (
            lookup.retired_at is None
            and lookup.manual_error == ""
            and lookup.outcome == LookupOutcome.MATCHED
        ):
            connect_proposal(
                Platform(actor),
                plant.region.tenant_id,
                plant.region_id,
                plant.pk,
                proposal_id=lookup.pk,
                expected_version=plant_code_state(plant).version,
            )


@pytest.mark.parametrize("other_code_proposed", [False, True])
def test_a_verified_reconnect_continues_the_meter_and_queues_only_what_it_missed(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, other_code_proposed: bool
) -> None:
    site = capacity_site
    plant, admin = site.plant, site.system.admin
    linked = attach(monkeypatch, plant, admin, MORNING - 2 * DAY)
    first_batch = EpiasCollectionJob.objects.filter(connection=linked).order_by("-target_date")
    missed = list(first_batch[:2])
    collected(first_batch[2:], MORNING - DAY)
    EpiasCollectionJob.objects.filter(pk__in=[job.pk for job in missed]).update(
        status=EpiasJobStatus.FAILED
    )
    access = Platform(admin)
    assert disconnect_epias(
        plant.pk,
        access=access,
        expected_version=plant_code_state(plant).version,
    )
    plant.refresh_from_db()
    assert reconnect_epias(
        plant.pk,
        access=access,
        expected_version=plant_code_state(plant).version,
    )
    events = PlantEvent.objects.filter(plant=plant, action="epias_connected")
    before = (events.count(), EpiasCollectionJob.objects.count())
    if other_code_proposed:
        code_url = f"{site.plant_url}code/"
        version = site.client.get(code_url).json()["version"]
        response = site.client.post(
            code_url,
            {"operation": "propose", "code": OTHER_CODE, "expected_version": version},
            content_type="application/json",
        )
        assert response.status_code == 200, response.content
    verify_reconnect(monkeypatch, plant.pk, admin, Meter())

    linked.refresh_from_db()
    if other_code_proposed:
        assert (linked.revision, linked.enabled) == (1, False)
        assert (events.count(), EpiasCollectionJob.objects.count()) == before
        return
    assert starts(linked) == [(1, 1), (2, 1)]
    assert events.count() == before[0] + 1
    assert pending_initial(linked) == {(REALTIME, job.target_date) for job in missed}
    from pyracast.metering.models import MeterRequirement

    assert not MeterRequirement.objects.filter(
        period__period_start__gt=missed[0].target_date
    ).exists()


# M10 · Worker fences stay per activation.


def test_a_job_leased_before_a_same_meter_reconnect_cannot_publish_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=linked).first()
    assert job is not None

    def fetch(provider: EpiasPlant, day: date) -> EpiasDay:
        detach(monkeypatch, plant, system.admin, NOW + HOUR)
        attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR)
        return day_data(provider, day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    assert not EpiasSnapshot.objects.filter(job=job).exists()
    assert EpiasConnection.objects.get(pk=linked.pk).revision == 2


# M3 · A same-meter reconnect queues only what the meter period did not collect.


def test_a_reconnect_after_the_night_queues_only_the_days_the_meter_did_not_collect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    batch = EpiasCollectionJob.objects.filter(connection=linked).order_by("-target_date")
    yesterday, failed_day, *rest = batch
    collected(rest[:-1], NOW)
    EpiasCollectionJob.objects.filter(pk=failed_day.pk).update(
        status=EpiasJobStatus.FAILED, attempts=3
    )
    snapshot_of(failed_day, failed_day.target_date, NOW, complete=False)
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    reconnected = attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR)

    queued = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=2)
    assert set(queued.values_list("target_date", flat=True)) == {
        yesterday.target_date,
        failed_day.target_date,
        rest[-1].target_date,
    }
    assert all(row["background"] for row in queued.values("background"))
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    monkeypatch.setattr(timezone, "now", lambda: NOW + 3 * HOUR)
    assert enqueue_due_epias_jobs(now=NOW + 3 * HOUR) == []
    assert enqueue_due_epias_jobs(now=NOW + 3 * HOUR) == []
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == identifiers
    assert reconnected.revision == 2


def test_a_reconnect_inside_the_night_retries_yesterday_before_the_morning_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    collected(EpiasCollectionJob.objects.filter(connection=linked), NOW)
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    nightly = EpiasCollectionJob.objects.filter(
        pk__in=enqueue_due_epias_jobs(now=NEXT_NIGHT), retry_until__isnull=False
    ).order_by("-target_date")
    yesterday = nightly.first()
    assert yesterday is not None
    assert yesterday.target_date == market_day(NEXT_NIGHT) - DAY
    deadline = yesterday.retry_until
    EpiasCollectionJob.objects.filter(pk=yesterday.pk).update(
        status=EpiasJobStatus.FAILED, attempts=3
    )
    for attempt in (1, 2, 3):
        snapshot_of(yesterday, yesterday.target_date, NEXT_NIGHT, complete=False, attempt=attempt)
    detach(monkeypatch, plant, system.admin, NEXT_NIGHT + HOUR)
    attach(monkeypatch, plant, system.admin, NEXT_NIGHT + 2 * HOUR)

    retried = EpiasCollectionJob.objects.get(
        connection=linked,
        connection_revision=2,
        status="pending",
        requirement=yesterday.requirement,
    )
    assert retried.requirement == yesterday.requirement
    assert (
        EpiasCollectionJob.objects.filter(
            connection=linked, connection_revision=2, status="pending"
        ).count()
        == 7
    )
    assert retried.target_date == yesterday.target_date
    assert (retried.retry_until, retried.background) == (deadline, False)
    lease = claim_epias_job(retried.pk, NEXT_NIGHT + 2 * HOUR)
    assert lease is not None
    assert deadline is not None
    assert deadline > NEXT_NIGHT + 2 * HOUR


def settlement_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, EpiasConnection, list[EpiasCollectionJob]]:
    system, plant, linked = connected(monkeypatch)
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    linked = attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR, Meter(settlement=17))
    months = list(
        EpiasCollectionJob.objects.filter(
            connection=linked, connection_revision=2, source_kind=SETTLEMENT
        ).order_by("-target_date")
    )
    collected(
        EpiasCollectionJob.objects.filter(
            connection=linked, connection_revision=2, source_kind=REALTIME
        ),
        NOW + 2 * HOUR,
    )
    return system, linked, months


def test_a_reconnect_requests_again_only_the_settlement_months_without_a_successful_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, linked, months = settlement_connection(monkeypatch)
    awaiting, failed, *settled = months
    collected(settled, NOW + 2 * HOUR)
    EpiasCollectionJob.objects.filter(pk=awaiting.pk).update(
        status=EpiasJobStatus.AWAITING_PUBLICATION
    )
    snapshot_of(awaiting, awaiting.target_date, NOW + 2 * HOUR, complete=False)
    EpiasCollectionJob.objects.filter(pk=failed.pk).update(status=EpiasJobStatus.FAILED)
    plant = linked.plant
    detach(monkeypatch, plant, system.admin, NOW + 3 * HOUR)
    reconnected = attach(monkeypatch, plant, system.admin, NOW + 4 * HOUR, Meter(settlement=17))

    assert pending_initial(reconnected) == {
        (SETTLEMENT, awaiting.target_date),
        (SETTLEMENT, failed.target_date),
    }
    identifiers = set(EpiasCollectionJob.objects.values_list("pk", flat=True))
    monkeypatch.setattr(timezone, "now", lambda: NOW + 5 * HOUR)
    enqueue_due_epias_jobs(now=NOW + 5 * HOUR)
    assert set(EpiasCollectionJob.objects.values_list("pk", flat=True)) == identifiers


def test_a_month_an_earlier_activation_collected_only_in_part_is_requested_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, linked, months = settlement_connection(monkeypatch)
    collected(months, NOW + 2 * HOUR)
    truncated = months[0]
    EpiasCollectionJob.objects.filter(pk=truncated.pk).update(
        period_end_day=truncated.target_date + 14 * DAY
    )
    detach(monkeypatch, linked.plant, system.admin, NOW + 3 * HOUR)
    reconnected = attach(
        monkeypatch, linked.plant, system.admin, NOW + 4 * HOUR, Meter(settlement=17)
    )

    assert pending_initial(reconnected) == {(SETTLEMENT, truncated.target_date)}


@pytest.mark.parametrize("stored", ["another_settlement_id", "truncated_month"])
def test_a_month_the_activation_holds_for_another_id_or_end_is_requested_in_full(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    _, _, linked = connected(monkeypatch)
    record_settlement_identity(linked, 17, at=NOW + HOUR)
    assert enqueue_settlement_backfill(linked, NOW + HOUR)
    month = EpiasCollectionJob.objects.filter(connection=linked, source_kind=SETTLEMENT).latest(
        "target_date"
    )
    EpiasCollectionJob.objects.filter(pk=month.pk).update(
        subscription=None,
        requirement=None,
        **(
            {"provider_plant": month.provider_plant | {"id": 29}}
            if stored == "another_settlement_id"
            else {"period_end_day": month.target_date + 14 * DAY}
        ),
    )
    held = set(EpiasCollectionJob.objects.values_list("pk", flat=True))

    monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * HOUR)
    enqueue_due_epias_jobs(now=NOW + 2 * HOUR)
    added = EpiasCollectionJob.objects.exclude(pk__in=held)
    assert list(
        added.values_list("source_kind", "target_date", "period_end_day", "provider_plant__id")
    ) == [(SETTLEMENT, month.target_date, month.period_end_day, 17)]
    assert enqueue_due_epias_jobs(now=NOW + 2 * HOUR) == []
    assert added.count() == 1


def test_a_missing_initial_day_is_queued_alone_beside_months_learnt_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, linked = connected(monkeypatch)
    record_settlement_identity(linked, 17, at=NOW + HOUR)
    assert enqueue_settlement_backfill(linked, NOW + HOUR)
    hole = EpiasCollectionJob.objects.filter(connection=linked, source_kind=REALTIME).order_by(
        "-target_date"
    )[40]
    hole.delete()
    held = set(EpiasCollectionJob.objects.values_list("pk", flat=True))

    monkeypatch.setattr(timezone, "now", lambda: NOW + 2 * HOUR)
    enqueue_due_epias_jobs(now=NOW + 2 * HOUR)
    added = EpiasCollectionJob.objects.exclude(pk__in=held)
    assert list(added.values_list("source_kind", "target_date")) == [(REALTIME, hole.target_date)]
    assert enqueue_due_epias_jobs(now=NOW + 2 * HOUR) == []
    assert added.count() == 1


def test_the_night_after_a_reconnect_rereads_the_week_and_repairs_only_what_the_period_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, linked = connected(monkeypatch)
    batch = list(EpiasCollectionJob.objects.filter(connection=linked).order_by("-target_date"))
    hole, spent = batch[20], batch[30]
    from pyracast.metering.models import MeterPeriod, MeterRequirement

    assert spent.requirement
    assert hole.requirement
    from tests.support.job_states import fail_meter_requirements

    fail_meter_requirements(
        MeterRequirement.objects.filter(
            pk__in=[spent.requirement.pk, hole.requirement.pk], status="pending"
        ),
        now=NOW,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    MeterPeriod.objects.filter(pk=spent.requirement.period_id).update(
        repair_exhausted_at=NOW, repair_nights_used=3
    )
    collected([job for job in batch if job not in (hole, spent)], NOW)
    EpiasCollectionJob.objects.filter(pk__in=(hole.pk, spent.pk)).update(
        status=EpiasJobStatus.FAILED
    )
    for night in (1, 2, 3):
        moment = NEXT_NIGHT - night * DAY
        job_for(
            linked,
            configuration_of_plant(plant),
            REALTIME,
            spent.target_date,
            moment,
            status=EpiasJobStatus.FAILED,
            retry_until=moment + 6 * HOUR,
            attempts=3,
        )
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    reconnected = attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR)
    collected(
        EpiasCollectionJob.objects.filter(connection=linked, connection_revision=2).exclude(
            target_date__in=(hole.target_date, spent.target_date)
        ),
        NOW + 2 * HOUR,
    )
    EpiasCollectionJob.objects.filter(connection=linked, connection_revision=2).update(
        status=EpiasJobStatus.FAILED
    )
    reconnected.refresh_from_db()

    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    repairs = EpiasCollectionJob.objects.filter(pk__in=repair_jobs(reconnected, NEXT_NIGHT))
    assert set(repairs.values_list("target_date", flat=True)) == {hole.target_date}


def configuration_of_plant(plant: Any) -> Any:
    plant.refresh_from_db()
    return plant.current_configuration


def test_uncollected_initial_slots_follow_the_limits_of_the_initial_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.scheduler import enqueue_initial_backfill

    _, plant, linked = connected(monkeypatch)
    configuration = configuration_of_plant(plant)
    slot = max(linked.updated_at, configuration.created_at)
    assert enqueue_initial_backfill(linked, slot - HOUR) == []
    EpiasCollectionJob.objects.all().delete()
    missing = enqueue_initial_backfill(linked, slot)
    jobs = EpiasCollectionJob.objects.filter(pk__in=missing)
    assert jobs.filter(source_kind="realtime_generation").count() == 90
    assert not jobs.filter(source_kind="settlement_injection").exists()


# M11 · The customer's source status across a same-meter reconnect.


@pytest.mark.parametrize("yesterday_failed", [True, False])
def test_the_source_status_follows_yesterdays_job_across_a_same_meter_reconnect(
    monkeypatch: pytest.MonkeyPatch, yesterday_failed: bool
) -> None:
    system, plant, linked = connected(monkeypatch)
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production-source/"
    )

    def failed() -> bool:
        response = client.get(url)
        assert response.status_code == 200, response.content
        return bool(response.json()["update_failed"])

    batch = EpiasCollectionJob.objects.filter(connection=linked).order_by("-target_date")
    yesterday = batch[0]
    assert yesterday.target_date == market_day(NOW) - DAY
    collected(batch[1:], NOW)
    if yesterday_failed:
        EpiasCollectionJob.objects.filter(pk=yesterday.pk).update(status=EpiasJobStatus.FAILED)
    else:
        collected([yesterday], NOW)
    assert failed() is yesterday_failed
    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR)
    retry = EpiasCollectionJob.objects.filter(
        connection=linked, connection_revision=2, target_date=yesterday.target_date
    )
    assert failed() is False
    if not yesterday_failed:
        assert not retry.exists()
        return
    retry.update(status=EpiasJobStatus.FAILED)
    assert failed() is True
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    from pyracast.metering.models import MeterRequirement
    from tests.support.job_states import complete_meter_requirements

    daily = list(
        EpiasCollectionJob.objects.filter(
            pk__in=enqueue_due_epias_jobs(now=NEXT_NIGHT), target_date=market_day(NEXT_NIGHT) - DAY
        )
    )
    daily_req_ids = [job.requirement_id for job in daily if job.requirement_id]
    remaining_fg = list(
        MeterRequirement.objects.filter(status="pending", background=False)
        .exclude(pk__in=daily_req_ids)
        .order_by("available_at", "pk")
    )
    complete_meter_requirements(
        MeterRequirement.objects.filter(pk__in=daily_req_ids, status="pending"),
        now=NEXT_NIGHT,
        extra_live_due=lambda *_: False,
        competing=[(METER, req.pk) for req in remaining_fg],
        expect_next=(METER, remaining_fg[0].pk) if remaining_fg else None,
    )
    collected(daily, NEXT_NIGHT)
    assert failed() is False


# M4 · A new configuration during a disconnect queues its whole range once.


def test_a_new_configuration_during_a_disconnect_is_collected_whole_and_once(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = capacity_site
    plant, admin = site.plant, site.system.admin
    linked = attach(monkeypatch, plant, admin, MORNING - 2 * DAY)
    collected(EpiasCollectionJob.objects.filter(connection=linked), MORNING - DAY)
    detach(monkeypatch, plant, admin, MORNING - HOUR)
    previous = configuration_of_plant(site.plant)
    response = site.client.put(
        site.plant_url,
        {
            "name": plant.name,
            "production_start": (previous.production_start - DAY).isoformat(),
            "expected_revision": plant.parameters_revision,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content
    configuration = configuration_of_plant(site.plant)
    assert configuration.pk != previous.pk
    reconnected = attach(monkeypatch, plant, admin, MORNING)

    queued = EpiasCollectionJob.objects.filter(configuration=configuration)
    slot = max(reconnected.updated_at, configuration.created_at)
    assert queued.filter(source_kind=REALTIME).count() == 90
    assert set(queued.values_list("scheduled_for", flat=True)) == {slot}
    identifiers = set(queued.values_list("pk", flat=True))
    enqueue_due_epias_jobs(now=MORNING + HOUR)
    enqueue_due_epias_jobs(now=MORNING + HOUR)
    assert set(queued.filter(scheduled_for=slot).values_list("pk", flat=True)) == identifiers
    assert starts(reconnected) == [(1, 1), (2, 1)]


# M2 · A different meter starts a new period, with everything a new period means.


def test_a_replaced_settlement_id_collects_the_whole_range_and_repairs_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, linked, months = settlement_connection(monkeypatch)
    plant = linked.plant
    realtime = EpiasCollectionJob.objects.filter(
        connection=linked, connection_revision=2, source_kind=REALTIME
    ).order_by("-target_date")
    spent = realtime[30]
    for night in (1, 2, 3):
        moment = NEXT_NIGHT - night * DAY
        job_for(
            linked,
            configuration_of_plant(plant),
            REALTIME,
            spent.target_date,
            moment,
            status=EpiasJobStatus.FAILED,
            retry_until=moment + 6 * HOUR,
            attempts=3,
        )
    EpiasSnapshot.objects.filter(job__target_date=spent.target_date).delete()
    assert spent.requirement
    from pyracast.metering.models import MeterPeriod

    MeterPeriod.objects.filter(pk=spent.requirement.period_id).update(
        coverage_state="unknown", latest_checked_at=None, latest_complete_at=None
    )
    replaced = attach(monkeypatch, plant, system.admin, NOW + 3 * HOUR, Meter(settlement=29))

    queued = EpiasCollectionJob.objects.filter(connection=linked, connection_revision=3)
    assert queued.filter(source_kind=REALTIME).count() == 90
    assert queued.filter(source_kind=SETTLEMENT).count() == len(months)
    queued.update(status=EpiasJobStatus.FAILED)
    from pyracast.metering.models import MeterRequirement
    from tests.support.job_states import fail_meter_requirements

    fail_meter_requirements(
        MeterRequirement.objects.filter(epiascollectionjob__in=queued, status="pending"),
        now=NOW + 3 * HOUR,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    monkeypatch.setattr(timezone, "now", lambda: NEXT_NIGHT)
    repairs = EpiasCollectionJob.objects.filter(pk__in=repair_jobs(replaced, NEXT_NIGHT))
    assert spent.target_date in set(repairs.values_list("target_date", flat=True))


# M13 · A restart in the gap keeps the meter.


# M5 · Settlement evidence counts inside the meter period it was collected in.


def settlement_evidence(plant: Any, at_moment: datetime) -> tuple[CalibrationRun, EpiasSnapshot]:
    linked = EpiasConnection.objects.get(plant=plant)
    configuration = configuration_of_plant(plant)
    job = job_for(
        linked,
        configuration,
        SETTLEMENT,
        SNAPSHOT_DAY,
        at_moment,
        status=EpiasJobStatus.SUCCEEDED,
        period_end_day=SNAPSHOT_DAY,
    )
    EpiasCollectionJob.objects.filter(pk=job.pk).update(created_at=at_moment)
    snapshot = snapshot_of(job, SNAPSHOT_DAY, at_moment, readings=hourly_readings(["26"] * 24))
    run = CalibrationRun(
        plant=plant, configuration=configuration, production_snapshot_ids=[snapshot.pk]
    )
    return run, snapshot


def without_settlement_jobs(plant: Any) -> None:
    linked = EpiasConnection.objects.get(plant=plant)
    EpiasCollectionJob.objects.filter(
        connection=linked, connection_revision=linked.revision, source_kind=SETTLEMENT
    ).delete()


def test_settlement_evidence_carries_across_a_same_meter_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    attach(monkeypatch, plant, system.admin, NOW - 3 * HOUR, Meter(settlement=17))
    run, _ = settlement_evidence(plant, NOW - 170 * MINUTE)
    detach(monkeypatch, plant, system.admin, NOW - 2 * HOUR)
    attach(monkeypatch, plant, system.admin, NOW - HOUR, Meter(settlement=17))
    without_settlement_jobs(plant)

    assert production_identity_at(run, NOW)
    assert production_identity_current(run)


def test_settlement_evidence_of_an_earlier_code_run_of_the_same_id_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    admin = system.admin
    attach(monkeypatch, plant, admin, NOW - 4 * HOUR, Meter(settlement=17))
    first, _ = settlement_evidence(plant, NOW - 230 * MINUTE)
    # Renumbering settlement id under the same code keeps the code run and calibration evidence.
    attach(monkeypatch, plant, admin, NOW - 3 * HOUR, Meter(settlement=29))
    assert production_identity_current(first)
    # Switching to another code and back starts a new code run and invalidates earlier evidence.
    attach(monkeypatch, plant, admin, NOW - 150 * MINUTE, Meter(code=OTHER_CODE, settlement=29))
    replaced, _ = settlement_evidence(plant, NOW - 140 * MINUTE)
    attach(monkeypatch, plant, admin, NOW - 2 * HOUR, Meter(settlement=17))
    third, _ = settlement_evidence(plant, NOW - 110 * MINUTE)
    assert not production_identity_at(first, NOW - 100 * MINUTE)
    detach(monkeypatch, plant, admin, NOW - 90 * MINUTE)
    attach(monkeypatch, plant, admin, NOW - HOUR, Meter(settlement=17))
    without_settlement_jobs(plant)

    linked = EpiasConnection.objects.get(plant=plant)
    assert starts(linked)[-1] == (5, 4)
    assert not production_identity_at(first, NOW)
    assert not production_identity_at(replaced, NOW)
    assert production_identity_at(third, NOW)
    assert not production_identity_current(first)
    assert production_identity_current(third)


def test_a_later_activation_without_its_row_takes_the_evidence_out_of_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    attach(monkeypatch, plant, system.admin, NOW - 3 * HOUR, Meter(settlement=17))
    run, _ = settlement_evidence(plant, NOW - 170 * MINUTE)
    linked = EpiasConnection.objects.get(plant=plant)
    EpiasConnection.objects.filter(pk=linked.pk).update(revision=2, provider_plant_id=8)
    linked.refresh_from_db()
    activated = NOW - HOUR
    job = job_for(linked, configuration_of_plant(plant), REALTIME, SNAPSHOT_DAY, activated)
    EpiasCollectionJob.objects.filter(pk=job.pk).update(created_at=activated)

    assert production_identity_at(run, activated - MINUTE)
    assert not production_identity_at(run, NOW)
    assert not production_identity_current(run)


def replacement_meter(monkeypatch: pytest.MonkeyPatch) -> tuple[System, Plant, EpiasConnection]:
    """A plant whose real-time meter was replaced under the same code; the settlement id stays."""
    system, plant = make_plant(monkeypatch)
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=2,
        settlement_plant_id=77,
        eic=CODE,
        name="Plant",
        connected_by=system.member,
    )
    record_identity(monkeypatch, connection, NOW - 80 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    return system, plant, connection


def replace_meter(monkeypatch: pytest.MonkeyPatch, connection: EpiasConnection) -> None:
    connection.provider_plant_id = 3
    connection.revision += 1
    record_identity(monkeypatch, connection, NOW - 10 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: NOW)


NEW_METER = {"id": 3, "eic": CODE, "name": "Plant"}
TRAINING_DAYS = [date(2026, 9, 1) + offset * DAY for offset in range(7)]


def test_calibration_after_a_replacement_trains_and_issues_on_the_new_meter_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, connection = replacement_meter(monkeypatch)
    system = with_provider_site(system)
    configuration = plant.current_configuration
    assert configuration is not None
    for day in TRAINING_DAYS:
        actual_snapshot_for(system, day)
        settlement(connection, configuration, day)
    latest = date(2026, 11, 8)
    settlement(connection, configuration, latest)
    replace_meter(monkeypatch, connection)
    pinned = [
        settlement(connection, configuration, day, source_kind=REALTIME, identity=NEW_METER)
        for day in TRAINING_DAYS[:5]
    ]
    pinned += [settlement(connection, configuration, day) for day in TRAINING_DAYS[5:]]
    settlement(
        connection, configuration, latest, source_kind=REALTIME, identity=NEW_METER, hours=range(0)
    )

    run = prepare_calibration(plant.pk)
    assert run is not None
    assert (run.window_start, run.window_end) == (TRAINING_DAYS[0], TRAINING_DAYS[-1])
    assert sorted(run.production_snapshot_ids) == sorted(snapshot.pk for snapshot in pinned)
    assert training.run_calibration(run.pk, NOW)
    run.refresh_from_db()
    assert run.status == "ready"
    assert run.result["provisional_production"] is True
    assert run.result["production_sources"] == [REALTIME, "settlement_injection"]
    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.filter(plant=plant).count() == 1

    record_activation(None, plant, configuration, run)
    issued = prepare_forecast_issuances(
        snapshot_for(system, NOW.date() + DAY, collected_at=NOW + HOUR)
    )
    assert issued
    assert run.factor is not None
    assert {(row.calibration_id, row.factor) for row in issued} == {(run.pk, float(run.factor))}


def test_a_run_on_the_earlier_meter_period_does_not_hold_back_its_recollected_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, connection = replacement_meter(monkeypatch)
    system = with_provider_site(system)
    configuration = plant.current_configuration
    assert configuration is not None
    for day in TRAINING_DAYS:
        actual_snapshot_for(system, day)
        settlement(connection, configuration, day)
    earlier = prepare_calibration(plant.pk)
    assert earlier is not None
    assert training.run_calibration(earlier.pk, NOW)
    assert CalibrationRun.objects.get(pk=earlier.pk).status == CalibrationStatus.READY
    # Under Ruling 1, renumbering realtime id under the same code keeps `earlier` current;
    # a code switch and return starts a new code run so recollected data trains a replacement.
    replace_meter(monkeypatch, connection)
    assert production_identity_current(CalibrationRun.objects.get(pk=earlier.pk))
    connection.eic = OTHER_CODE
    connection.revision += 1
    record_identity(monkeypatch, connection, NOW - 9 * DAY)
    connection.eic = CODE
    connection.revision += 1
    record_identity(monkeypatch, connection, NOW - 8 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    recollected = [settlement(connection, configuration, day, minute=1) for day in TRAINING_DAYS]

    replacement = prepare_calibration(plant.pk)
    assert replacement is not None
    assert replacement.input_sha256 == CalibrationRun.objects.get(pk=earlier.pk).input_sha256
    assert sorted(replacement.production_snapshot_ids) == [row.pk for row in recollected]
    assert training.run_calibration(replacement.pk, NOW)
    assert prepare_calibration(plant.pk) is None
    assert CalibrationRun.objects.filter(plant=plant).count() == 2


# M6 · Weather history counts the meter period's complete days.


def weather_site(plant: Any, today: date) -> HistorySite:
    configuration = configuration_of_plant(plant)
    return HistorySite(
        1,
        rounded_point(40, 29),
        TIMEZONE,
        1,
        None,
        configuration.pk,
        today - 60 * DAY,
        today,
        configuration.measurement_basis,
    )


def test_weather_history_counts_the_complete_days_of_the_meter_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    admin = system.admin
    linked = attach(monkeypatch, plant, admin, NOW - 3 * HOUR, Meter(settlement=17))
    EpiasCollectionJob.objects.filter(connection=linked).delete()
    detach(monkeypatch, plant, admin, NOW - 2 * HOUR)
    attach(monkeypatch, plant, admin, NOW - HOUR, Meter(settlement=17))
    EpiasCollectionJob.objects.filter(connection=linked).delete()
    linked.refresh_from_db()
    configuration = configuration_of_plant(plant)
    from pyracast.metering.models import MeterRequirement
    from tests.support.job_states import fail_meter_requirements
    from tests.support.meter_acquisition import bind_projection

    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=NOW - HOUR,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    today = market_day(NOW)
    day = {name: today - offset * DAY for offset, name in enumerate("abcdefghijklmn", start=30)}

    def made(kind: str, first: date, revision: int, status: str, last: date | None = None) -> Any:
        return job_for(
            linked,
            configuration,
            kind,
            first,
            NOW - 3 * HOUR,
            revision=revision,
            status=status,
            period_end_day=last,
            provider={
                "id": 17 if kind == SETTLEMENT else 7,
                "eic": CODE,
                "name": "Plant",
                "short_name": "",
            },
        )

    old = made(REALTIME, day["a"], 1, EpiasJobStatus.SUCCEEDED)
    snapshot_of(old, day["a"], NOW)
    mixed = made(SETTLEMENT, day["c"], 1, EpiasJobStatus.AWAITING_PUBLICATION, day["b"])
    snapshot_of(mixed, day["c"], NOW)
    snapshot_of(mixed, day["b"], NOW, complete=False)
    made(SETTLEMENT, day["c"], 2, EpiasJobStatus.FAILED, day["b"])
    current_mixed = made(SETTLEMENT, day["e"], 2, EpiasJobStatus.AWAITING_PUBLICATION, day["d"])
    snapshot_of(current_mixed, day["e"], NOW)
    snapshot_of(current_mixed, day["d"], NOW, complete=False)
    succeeded = made(REALTIME, day["f"], 2, EpiasJobStatus.SUCCEEDED)
    snapshot_of(succeeded, day["f"], NOW)
    made(REALTIME, day["g"], 1, EpiasJobStatus.SUPERSEDED)
    incomplete = made(REALTIME, day["h"], 1, EpiasJobStatus.FAILED)
    snapshot_of(incomplete, day["h"], NOW, complete=False)
    bind_projection(made(REALTIME, day["i"], 2, EpiasJobStatus.PENDING), answered=True)
    bind_projection(made(REALTIME, day["j"], 2, EpiasJobStatus.RUNNING), answered=True)
    site = weather_site(plant, today)

    expected = meter_evidence(plant, site, NOW).expected
    assert {name for name, value in day.items() if value in expected} == {
        "a",
        "c",
        "e",
        "f",
        "i",
        "j",
    }
    attach(monkeypatch, plant, admin, NOW, Meter(realtime=8, settlement=17))
    EpiasCollectionJob.objects.filter(connection=linked, connection_revision=3).delete()
    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=NOW,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    assert meter_evidence(plant, site, NOW).expected == frozenset()


HELD_DAY = NOW.date() - 6 * DAY


def local_readings(day: date, hours: range, stops: Collection[int]) -> list[dict[str, Any]]:
    """Hourly readings of the plant's local day; 55 MWh an hour, none in a stop."""
    start, _ = local_day_bounds(day, "Europe/Istanbul")
    return [
        {
            "period_start": (start + hour * HOUR).isoformat(),
            "period_end": (start + (hour + 1) * HOUR).isoformat(),
            "total_mwh": "0" if hour in stops else "55",
        }
        for hour in hours
    ]


def measured_whole(
    linked: EpiasConnection, days: list[date], at: datetime, stops: Collection[int] = ()
) -> None:
    """The realtime job of each day, the activation's own or a new one, succeeds with every
    hour of the day measured."""
    from pyracast.metering.market_priority import due_requirements
    from tests.support.job_states import complete_meter_requirements

    linked.refresh_from_db()
    configuration = configuration_of_plant(linked.plant)
    jobs: list[EpiasCollectionJob] = []
    for day in days:
        job = EpiasCollectionJob.objects.filter(
            connection=linked,
            connection_revision=linked.revision,
            source_kind=REALTIME,
            target_date=day,
        ).first() or job_for(linked, configuration, REALTIME, day, at)
        snapshot_of(job, day, at, readings=local_readings(day, range(24), stops))
        EpiasCollectionJob.objects.filter(pk=job.pk).update(status=EpiasJobStatus.SUCCEEDED)
        jobs.append(job)
    pending_reqs = [
        job.requirement
        for job in jobs
        if job.requirement is not None and job.requirement.status == "pending"
    ]
    if pending_reqs:
        pending_ids = [req.pk for req in pending_reqs]
        remaining_fg = list(
            due_requirements(at)
            .filter(background=False)
            .exclude(pk__in=pending_ids)
            .order_by("available_at", "pk")
        )
        complete_meter_requirements(
            pending_reqs,
            now=at,
            extra_live_due=lambda *_: False,
            competing=[(METER, item.pk) for item in remaining_fg],
            expect_next=(METER, remaining_fg[0].pk) if remaining_fg else None,
        )


def test_a_day_missed_in_a_reconnect_gap_is_collected_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW - 20 * DAY)
    collected(EpiasCollectionJob.objects.filter(connection=linked), NOW - 19 * DAY)
    detach(monkeypatch, plant, system.admin, NOW - 12 * DAY)
    from pyracast.metering.models import MeterCollection, MeterRequirement
    from pyracast.metering.requirements import schedule_night
    from tests.support.job_states import complete_meter_requirements, fail_meter_requirements

    feed_id = MeterCollection.objects.get().pk
    pre_gap_night = NEXT_NIGHT - 7 * DAY
    assert schedule_night(feed_id, pre_gap_night)
    complete_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=pre_gap_night + MINUTE,
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    gap_night = NEXT_NIGHT - 6 * DAY
    assert schedule_night(feed_id, gap_night)
    gap_close = gap_night + 6 * HOUR
    assert gap_close < NOW - 5 * DAY
    fail_meter_requirements(
        MeterRequirement.objects.filter(status="pending"),
        now=gap_close,
        mode="unsent_expiry",
        extra_live_due=lambda *_: False,
        competing=(),
        expect_next=None,
    )
    attach(monkeypatch, plant, system.admin, NOW - 5 * DAY)
    linked.refresh_from_db()
    repair_night = NEXT_NIGHT - DAY
    enqueue_due_epias_jobs(now=repair_night)
    missed = EpiasCollectionJob.objects.get(
        connection=linked, connection_revision=2, source_kind=REALTIME, target_date=HELD_DAY
    )
    assert missed.requirement_id is not None
    neighbours = [HELD_DAY + offset * DAY for offset in (-2, -1, 1, 2, 3, 4, 5)]
    measured_whole(linked, neighbours, repair_night + MINUTE)
    measured_whole(linked, [HELD_DAY], repair_night + 3 * MINUTE)
    missed.refresh_from_db()
    assert missed.status == EpiasJobStatus.SUCCEEDED


@pytest.mark.parametrize("later", ["replacement", "disconnect"])
def test_later_meter_decisions_leave_earlier_measurements_intact(
    monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    from pyracast.plants.measurements import select_measurements

    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    config = configuration_of_plant(linked.plant)
    start, end = local_day_bounds(SNAPSHOT_DAY, config.timezone)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind=REALTIME, target_date=SNAPSHOT_DAY
    )
    reading = snapshot_of(job, SNAPSHOT_DAY, NOW, readings=hourly_readings(["2"]))
    before = select_measurements(config, start, end, NOW)
    assert before[1] == [reading.pk]
    assert before[0][0].energy_mwh == 2
    if later == "replacement":
        attach(monkeypatch, plant, system.admin, NOW + HOUR, Meter(12))
    else:
        detach(monkeypatch, plant, system.admin, NOW + HOUR)
    assert select_measurements(config, start, end, NOW) == before
    assert select_measurements(config, start, end, NOW + HOUR) == ([], [])


@pytest.mark.parametrize(("ending", "learns"), [("held", True), ("bin", True), ("removed", False)])
def test_a_forecast_learns_from_stored_hours_while_a_cut_connection_holds_its_code(
    monkeypatch: pytest.MonkeyPatch, ending: str, learns: bool
) -> None:
    from pyracast.accounts.authorization import ActedBy, Platform
    from pyracast.plants.events import DisconnectCause
    from pyracast.plants.measurements import (
        meter_configurations_at,
        pre_exclusion_meter_evidence,
        select_measurements,
        select_plant_meter,
    )
    from tests.support.meter_periods import release

    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    config = configuration_of_plant(linked.plant)
    start, end = local_day_bounds(SNAPSHOT_DAY, config.timezone)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind=REALTIME, target_date=SNAPSHOT_DAY
    )
    reading = snapshot_of(job, SNAPSHOT_DAY, NOW, readings=hourly_readings(["2"]))
    cut = NOW + HOUR
    if ending == "held":
        detach(monkeypatch, plant, system.admin, cut)
    elif ending == "removed":
        release(monkeypatch, plant, system.admin, cut)
    else:
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda: cut)
            linked.disable(
                by=ActedBy.of(Platform(system.admin)),
                cause=DisconnectCause.BIN,
                require_reconnect=True,
            )

    rows, _ = select_plant_meter(plant, start, end, cut)
    evidence = pre_exclusion_meter_evidence(meter_configurations_at(plant, cut), start, end, cut)

    assert [row.energy_mwh for row in rows] == ([2] if learns else [])
    assert evidence.snapshot_ids | evidence.unpublished_ids == ({reading.pk} if learns else set())
    assert select_measurements(config, start, end, cut) == ([], [])


def test_a_past_forecast_reads_the_meter_as_held_or_removed_at_its_own_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.measurements import meter_configurations_at, pre_exclusion_meter_evidence
    from tests.support.meter_periods import remove

    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW, Meter(11, 21))
    start, end = local_day_bounds(SNAPSHOT_DAY, configuration_of_plant(linked.plant).timezone)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind=REALTIME, target_date=SNAPSHOT_DAY
    )
    reading = snapshot_of(job, SNAPSHOT_DAY, NOW, readings=hourly_readings(["2"]))
    held, removed = NOW + 2 * HOUR, NOW + 4 * HOUR

    def learned(cutoff: datetime) -> set[int]:
        evidence = pre_exclusion_meter_evidence(
            meter_configurations_at(plant, cutoff), start, end, cutoff
        )
        return evidence.snapshot_ids | evidence.unpublished_ids

    detach(monkeypatch, plant, system.admin, NOW + HOUR)
    remove(monkeypatch, plant, system.admin, NOW + 3 * HOUR)
    assert (learned(held), learned(removed)) == ({reading.pk}, set())

    attach(monkeypatch, plant, system.admin, NOW + 5 * HOUR, Meter(12, 22, OTHER_CODE))
    assert (learned(held), learned(removed)) == ({reading.pk}, set())


def test_a_snapshot_cannot_borrow_another_jobs_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants.measurements import select_measurements

    _, _, linked = connected(monkeypatch)
    config = configuration_of_plant(linked.plant)
    start, end = local_day_bounds(SNAPSHOT_DAY, config.timezone)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind=REALTIME, target_date=SNAPSHOT_DAY
    )
    snapshot_of(job, SNAPSHOT_DAY, NOW, readings=hourly_readings(["2"]))
    EpiasCollectionJob.objects.filter(pk=job.pk).update(
        provider_plant=job.provider_plant | {"id": 99}
    )
    assert select_measurements(config, start, end, NOW) == ([], [])


def test_legacy_unknown_settlement_reads_only_positive_whole_provider_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import meter_identity_at
    from pyracast.plants.measurements import select_measurements

    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW, Meter(11))
    config = configuration_of_plant(linked.plant)
    revision = EpiasConnectionRevision.objects.get(connection=linked)
    # Final-schema triggers forbid inserting legacy unknown evidence; stage that one legacy shape.
    with legacy_staging(EVIDENCE_INSERT_GUARD):
        EpiasMeterEvidence.objects.filter(connection=linked).delete()
        EpiasMeterEvidence.objects.create(
            connection=linked,
            connection_revision=revision,
            entry_kind="opening",
            source="migration_seed",
            outcome="unknown",
            observed_at=NOW,
            effective_at=NOW,
            known_at=NOW,
        )

    cutoff = NOW + HOUR / 2
    earlier = meter_identity_at(plant.pk, effective_at=cutoff, known_at=cutoff)
    assert earlier is not None
    assert earlier.settlement_id is None
    assert earlier.legacy_unknown

    accepted: list[tuple[date, EpiasSnapshot]] = []
    for offset, provider_id in ((0, 21), (1, 1), (2, 22)):
        day = SNAPSHOT_DAY - offset * DAY
        provider: dict[str, object] = {
            "id": provider_id,
            "eic": CODE,
            "name": "Solar plant",
            "short_name": "",
        }
        job = job_for(
            linked, config, SETTLEMENT, day, NOW, status=EpiasJobStatus.SUCCEEDED, provider=provider
        )
        snap = snapshot_of(job, day, NOW, readings=hourly_readings(["4"] * 24, day))
        day_start, day_end = local_day_bounds(day, config.timezone)
        rows, ids = select_measurements(config, day_start, day_end, cutoff)
        assert ids == [snap.pk], provider_id
        assert len(rows) == 24
        assert all(row.source == SETTLEMENT and row.energy_mwh == 4 for row in rows)
        accepted.append((day, snap))

    excluded: tuple[dict[str, object], ...] = (
        {"eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": None, "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": True, "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": "21", "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": 0, "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": -5, "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": 21.5, "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": [21], "eic": CODE, "name": "Solar plant", "short_name": ""},
        {"id": {"value": 21}, "eic": CODE, "name": "Solar plant", "short_name": ""},
    )
    for offset, bad_provider in enumerate(excluded, start=3):
        day = SNAPSHOT_DAY - offset * DAY
        job = job_for(
            linked,
            config,
            SETTLEMENT,
            day,
            NOW,
            status=EpiasJobStatus.SUCCEEDED,
            provider=bad_provider,
        )
        snapshot_of(job, day, NOW, readings=hourly_readings(["4"] * 24, day))
        day_start, day_end = local_day_bounds(day, config.timezone)
        assert select_measurements(config, day_start, day_end, cutoff) == ([], []), bad_provider

    stamp = NOW + 2 * HOUR
    EpiasMeterEvidence.objects.create(
        connection=linked,
        connection_revision=revision,
        entry_kind="update",
        source="scheduled_settlement",
        outcome="established",
        settlement_plant_id=21,
        observed_at=stamp,
        effective_at=stamp,
        known_at=stamp,
    )
    later = meter_identity_at(plant.pk, effective_at=stamp, known_at=stamp)
    assert later is not None
    assert not later.legacy_unknown
    assert later.settlement_id == 21
    established_day, established_snap = accepted[0]
    other_day, _ = accepted[2]
    assert select_measurements(config, *local_day_bounds(established_day, config.timezone), stamp)[
        1
    ] == [established_snap.pk]
    assert select_measurements(config, *local_day_bounds(other_day, config.timezone), stamp) == (
        [],
        [],
    )


@pytest.mark.parametrize("hour", [0, 12])
def test_a_realtime_replacement_does_not_inherit_the_settlement_meter(
    capacity_site: CapacitySite, monkeypatch: pytest.MonkeyPatch, hour: int
) -> None:
    site = capacity_site
    plant, operator = site.plant, site.system.admin
    attach(monkeypatch, plant, operator, MORNING - 30 * DAY, Meter(11, 21))
    day = MORNING.date() - 10 * DAY
    when = local_day_bounds(day, configuration_of_plant(site.plant).timezone)[0] + hour * HOUR
    linked = attach(monkeypatch, plant, operator, when, Meter(12))
    assert starts(linked) == [(1, 1), (2, 2)]
    assert revision_rows(linked).get(revision=2).code_run_start == 1
    assert linked.settlement_plant_id is None
    assert not EpiasCollectionJob.objects.filter(
        connection=linked, connection_revision=2, source_kind=SETTLEMENT
    ).exists()


@pytest.mark.parametrize("when", ["before", "between"])
def test_history_keeps_expected_delivery_through_the_publication_commit(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    from pyracast.metering.models import MeterRequirement
    from tests.support.concurrency import committed_elsewhere
    from tests.support.meter_acquisition import bind_projection

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW - HOUR)
    EpiasCollectionJob.objects.filter(connection=link).delete()
    MeterRequirement.objects.filter(period__collection__metersubscription__connection=link).delete()
    job = job_for(link, configuration_of_plant(plant), REALTIME, HELD_DAY, NOW, status="running")
    bind_projection(job, answered=True)
    site = weather_site(plant, NOW.date())
    published_once = False

    def publish() -> None:
        snapshot_of(job, HELD_DAY, NOW, readings=local_readings(HELD_DAY, range(24), ()))
        EpiasCollectionJob.objects.filter(pk=job.pk).update(
            status="succeeded", lease_token=None, lease_expires_at=None
        )

    def between_reads(execute: Any, sql: str, *args: Any) -> Any:
        nonlocal published_once
        result = execute(sql, *args)
        if (
            not published_once
            and sql.startswith("SELECT")
            and (
                'FROM "metering_epiassnapshot"' in sql
                or 'FROM "metering_epiascollectionjob"' in sql
            )
        ):
            published_once = True
            committed_elsewhere(publish)
        return result

    with transaction.atomic(), connection.execute_wrapper(between_reads):
        if when == "before":
            committed_elsewhere(publish)
            published_once = True
        expected = meter_evidence(plant, site, NOW).expected
    assert published_once
    assert expected == {HELD_DAY}


def test_a_shared_reading_that_ends_between_the_two_delivery_reads_stays_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import MeterRequirement
    from pyracast.metering.subscriptions import expected_meter_delivery_days
    from tests.support.concurrency import committed_elsewhere
    from tests.support.job_states import seed_completed_meter_history
    from tests.support.meter_acquisition import bind_projection

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW - HOUR)
    EpiasCollectionJob.objects.filter(connection=link).delete()
    MeterRequirement.objects.filter(period__collection__metersubscription__connection=link).delete()
    config = configuration_of_plant(plant)
    shared = bind_projection(job_for(link, config, REALTIME, HELD_DAY, NOW))
    ended = False

    def end_after_the_first_read(execute: Any, sql: str, *args: Any) -> Any:
        nonlocal ended
        result = execute(sql, *args)
        if not ended and (
            'FROM "metering_meterrequirement"' in sql or 'FROM "metering_epiascollectionjob"' in sql
        ):
            ended = True
            committed_elsewhere(lambda: seed_completed_meter_history([shared], now=NOW))
        return result

    with connection.execute_wrapper(end_after_the_first_read):
        owed = expected_meter_delivery_days(link, config, HELD_DAY, HELD_DAY, NOW)
    assert ended
    assert owed == {HELD_DAY}


def test_expected_days_and_measured_hours_follow_distinct_delivery_states(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.models import MeterRequirement
    from pyracast.plants.measurements import select_plant_meter
    from tests.support.meter_acquisition import bind_projection

    system, plant = unconnected(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW - HOUR, Meter(settlement=17))
    EpiasCollectionJob.objects.filter(connection=link).delete()
    MeterRequirement.objects.filter(period__collection__metersubscription__connection=link).delete()
    config = configuration_of_plant(plant)
    site = weather_site(plant, NOW.date())
    start, end = local_day_bounds(HELD_DAY, config.timezone)
    for i, status in enumerate(("pending", "running")):
        job = job_for(link, config, REALTIME, HELD_DAY, NOW - (i + 1) * MINUTE, status=status)
        bind_projection(job, answered=True)
        assert meter_evidence(plant, site, NOW).expected == {HELD_DAY}
        assert select_plant_meter(plant, start, end, NOW) == ([], 0)
        EpiasCollectionJob.objects.filter(pk=job.pk).update(
            status="failed", lease_token=None, lease_expires_at=None
        )

    def answer(minutes: int, count: int) -> None:
        at = NOW - minutes * MINUTE
        job = job_for(
            link,
            config,
            SETTLEMENT,
            HELD_DAY.replace(day=1),
            at,
            status="awaiting_publication",
            period_end_day=HELD_DAY,
        )
        snapshot_of(
            job,
            HELD_DAY,
            at,
            complete=count == 24,
            readings=local_readings(HELD_DAY, range(count), {0}),
        )

    answer(3, 1)
    assert not meter_evidence(plant, site, NOW).expected
    rows, _ = select_plant_meter(plant, start, end, NOW)
    assert [(r.starts_at, r.energy_mwh) for r in rows] == [(start, 0)]
    answer(2, 24)
    answer(1, 1)
    answer(0, 0)
    assert meter_evidence(plant, site, NOW).expected == {HELD_DAY}
    rows, _ = select_plant_meter(plant, start, end, NOW)
    assert [r.energy_mwh for r in rows] == [0] + [55] * 23


def test_a_morning_only_reread_keeps_the_afternoon_already_measured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.measurements import select_plant_meter

    system, plant = unconnected(monkeypatch)
    linked = attach(monkeypatch, plant, system.admin, NOW - 20 * DAY)
    configuration = configuration_of_plant(plant)
    for hours, moment, status in (
        (range(24), NOW - 5 * DAY, "succeeded"),
        (range(14), NOW - HOUR, "failed"),
    ):
        job = job_for(linked, configuration, REALTIME, HELD_DAY, moment, status=status, attempts=1)
        snapshot_of(
            job,
            HELD_DAY,
            moment,
            complete=len(hours) == 24,
            readings=local_readings(HELD_DAY, hours, {11, 15}),
        )
    rows, _ = select_plant_meter(plant, *local_day_bounds(HELD_DAY, "Europe/Istanbul"), NOW)
    assert [hour for hour, row in enumerate(rows) if row.energy_mwh == 0] == [11, 15]
    assert len(rows) == 24
