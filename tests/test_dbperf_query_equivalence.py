from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.db import connection as database
from django.db import transaction
from django.db.models import Q

from pyracast.epias import OfficialKgupDay, OfficialKgupHour, kgup_day_bounds
from pyracast.local_time import local_day_bounds
from pyracast.metering.collection_models import (
    CheckReason,
    CollectionState,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
)
from pyracast.metering.jobs import ProjectionPriority
from pyracast.metering.meter_periods import meter_period_start
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
    MeterWithdrawal,
    OfficialResource,
    OfficialScheduleJob,
)
from pyracast.metering.official_acquisition import Scope, demand
from pyracast.metering.official_publication_runtime import run_official_publication
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    _requeue_outdated_days,
    enqueue_official_schedule_jobs,
)
from pyracast.metering.official_schedules import (
    OfficialScheduleUnitInput,
    configure_official_schedule,
    official_schedule_hours,
)
from pyracast.method_forecasts.assemble import canonical_json
from pyracast.method_forecasts.projection_priority import projection_priorities
from pyracast.method_forecasts.refresh import CLOCK_KEY
from pyracast.method_forecasts.refresh_reads import (
    MARKET_READINGS_KEPT_CURRENT,
    _digest,
    _meters,
    meter_states,
)
from pyracast.method_forecasts.retrospective_throttle import (
    READINGS_JUDGED_FIRST,
    _foreground_projection_open,
    _projection_candidates,
)
from pyracast.method_forecasts.weather_history_eligibility import (
    MeterEvidenceWindow,
    _job_days,
)
from pyracast.plants.measurements import (
    SNAPSHOT_PARTITION,
    MeterEvidence,
    current_meter_publications,
    effective_connection_snapshots,
    effective_meter_snapshots,
    published_meter_snapshots,
    rank_meter_snapshots,
    winning_meter_snapshot_rows,
)
from pyracast.plants.models import MeasurementBasis, Plant, PlantConfiguration
from tests.support.domain import NOW
from tests.support.immutable_rows import replace_rows
from tests.support.job_states import seed_completed_meter_history
from tests.support.meter_periods import seed_activation
from tests.support.official_schedule import automatic_mapping, single_page_kgup_day
from tests.support.official_schedule_jobs import MOVED_UNIT, TODAY, UNIT, JobProvider
from tests.support.plant_operations import make_plant
from tests.support.provisional_measurements import acquisition, hourly_readings

pytestmark = pytest.mark.django_db

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)


class _PlanProvider(JobProvider):
    def __init__(
        self,
        units: tuple[OfficialScheduleUnitInput, ...],
        values: dict[int, int],
        retrieved_at: datetime,
    ) -> None:
        super().__init__()
        self.known_units = units
        self.values = values
        self.retrieved_at = retrieved_at

    def first_kgup(
        self,
        organization_id: int,
        uevcb_id: int,
        target_date: date,
        *,
        deadline: float | None = None,
    ) -> OfficialKgupDay:
        start, _ = kgup_day_bounds(target_date)
        hours = tuple(
            OfficialKgupHour(start + idx * HOUR, Decimal(self.values[uevcb_id]))
            for idx in range(24)
        )
        return single_page_kgup_day(
            organization_id, uevcb_id, target_date, self.retrieved_at, hours
        )


def _walk_plan(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk_plan(child)


def _make_publication(
    connection: EpiasConnection,
    *,
    kind: str,
    day: date,
    provider_id: int,
    readings: list[dict[str, object]],
    available_at: datetime,
    complete: bool,
    sha_char: str,
) -> MeterPublication:
    day_start, day_end = local_day_bounds(day, "Europe/Istanbul")
    request = MeterRequest.objects.create(
        request_uuid=uuid4(),
        product=kind,
        market_zone="TR1",
        provider_identifier=provider_id,
        wire_start_day=day,
        wire_end_day=day,
        period_start=day_start,
        period_end=day_end,
        normalization_contract="hour-start-istanbul-v1",
        endpoint="https://example.invalid/meter",
        eic=connection.eic,
        directory_matched_at=available_at,
        directory_edition_ref="ed-1",
        requested_at=available_at,
    )
    digest = sha_char * 64
    edition = MeterEdition.objects.create(
        product=kind,
        market_zone="TR1",
        provider_identifier=provider_id,
        wire_start_day=day,
        wire_end_day=day,
        period_start=day_start,
        period_end=day_end,
        normalization_contract="hour-start-istanbul-v1",
        edition_key=f"content:{digest}",
        content_sha256=digest,
        readings=readings,
        raw_items=[],
        expected_hours=24,
        reported_hours=24,
        period_complete=complete,
        day_completeness={},
        first_acquired_at=available_at,
    )
    receipt = MeterReceipt.objects.create(
        request=request,
        outcome=MeterReceiptOutcome.ADMITTED,
        edition=edition,
        acquired_at=available_at,
        recorded_at=available_at,
    )
    return MeterPublication.objects.create(
        edition=edition,
        receipt=receipt,
        available_at=available_at,
    )


def _withdraw_hours(
    publication: MeterPublication,
    admin: User,
    day: date,
    *,
    first_hour: int,
    last_hour: int,
    effective_at: datetime,
    sha_char: str = "e",
) -> MeterWithdrawal:
    start, _ = local_day_bounds(day, "Europe/Istanbul")
    return MeterWithdrawal.objects.create(
        edition=publication.edition,
        starts_at=start + first_hour * HOUR,
        ends_at=start + last_hour * HOUR,
        notice_reference=f"notice-{publication.pk}-{first_hour}-{last_hour}",
        notice_sha256=sha_char * 64,
        reason="Meter correction",
        effective_at=effective_at,
        recorded_by=admin,
    )


def _connect_plant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    label: str,
    provider_id: int,
    settlement_id: int | None,
    eic: str,
    basis: str = MeasurementBasis.NET_EXPORT,
    is_internal: bool = False,
    with_revision: bool = True,
) -> tuple[User, Plant, PlantConfiguration, EpiasConnection]:
    system, plant = make_plant(monkeypatch, label=label)
    if is_internal:
        plant.region.tenant.is_internal = True
        plant.region.tenant.save(update_fields=("is_internal",))
    configuration = plant.current_configuration
    assert configuration is not None
    if basis != configuration.measurement_basis:
        replace_rows(
            PlantConfiguration.objects.filter(pk=configuration.pk), measurement_basis=basis
        )
        configuration.refresh_from_db()
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=provider_id,
        settlement_plant_id=settlement_id,
        eic=eic,
        name=plant.name,
        connected_by=system.admin,
    )
    if with_revision:
        seed_activation(connection, NOW - 30 * DAY, code_run_start=1)
    return system.admin, plant, configuration, connection


@pytest.mark.django_db(transaction=True)
def test_requeue_outdated_days_respects_precedence_cutoffs_and_skips_job_scan_when_quiet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unit_a = UNIT
    unit_b = MOVED_UNIT
    system_a, plant_a = make_plant(monkeypatch, label="requeue-a")
    system_b, plant_b = make_plant(monkeypatch, label="requeue-b")
    provider = _PlanProvider((unit_a, unit_b), {unit_a.uevcb_id: 5, unit_b.uevcb_id: 7}, NOW)
    monkeypatch.setattr("pyracast.metering.official_schedules.get_epias_client", lambda: provider)

    # Plant A: automatic mapping overridden by a manual mapping on TODAY.
    auto_a = automatic_mapping(
        system_a,
        plant_a,
        TODAY - 2 * DAY,
        NOW,
        unit=unit_a,
    )
    manual_a = configure_official_schedule(
        plant_a.pk,
        actor=system_a.admin,
        starts_on=TODAY,
        ends_before=None,
        units=(unit_a,),
    )
    # Plant B: separate tenant, eligible manual mapping on TODAY - DAY and TODAY.
    manual_b = configure_official_schedule(
        plant_b.pk,
        actor=system_b.admin,
        starts_on=TODAY - DAY,
        ends_before=None,
        units=(unit_b,),
    )

    enqueue_official_schedule_jobs(NOW)
    job_a_prev = OfficialScheduleJob.objects.get(mapping=auto_a, target_date=TODAY - DAY)
    job_a_today = OfficialScheduleJob.objects.get(mapping=manual_a, target_date=TODAY)
    job_b_prev = OfficialScheduleJob.objects.get(mapping=manual_b, target_date=TODAY - DAY)
    job_b_today = OfficialScheduleJob.objects.get(mapping=manual_b, target_date=TODAY)
    for offset, job in enumerate((job_a_today, job_b_today, job_a_prev, job_b_prev)):
        call_at = NOW + timedelta(minutes=offset)
        provider.retrieved_at = call_at
        assert run_official_schedule_job(job.pk, now=call_at)

    # When no edition_number > 1 exists, _requeue_outdated_days must not scan jobs or mappings.
    captured: list[tuple[str, Any]] = []

    def capture(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if sql.lstrip().startswith("UPDATE"):
            captured.append((sql, params))
        return execute(sql, params, many, context)

    with database.execute_wrapper(capture):
        _requeue_outdated_days(TODAY - 2 * DAY, NOW + HOUR)
    [(update_sql, update_params)] = captured
    with transaction.atomic(), database.cursor() as cursor:
        cursor.execute(
            "ANALYZE metering_officialschedulejob, metering_officialschedulemapping, "
            "metering_schedulereceipt, metering_officialedition, "
            "metering_officialinput, metering_officialrequest"
        )
        cursor.execute("SET LOCAL enable_hashjoin = on")
        cursor.execute("SET LOCAL enable_mergejoin = on")
        cursor.execute("SET LOCAL join_collapse_limit = 8")
        cursor.execute("SET LOCAL from_collapse_limit = 8")
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {update_sql}", update_params)
        [[[plan]]] = cursor.fetchall()
    subplan_mapping_loops = sum(
        node.get("Actual Loops", 0)
        for node in _walk_plan(plan["Plan"])
        if node.get("Parent Relationship") == "SubPlan"
        and node.get("Relation Name") == "metering_officialschedulemapping"
    )
    assert "metering_officialschedulemapping" not in update_sql.split(" IN (", 1)[0]
    assert subplan_mapping_loops <= 1

    # Publish newer edition for unit_b on TODAY - DAY and TODAY.
    provider.values[unit_b.uevcb_id] = 11
    provider.retrieved_at = NOW + 2 * HOUR
    resource_b = OfficialResource.objects.get(uevcb_eic=unit_b.uevcb_eic)
    for day in (TODAY - DAY, TODAY):
        req = demand(Scope.plan(resource_b, day), NOW + 2 * HOUR, "recheck", refresh=True)
        assert run_official_publication(req.pk, client=provider, now=NOW + 2 * HOUR)

    # Cutoff first=TODAY leaves TODAY - DAY untouched and requeues only Plant B's TODAY job.
    requeue_at = NOW + 3 * HOUR
    _requeue_outdated_days(TODAY, requeue_at)
    for job in (job_a_prev, job_a_today, job_b_prev, job_b_today):
        job.refresh_from_db()
    assert job_a_prev.status == EpiasJobStatus.SUCCEEDED
    assert job_a_today.status == EpiasJobStatus.SUCCEEDED
    assert job_b_prev.status == EpiasJobStatus.SUCCEEDED
    assert (
        job_b_today.status,
        job_b_today.attempts,
        job_b_today.automatic_returns,
        job_b_today.dispatched_at,
        job_b_today.available_at,
        job_b_today.retry_until,
        job_b_today.recheck_requested_at,
    ) == (EpiasJobStatus.PENDING, 0, 0, None, requeue_at, None, None)

    assert run_official_schedule_job(job_b_today.pk, now=requeue_at)
    assert {
        row.planned_mwh for row in official_schedule_hours(plant_b, *kgup_day_bounds(TODAY))
    } == {Decimal(11)}


def test_meter_states_matches_reference_across_sources_revisions_and_withdrawals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_a, plant_a, cfg_a, conn_a = _connect_plant(
        monkeypatch,
        label="ms-a",
        provider_id=101,
        settlement_id=201,
        eic="40W000000000101A",
    )
    # Missing EpiasConnectionRevision row for plant B exercises COALESCE(..., c.revision).
    _, plant_b, cfg_b, conn_b = _connect_plant(
        monkeypatch,
        label="ms-b",
        provider_id=102,
        settlement_id=None,
        eic="40W000000000102B",
        with_revision=False,
    )
    _, plant_manual, _, _ = _connect_plant(
        monkeypatch,
        label="ms-manual",
        provider_id=103,
        settlement_id=None,
        eic="40W000000000103C",
        basis=MeasurementBasis.AC_GENERATION,
    )

    d1 = TODAY - 3 * DAY
    d2 = TODAY - DAY
    # Plant A: older realtime snapshot + newer realtime snapshot with partial withdrawal,
    # plus a settlement snapshot and a wrong-EIC snapshot that must be ignored.
    _, d1_end = local_day_bounds(d1, "Europe/Istanbul")
    pub_older_a = _make_publication(
        conn_a,
        kind=EpiasSourceKind.REALTIME_GENERATION,
        day=d1,
        provider_id=101,
        readings=hourly_readings(["10"] * 24, d1),
        available_at=d1_end + timedelta(hours=2, minutes=1),
        complete=True,
        sha_char="1",
    )
    older_a = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=d1,
        minute=1,
        values=["10"] * 24,
        provider_plant={"id": 101, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="1" * 64,
        meter_publication=pub_older_a,
    )
    EpiasCollectionJob.objects.filter(pk=older_a.job_id).update(
        provider_plant={"id": 101, "eic": conn_a.eic, "name": "A"}
    )

    pub_newer_a = _make_publication(
        conn_a,
        kind=EpiasSourceKind.REALTIME_GENERATION,
        day=d1,
        provider_id=101,
        readings=hourly_readings(["20"] * 24, d1),
        available_at=d1_end + timedelta(hours=2, minutes=10),
        complete=True,
        sha_char="2",
    )
    newer_a = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=d1,
        minute=10,
        values=["20"] * 24,
        provider_plant={"id": 101, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="2" * 64,
        meter_publication=pub_newer_a,
    )
    EpiasCollectionJob.objects.filter(pk=newer_a.job_id).update(
        provider_plant={"id": 101, "eic": conn_a.eic, "name": "A"}
    )
    _withdraw_hours(pub_newer_a, admin_a, d1, first_hour=10, last_hour=12, effective_at=NOW - HOUR)
    assert pub_older_a.pk != pub_newer_a.pk

    settle_a = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.SETTLEMENT_INJECTION,
        day=d2,
        minute=5,
        values=["30"] * 24,
        provider_plant={"id": 201, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="3" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=settle_a.job_id).update(
        provider_plant={"id": 201, "eic": conn_a.eic, "name": "A"}
    )

    wrong_eic = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=d2,
        minute=20,
        values=["99"] * 24,
        provider_plant={"id": 101, "eic": "40W000000000999Z", "name": "Wrong"},
        complete=True,
        content_sha256="9" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=wrong_eic.job_id).update(
        provider_plant={"id": 101, "eic": "40W000000000999Z", "name": "Wrong"}
    )

    # Plant B: realtime snapshots on d1 (before plant B's history start d2) and d2 (kept).
    for day, sha_char in ((d1, "4"), (d2, "5")):
        snap_b = acquisition(
            (cfg_b, conn_b),
            EpiasSourceKind.REALTIME_GENERATION,
            day=day,
            minute=3,
            values=["15"] * 24,
            provider_plant={"id": 102, "eic": conn_b.eic, "name": "B"},
            complete=True,
            content_sha256=sha_char * 64,
        )
        EpiasCollectionJob.objects.filter(pk=snap_b.job_id).update(
            provider_plant={"id": 102, "eic": conn_b.eic, "name": "B"}
        )

    # Empty history returns an empty mapping without querying snapshots.
    assert meter_states({}, TODAY, NOW, {}) == {}

    # Manual-only call hits the `not net` fast path and never queries metering_epiassnapshot.
    snapshot_queries: list[str] = []

    def watch_snapshots(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if "metering_epiassnapshot" in sql:
            snapshot_queries.append(sql)
        return execute(sql, params, many, context)

    with database.execute_wrapper(watch_snapshots):
        manual_only = meter_states(
            {plant_manual.pk: d1},
            TODAY,
            NOW,
            {plant_manual.pk: MeasurementBasis.AC_GENERATION},
        )
    assert snapshot_queries == []
    assert d2.isoformat() not in manual_only[plant_manual.pk].values

    # History starting on TODAY hits `first_day > last_day` (no winners queried).
    future_history = meter_states(
        {plant_b.pk: TODAY},
        TODAY,
        NOW,
        {plant_b.pk: MeasurementBasis.NET_EXPORT},
    )
    assert d2.isoformat() not in future_history[plant_b.pk].values

    # Multi-plant call with distinct history starts and partial withdrawal fallback.
    history_map = {plant_a.pk: d1, plant_b.pk: d2, plant_manual.pk: d1}
    basis_map: dict[int, str | None] = {
        plant_a.pk: MeasurementBasis.NET_EXPORT,
        plant_b.pk: MeasurementBasis.NET_EXPORT,
        plant_manual.pk: MeasurementBasis.AC_GENERATION,
    }
    states = meter_states(history_map, TODAY, NOW, basis_map)

    # Compare both values and arrivals against an independent ORM reference computation.
    recent = TODAY - MARKET_READINGS_KEPT_CURRENT
    net_ids = [plant_a.pk, plant_b.pk]
    reference = _meters(net_ids, history_map, recent, NOW, (TODAY - 2 * DAY).isoformat())
    published = current_meter_publications(NOW).filter(
        configuration__plant_id__in=net_ids,
        configuration__measurement_basis=MeasurementBasis.NET_EXPORT,
    )
    ref_ranked = (
        rank_meter_snapshots(published, max(recent, min(history_map.values())), TODAY - DAY)
        .select_related("configuration")
        .only(
            "configuration__plant_id",
            "configuration__revision",
            "meter_publication_id",
            "target_date",
            "source_kind",
            "content_sha256",
            "available_at",
            "collected_at",
        )
    )
    ref_winners = list(ref_ranked.distinct(*SNAPSHOT_PARTITION))
    ref_pubs = {s.meter_publication_id for s in ref_winners if s.meter_publication_id is not None}
    ref_notices = MeterWithdrawal.by_publication(ref_pubs, NOW) if ref_pubs else {}
    ref_affected = {
        (w.configuration_id, w.target_date, w.source_kind)
        for w in ref_winners
        if w.meter_publication_id is not None
        and any(n.overlaps_day(w.target_date) for n in ref_notices.get(w.meter_publication_id, ()))
    }
    ref_rows = [
        w
        for w in ref_winners
        if (w.configuration_id, w.target_date, w.source_kind) not in ref_affected
    ]
    if ref_affected:
        ref_rows.extend(
            r
            for r in effective_meter_snapshots(ref_ranked, NOW)
            if (r.configuration_id, r.target_date, r.source_kind) in ref_affected
        )
    for row in ref_rows:
        pk = row.configuration.plant_id
        if row.target_date >= history_map[pk]:
            digest = (
                canonical_json(row.readings)
                if (row.configuration_id, row.target_date, row.source_kind) in ref_affected
                else row.content_sha256
            )
            arrival = max(row.available_at, row.collected_at)
            meter = reference[pk]
            key = row.target_date.isoformat()
            token: tuple[object, ...] = (
                (
                    row.source_kind,
                    digest,
                    row.configuration.revision,
                    row.collected_at,
                    row.available_at,
                )
                if CLOCK_KEY in meter.values
                else (row.source_kind, digest)
            )
            meter.values[key] = meter.values.get(key, 0) ^ _digest(token)
            meter.arrivals[key] = max(meter.arrivals.get(key, arrival), arrival)

    for pk in net_ids:
        assert states[pk].values == reference[pk].values
        assert states[pk].arrivals == reference[pk].arrivals
    assert d1.isoformat() in states[plant_a.pk].values
    assert d2.isoformat() in states[plant_a.pk].values
    assert d1.isoformat() not in states[plant_b.pk].values
    assert d1.isoformat() not in states[plant_b.pk].arrivals
    assert d2.isoformat() in states[plant_b.pk].values
    assert states[plant_a.pk].values[d2.isoformat()] != states[plant_b.pk].values[d2.isoformat()]

    # Verify withdrawal fallback changed plant A's d1 digest compared to before the withdrawal.
    unwithdrawn = meter_states(
        {plant_a.pk: d1},
        TODAY,
        NOW - 2 * HOUR,
        {plant_a.pk: MeasurementBasis.NET_EXPORT},
    )
    assert (
        unwithdrawn[plant_a.pk].values[d1.isoformat()] != states[plant_a.pk].values[d1.isoformat()]
    )


def test_weather_history_job_days_isolates_tenants_and_matches_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_a, plant_a, cfg_a, conn_a = _connect_plant(
        monkeypatch,
        label="wh-a",
        provider_id=301,
        settlement_id=401,
        eic="40W000000000301A",
    )
    _, plant_b, cfg_b, conn_b = _connect_plant(
        monkeypatch,
        label="wh-b",
        provider_id=302,
        settlement_id=None,
        eic="40W000000000302B",
        with_revision=False,
    )

    d1, d2, d3 = TODAY - 3 * DAY, TODAY - 2 * DAY, TODAY - DAY
    # Plant A: complete realtime on d1 (kept), complete settlement on d2 (withdrawn -> excluded),
    # incomplete realtime on d3 (excluded).
    snap_a1 = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=d1,
        provider_plant={"id": 301, "eic": conn_a.eic, "name": "A"},
        complete=True,
    )
    EpiasCollectionJob.objects.filter(pk=snap_a1.job_id).update(
        provider_plant={"id": 301, "eic": conn_a.eic, "name": "A"}
    )
    _, d2_end = local_day_bounds(d2, "Europe/Istanbul")
    pub_a2 = _make_publication(
        conn_a,
        kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        day=d2,
        provider_id=401,
        readings=hourly_readings(["26"] * 24, d2),
        available_at=d2_end + timedelta(hours=2),
        complete=True,
        sha_char="c",
    )
    snap_a2 = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.SETTLEMENT_INJECTION,
        day=d2,
        provider_plant={"id": 401, "eic": conn_a.eic, "name": "A"},
        complete=True,
        meter_publication=pub_a2,
    )
    EpiasCollectionJob.objects.filter(pk=snap_a2.job_id).update(
        provider_plant={"id": 401, "eic": conn_a.eic, "name": "A"}
    )
    _withdraw_hours(pub_a2, admin_a, d2, first_hour=0, last_hour=24, effective_at=NOW - HOUR)

    snap_a3 = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=d3,
        provider_plant={"id": 301, "eic": conn_a.eic, "name": "A"},
        complete=False,
    )
    EpiasCollectionJob.objects.filter(pk=snap_a3.job_id).update(
        provider_plant={"id": 301, "eic": conn_a.eic, "name": "A"}
    )

    # Plant B: complete realtime on d2 (outside B's [d3, TODAY] window -> excluded) and d3 (kept).
    for day in (d2, d3):
        snap_b = acquisition(
            (cfg_b, conn_b),
            EpiasSourceKind.REALTIME_GENERATION,
            day=day,
            provider_plant={"id": 302, "eic": conn_b.eic, "name": "B"},
            complete=True,
        )
        EpiasCollectionJob.objects.filter(pk=snap_b.job_id).update(
            provider_plant={"id": 302, "eic": conn_b.eic, "name": "B"}
        )

    windows = {
        plant_a.pk: MeterEvidenceWindow(
            cfg_a.pk, MeasurementBasis.NET_EXPORT, d1, d3, NOW - 5 * DAY, NOW
        ),
        plant_b.pk: MeterEvidenceWindow(
            cfg_b.pk, MeasurementBasis.NET_EXPORT, d3, TODAY, NOW - 5 * DAY, NOW
        ),
    }
    links = {
        plant_a.pk: (conn_a, meter_period_start(conn_a)),
        plant_b.pk: (conn_b, meter_period_start(conn_b)),
    }
    days = _job_days(windows, links, NOW)
    assert days[conn_a.pk] == {d1}
    assert days[conn_b.pk] == {d3}

    # Exact parity against ORM current_meter_publications reference.
    measured = Q(
        connection=conn_a,
        job__plant_id=plant_a.pk,
        configuration_id=cfg_a.pk,
        job__connection_revision__range=(1, conn_a.revision),
        target_date__range=(d1, d3),
    ) | Q(
        connection=conn_b,
        job__plant_id=plant_b.pk,
        configuration_id=cfg_b.pk,
        job__connection_revision__range=(1, conn_b.revision),
        target_date__range=(d3, TODAY),
    )
    ref_rows = list(
        current_meter_publications(NOW)
        .filter(measured, complete=True)
        .values_list("connection_id", "target_date", "meter_publication_id")
        .distinct()
    )
    ref_notices = MeterWithdrawal.by_publication(
        {pk for _, _, pk in ref_rows if pk is not None}, NOW
    )
    expected: dict[int, set[date]] = {conn_a.pk: set(), conn_b.pk: set()}
    for cid, day, pub_id in ref_rows:
        if not any(w.overlaps_day(day) for w in ref_notices.get(pub_id or 0, [])):
            expected[cid].add(day)
    assert days == expected


def test_winning_meter_snapshot_rows_and_effective_connection_snapshots_cover_withdrawals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin_a, _, cfg_a, conn_a = _connect_plant(
        monkeypatch,
        label="win-a",
        provider_id=501,
        settlement_id=601,
        eic="40W000000000501A",
    )
    _, _, cfg_b, conn_b = _connect_plant(
        monkeypatch,
        label="win-b",
        provider_id=502,
        settlement_id=None,
        eic="40W000000000502B",
    )
    day = TODAY - 2 * DAY
    _, day_end = local_day_bounds(day, "Europe/Istanbul")
    pub_older = _make_publication(
        conn_a,
        kind=EpiasSourceKind.REALTIME_GENERATION,
        day=day,
        provider_id=501,
        readings=hourly_readings(["11"] * 24, day),
        available_at=day_end + timedelta(hours=2, minutes=1),
        complete=True,
        sha_char="a",
    )
    older = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=day,
        minute=1,
        values=["11"] * 24,
        provider_plant={"id": 501, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="a" * 64,
        meter_publication=pub_older,
    )
    EpiasCollectionJob.objects.filter(pk=older.job_id).update(
        provider_plant={"id": 501, "eic": conn_a.eic, "name": "A"}
    )

    pub_winner = _make_publication(
        conn_a,
        kind=EpiasSourceKind.REALTIME_GENERATION,
        day=day,
        provider_id=501,
        readings=hourly_readings(["22"] * 24, day),
        available_at=day_end + timedelta(hours=2, minutes=5),
        complete=True,
        sha_char="b",
    )
    winner = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.REALTIME_GENERATION,
        day=day,
        minute=5,
        values=["22"] * 24,
        provider_plant={"id": 501, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="b" * 64,
        meter_publication=pub_winner,
    )
    EpiasCollectionJob.objects.filter(pk=winner.job_id).update(
        provider_plant={"id": 501, "eic": conn_a.eic, "name": "A"}
    )

    settle = acquisition(
        (cfg_a, conn_a),
        EpiasSourceKind.SETTLEMENT_INJECTION,
        day=day,
        minute=6,
        values=["33"] * 24,
        provider_plant={"id": 601, "eic": conn_a.eic, "name": "A"},
        complete=True,
        content_sha256="c" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=settle.job_id).update(
        provider_plant={"id": 601, "eic": conn_a.eic, "name": "A"}
    )

    # Full-day withdrawal on both winner and older covers older-publication loading and empty rows.
    _withdraw_hours(
        pub_winner, admin_a, day, first_hour=0, last_hour=24, effective_at=NOW - HOUR, sha_char="d"
    )
    _withdraw_hours(
        pub_older, admin_a, day, first_hour=0, last_hour=24, effective_at=NOW - HOUR, sha_char="e"
    )

    effective_a = effective_connection_snapshots(conn_a, cfg_a, NOW)
    assert [row.pk for row in effective_a] == [settle.pk]

    ranked_a = rank_meter_snapshots(
        current_meter_publications(NOW).filter(connection=conn_a, configuration=cfg_a),
        day,
        day,
    )
    evidence_a = MeterEvidence()
    assert [row.pk for row in effective_meter_snapshots(ranked_a, NOW, evidence=evidence_a)] == [
        settle.pk
    ]
    assert evidence_a.snapshot_ids == {older.pk, winner.pk, settle.pk}
    assert evidence_a.unpublished_ids == set()

    # Connection with settlement_plant_id=None returns winners in SNAPSHOT_PARTITION order
    # even when PKs were created in reverse target_date order, and breaks equal-timestamp ties
    # by highest PK.
    earlier_day = day - DAY
    snap_b_late = acquisition(
        (cfg_b, conn_b),
        EpiasSourceKind.REALTIME_GENERATION,
        day=day,
        minute=2,
        values=["14"] * 24,
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"},
        complete=True,
        content_sha256="f" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=snap_b_late.job_id).update(
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"}
    )
    # Create an older complete snapshot and a newer incomplete snapshot on earlier_day to
    # distinguish prefer_complete=True vs prefer_complete=False, plus an equal-timestamp tie.
    snap_b_complete = acquisition(
        (cfg_b, conn_b),
        EpiasSourceKind.REALTIME_GENERATION,
        day=earlier_day,
        minute=1,
        values=["12"] * 24,
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"},
        complete=True,
        content_sha256="1" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=snap_b_complete.job_id).update(
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"}
    )
    snap_b_complete_tie = acquisition(
        (cfg_b, conn_b),
        EpiasSourceKind.REALTIME_GENERATION,
        day=earlier_day,
        minute=2,
        collected_at=snap_b_complete.collected_at,
        available_at=snap_b_complete.available_at,
        values=["13"] * 24,
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"},
        complete=True,
        content_sha256="2" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=snap_b_complete_tie.job_id).update(
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"}
    )
    snap_b_partial_newer = acquisition(
        (cfg_b, conn_b),
        EpiasSourceKind.REALTIME_GENERATION,
        day=earlier_day,
        minute=5,
        values=["15"] * 12 + [None] * 12,
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"},
        complete=False,
        content_sha256="3" * 64,
    )
    EpiasCollectionJob.objects.filter(pk=snap_b_partial_newer.job_id).update(
        provider_plant={"id": 502, "eic": conn_b.eic, "name": "B"}
    )
    assert snap_b_complete_tie.pk > snap_b_complete.pk > snap_b_late.pk

    effective_b = effective_connection_snapshots(conn_b, cfg_b, NOW)
    # Must be ordered by (configuration_id, target_date, source_kind), NOT PK order.
    assert [row.pk for row in effective_b] == [snap_b_complete_tie.pk, snap_b_late.pk]

    # Disabling the connection in DB must be honored even when a stale in-memory object is passed.
    EpiasConnection.objects.filter(pk=conn_b.pk).update(enabled=False)
    assert conn_b.enabled is True
    assert effective_connection_snapshots(conn_b, cfg_b, NOW) == []

    # Narrow winner SQL regression: outer query does not pull job or publication columns.
    ranked = rank_meter_snapshots(
        published_meter_snapshots(NOW).filter(connection=conn_b, configuration=cfg_b),
        earlier_day,
        day,
    )
    outer_sql, _ = winning_meter_snapshot_rows(ranked).query.sql_with_params()
    outer_select = outer_sql.split(" FROM ", 1)[0]
    assert "raw_payload" not in outer_select
    assert "metering_epiascollectionjob" not in outer_select
    assert "metering_meterpublication" not in outer_select
    assert "DISTINCT ON" in outer_sql

    # Distinguishing prefer_complete=True vs prefer_complete=False on earlier_day.
    evidence_b = MeterEvidence()
    assert [r.pk for r in effective_meter_snapshots(ranked, NOW, evidence=evidence_b)] == [
        snap_b_complete_tie.pk,
        snap_b_late.pk,
    ]
    assert evidence_b.unpublished_ids == {snap_b_complete_tie.pk, snap_b_late.pk}
    assert evidence_b.snapshot_ids == set()
    ranked_no_pref = rank_meter_snapshots(
        published_meter_snapshots(NOW).filter(connection=conn_b, configuration=cfg_b),
        earlier_day,
        day,
        prefer_complete=False,
    )
    assert [r.pk for r in effective_meter_snapshots(ranked_no_pref, NOW)] == [
        snap_b_partial_newer.pk,
        snap_b_late.pk,
    ]
    assert SNAPSHOT_PARTITION == ("configuration_id", "target_date", "source_kind")


def test_foreground_projection_open_isolates_internal_tenants_and_splits_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, ext_plant, ext_cfg, ext_conn = _connect_plant(
        monkeypatch,
        label="thr-ext",
        provider_id=701,
        settlement_id=None,
        eic="40W000000000701A",
        is_internal=False,
    )
    _, int_plant, int_cfg, int_conn = _connect_plant(
        monkeypatch,
        label="thr-int",
        provider_id=702,
        settlement_id=None,
        eic="40W000000000702B",
        is_internal=True,
    )
    ext_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        timezone_name="Europe/Istanbul",
        eic=ext_conn.eic,
        provider_plant_id=ext_conn.provider_plant_id,
        public_scope_key=f"rt:{ext_conn.eic}:701",
        contract_version="hour-start-istanbul-v1",
        status=CollectionState.ACTIVE,
        opened_at=NOW - 30 * DAY,
    )
    ext_sub = MeterSubscription.objects.create(
        plant=ext_plant,
        connection=ext_conn,
        collection=ext_feed,
        meter_period_start=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        entry_market_day=TODAY - 30 * DAY,
        entry_floor_day=TODAY - 30 * DAY,
        entered_at=NOW - 30 * DAY,
        active=True,
    )
    int_feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        timezone_name="Europe/Istanbul",
        eic=int_conn.eic,
        provider_plant_id=int_conn.provider_plant_id,
        public_scope_key=f"rt:{int_conn.eic}:702",
        contract_version="hour-start-istanbul-v1",
        status=CollectionState.ACTIVE,
        opened_at=NOW - 30 * DAY,
    )
    int_sub = MeterSubscription.objects.create(
        plant=int_plant,
        connection=int_conn,
        collection=int_feed,
        meter_period_start=1,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        entry_market_day=TODAY - 30 * DAY,
        entry_floor_day=TODAY - 30 * DAY,
        entered_at=NOW - 30 * DAY,
        active=True,
    )

    total = READINGS_JUDGED_FIRST + 2
    days = [TODAY - (offset + 1) * DAY for offset in range(total)]
    ext_periods = MeterPeriod.objects.bulk_create(
        MeterPeriod(collection=ext_feed, period_start=day, period_end=day) for day in days
    )
    ext_reqs = MeterRequirement.objects.bulk_create(
        MeterRequirement(
            period=period,
            check_key="initial",
            reason=CheckReason.INITIAL,
            background=True,
            scheduled_for=NOW - HOUR,
            available_at=NOW - HOUR,
        )
        for period in ext_periods
    )
    created_jobs = EpiasCollectionJob.objects.bulk_create(
        EpiasCollectionJob(
            subscription=ext_sub,
            requirement=req,
            plant=ext_plant,
            connection=ext_conn,
            configuration=ext_cfg,
            connection_revision=1,
            provider_plant={"id": 701, "eic": ext_conn.eic, "name": "Ext"},
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            target_date=day,
            scheduled_for=NOW - HOUR,
            available_at=NOW - HOUR,
            status=EpiasJobStatus.PENDING,
        )
        for day, req in zip(days, ext_reqs, strict=True)
    )
    seed_completed_meter_history(ext_reqs, now=NOW - HOUR)

    # Seed per-day known snapshots so older days qualify as known corrections.
    known_jobs = EpiasCollectionJob.objects.bulk_create(
        EpiasCollectionJob(
            subscription=ext_sub,
            plant=ext_plant,
            connection=ext_conn,
            configuration=ext_cfg,
            connection_revision=1,
            provider_plant={"id": 701, "eic": ext_conn.eic, "name": "Ext"},
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            target_date=day,
            scheduled_for=NOW - 2 * HOUR,
            available_at=NOW - 2 * HOUR,
            status=EpiasJobStatus.SUCCEEDED,
        )
        for day in days[1:]
    )
    EpiasSnapshot.objects.bulk_create(
        EpiasSnapshot(
            job=job,
            attempt=1,
            connection=ext_conn,
            configuration=ext_cfg,
            target_date=day,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            provider_plant={"id": 701, "eic": ext_conn.eic, "name": "Ext"},
            collected_at=NOW - 2 * HOUR,
            available_at=NOW - 2 * HOUR,
            raw_payload={},
            readings=hourly_readings(["10"] * 24, day),
            content_sha256="a" * 64,
            complete=True,
        )
        for day, job in zip(days[1:], known_jobs, strict=True)
    )

    # Internal tenant's yesterday job must be ignored completely.
    int_period = MeterPeriod.objects.create(
        collection=int_feed, period_start=days[0], period_end=days[0]
    )
    int_req = MeterRequirement.objects.create(
        period=int_period,
        check_key="initial",
        reason=CheckReason.INITIAL,
        background=False,
        scheduled_for=NOW - HOUR,
        available_at=NOW - HOUR,
    )
    int_job = EpiasCollectionJob.objects.create(
        subscription=int_sub,
        requirement=int_req,
        plant=int_plant,
        connection=int_conn,
        configuration=int_cfg,
        connection_revision=1,
        provider_plant={"id": 702, "eic": int_conn.eic, "name": "Int"},
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=days[0],
        scheduled_for=NOW - HOUR,
        available_at=NOW - HOUR,
        status=EpiasJobStatus.PENDING,
    )
    seed_completed_meter_history([int_req], now=NOW - HOUR)

    base = _projection_candidates(NOW, NOW + HOUR)
    batches: list[list[int]] = []
    captured_sql: list[str] = []

    def record_sql(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if "metering_epiassnapshot" in sql:
            captured_sql.append(sql)
        return execute(sql, params, many, context)

    # First batch hit short-circuits before judging the tail.
    def urgent_first(
        jobs: Sequence[EpiasCollectionJob], _now: datetime
    ) -> dict[int, ProjectionPriority]:
        batches.append([j.pk for j in jobs])
        return {
            j.pk: ProjectionPriority(foreground=(j.pk == created_jobs[0].pk), deadline=None)
            for j in jobs
        }

    with database.execute_wrapper(record_sql):
        assert _foreground_projection_open(base, NOW, withdrawn_editions=(), classify=urgent_first)
    assert [len(batch) for batch in batches] == [READINGS_JUDGED_FIRST]
    assert int_job.pk not in batches[0]
    assert len(captured_sql) == 1
    assert "metering_metercollection" not in captured_sql[0]

    # Tail-only hit judges the first 20, then the remaining 2.
    batches.clear()
    tail_pk = created_jobs[-1].pk

    def urgent_tail(
        jobs: Sequence[EpiasCollectionJob], _now: datetime
    ) -> dict[int, ProjectionPriority]:
        batches.append([j.pk for j in jobs])
        return {j.pk: ProjectionPriority(foreground=(j.pk == tail_pk), deadline=None) for j in jobs}

    assert _foreground_projection_open(base, NOW, withdrawn_editions=(), classify=urgent_tail)
    assert [len(batch) for batch in batches] == [READINGS_JUDGED_FIRST, 2]
    assert all(int_job.pk not in batch for batch in batches)

    # Real projection_priorities classifier runs without touching removed preloads.
    real_queries: list[str] = []

    def watch_real(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        real_queries.append(sql)
        return execute(sql, params, many, context)

    with database.execute_wrapper(watch_real):
        assert _foreground_projection_open(
            base, NOW, withdrawn_editions=(), classify=projection_priorities
        )
    assert not any('FROM "metering_metercollection"' in sql for sql in real_queries)
    assert not any('FROM "metering_epiasconnection"' in sql for sql in real_queries)
