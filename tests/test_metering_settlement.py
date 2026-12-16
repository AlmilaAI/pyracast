import json
import logging
from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.db import connection
from django.utils import timezone

from pyracast.background.clock import Clock
from pyracast.epias import (
    AUTH_URL,
    BASE_URL,
    EpiasClient,
    EpiasDay,
    EpiasError,
    EpiasPlant,
)
from pyracast.irradiance import local_day_bounds
from pyracast.metering import settlement_directory
from pyracast.metering.jobs import pending_epias_ids, run_epias_job
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import SETTLEMENT as SETTLEMENT_DIRECTORY
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MarketAccount,
)
from pyracast.metering.scheduler import (
    ProductionRange,
    enqueue_due_epias_jobs,
    enqueue_settlement_backfill,
    production_range,
    settlement_candidate,
)
from pyracast.metering.settlement_directory import (
    deliver_settlement_directory,
    refresh_settlement_directory,
)
from pyracast.plants.measurements import select_measurements
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.regions.models import Region
from tests.support.concurrency import (
    FirstRead,
    behind_open_transaction,
    delivered_again_while_first_reads,
)
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.metering import NEXT_NIGHT, connected, run_admitted_epias_job
from tests.support.metering_settlement import (
    SETTLEMENT,
    SettlementClient,
    link_settlement,
    month_data,
)

pytestmark = pytest.mark.django_db(transaction=True)


def test_month_collection_splits_immutable_daily_sources_without_manual_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    assert linked.settlement_plant_id == 7001
    jobs = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
    assert jobs.count() == 12
    assert EpiasCollectionJob.objects.filter(source_kind="realtime_generation").count() == 90
    assert jobs.earliest("target_date").target_date == date(2025, 11, 1)
    assert list(jobs.order_by("target_date").values_list("target_date", "period_end_day")) == [
        (date(year, month, 1), date(year, month, monthrange(year, month)[1]))
        for year, month in [(2025, 11), (2025, 12), *((2026, month) for month in range(1, 11))]
    ]
    job = jobs.get(target_date=date(2026, 9, 1))
    prepared: list[int] = []

    def prepare(plant_id: int, now: datetime | None = None) -> None:
        assert connection.in_atomic_block
        assert EpiasSnapshot.objects.filter(job=job).count() == 30
        prepared.append(plant_id)

    monkeypatch.setattr("pyracast.plants.preparation.prepare_calibration", prepare)
    monkeypatch.setattr("pyracast.metering.jobs.get_epias_client", lambda: SettlementClient())
    assert run_admitted_epias_job(job.pk, now=NOW)
    assert not run_admitted_epias_job(job.pk, now=NOW)
    snapshots = EpiasSnapshot.objects.filter(job=job).order_by("target_date")
    assert snapshots.count() == 30
    assert prepared == [linked.plant_id]
    assert not ProductionObservation.objects.exists()
    for snapshot in snapshots:
        assert snapshot.source_kind == "settlement_injection"
        assert snapshot.provider_plant["id"] == 7001
        assert snapshot.provider_plant["eic"] == linked.eic
        assert snapshot.normalization_policy == "hour-start-istanbul-v1"
        assert snapshot.endpoint == f"{BASE_URL}/injection-quantity"
        assert snapshot.complete
        assert len(snapshot.readings) == len(snapshot.raw_payload["items"]) == 24
        assert snapshot.raw_payload["items"][10]["hour"] == 10
        assert snapshot.readings[10]["period_start"].endswith("T10:00:00+03:00")
        assert snapshot.readings[10]["period_end"].endswith("T11:00:00+03:00")
        assert {r["total_mwh"] for r in snapshot.readings} == {"1.5"}


@pytest.mark.parametrize("throttled_page", [1, 4, 8])
def test_a_throttled_settlement_page_pauses_the_account_before_another_request(
    monkeypatch: pytest.MonkeyPatch, throttled_page: int
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        connection=linked, source_kind="settlement_injection", target_date=date(2026, 10, 1)
    )
    assert job.period_end_day is not None
    rows = json.loads(month_data(SETTLEMENT, job.target_date, job.period_end_day).raw_payload)[
        "items"
    ]
    pages: list[int] = []
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        assert (request.method, str(request.url)) == ("POST", f"{BASE_URL}/injection-quantity")
        page = json.loads(request.content)["page"]
        number, size = page["number"], page["size"]
        pages.append(number)
        if number == throttled_page:
            return httpx.Response(429, headers={"Retry-After": "75"})
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * size : number * size],
                "page": {**page, "total": len(rows)},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr("pyracast.metering.jobs.get_epias_client", lambda: client)
        assert not run_admitted_epias_job(job.pk, now=NOW)
        deadline = NOW + timedelta(seconds=75)
        assert MarketAccount.objects.get().provider_pause_until == deadline
        assert reserve(deadline - timedelta(microseconds=1)) is None
        job.refresh_from_db()
        assert (job.status, job.attempts, job.available_at) == ("pending", 0, deadline)
        assert not EpiasSnapshot.objects.filter(job=job).exists()
        assert pages == list(range(1, throttled_page + 1))


@pytest.mark.parametrize("empty", [True, False])
def test_empty_and_partial_settlement_rereads_keep_the_published_day(
    monkeypatch: pytest.MonkeyPatch,
    empty: bool,
) -> None:
    link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        source_kind="settlement_injection", target_date=date(2026, 9, 1)
    )
    full = month_data(SETTLEMENT, job.target_date, date(2026, 9, 30))
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: full, now=NOW)
    original = EpiasSnapshot.objects.get(job=job, target_date=date(2026, 9, 1))
    identifiers = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    assert len(identifiers) == 9
    revised = EpiasCollectionJob.objects.get(
        pk__in=identifiers, source_kind="settlement_injection", target_date=job.target_date
    )
    EpiasCollectionJob.objects.filter(pk__in=identifiers, source_kind="realtime_generation").update(
        status="succeeded"
    )
    rows = (
        ()
        if empty
        else (replace(full.readings[0], total=Decimal(0)), replace(full.readings[1], total=None))
    )
    raw = {
        "items": []
        if empty
        else [
            {"date": full.readings[0].timestamp.isoformat(), "hour": 0, "total": 0},
            {"date": full.readings[1].timestamp.isoformat(), "hour": 1, "total": None},
        ]
    }
    partial = replace(full, readings=rows, raw_payload=json.dumps(raw))
    assert not run_epias_job(revised.pk, fetch=lambda *_: partial, now=NEXT_NIGHT)
    revised.refresh_from_db()
    assert revised.status == "awaiting_publication"
    assert revised.last_error == ("unpublished_data" if empty else "partial_data")
    assert revised.attempts == 1
    assert revised.pk not in pending_epias_ids(NOW + timedelta(days=2))
    assert not run_epias_job(revised.pk, fetch=lambda *_: full, now=NOW + timedelta(days=2))
    latest = EpiasSnapshot.objects.get(job=revised, target_date=original.target_date)
    assert not latest.complete
    assert [r["total_mwh"] for r in latest.readings] == ([] if empty else ["0", None])
    original.refresh_from_db()
    assert original.complete
    assert len(original.readings) == 24
    assert latest.content_sha256 != original.content_sha256
    configuration = latest.configuration
    start, end = local_day_bounds(original.target_date, configuration.timezone)
    selected, ids = select_measurements(configuration, start, end, latest.available_at)
    shown = [(row.starts_at, row.energy_mwh, row.source) for row in selected]
    assert shown == [
        (start + timedelta(hours=hour), 1.5, "settlement_injection") for hour in range(24)
    ]
    assert ids == [original.pk]
    next_ids = enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=1))
    assert len(next_ids) == 9
    monday_ids = enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=6))
    assert len(monday_ids) == 10
    assert enqueue_due_epias_jobs(now=NEXT_NIGHT + timedelta(days=6)) == monday_ids


@pytest.mark.parametrize(
    "outcome", ["resolved", "missing", "failure", "revision_changed", "permit_expired"]
)
def test_existing_connections_resolve_eic_outside_locks_with_daily_bound_and_revision_check(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    calls: list[str] = []

    class Resolver(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            assert not connection.in_atomic_block
            calls.append("list")
            if outcome == "permit_expired":
                MarketAccount.objects.update(lease_expires_at=NOW)
            if outcome == "failure":
                raise EpiasError("request_failed")
            if outcome == "revision_changed":
                EpiasConnection.objects.filter(pk=linked.pk).update(
                    revision=2, eic="40W000000000123R"
                )
            return () if outcome == "missing" else (SETTLEMENT,)

    monkeypatch.setattr("pyracast.metering.settlement_directory.get_epias_client", Resolver)
    now = NEXT_NIGHT + timedelta(hours=1)
    identifiers = enqueue_due_epias_jobs(now=now)
    assert len(identifiers) == 7
    assert calls == []
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    refresh_settlement_directory(linked.pk, now=now)
    linked.refresh_from_db()
    assert linked.settlement_plant_id == (7001 if outcome == "resolved" else None)
    if outcome == "resolved":
        settlement_jobs = EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
        assert settlement_jobs.count() == 12
        assert settlement_jobs.earliest("target_date").target_date == date(2025, 11, 1)
        assert settlement_jobs.latest("target_date").period_end_day == date(2026, 10, 31)
        assert EpiasCollectionJob.objects.filter(source_kind="realtime_generation").count() == 97
    assert calls == ["list"]
    if outcome == "failure":
        assert linked.settlement_checked_at is not None
        retry_at = now + timedelta(hours=1)
        assert settlement_candidate(retry_at - timedelta(microseconds=1)) is None
        assert settlement_candidate(retry_at) == (retry_at, linked.pk)
        refresh_settlement_directory(linked.pk, now=retry_at)
        assert calls == ["list", "list"]
    if outcome in {"resolved", "missing"}:
        assert settlement_candidate(now + timedelta(hours=2)) is None
    assert (linked.settlement_checked_at is None) == (
        outcome in {"revision_changed", "permit_expired"}
    )


def reserved_settlement_batch(monkeypatch: pytest.MonkeyPatch) -> tuple[EpiasConnection, datetime]:
    _, _, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    now = NEXT_NIGHT + timedelta(hours=1)
    monkeypatch.setattr(timezone, "now", lambda: now)
    identifiers = enqueue_due_epias_jobs(now=now)
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    assert reserve(now, SETTLEMENT_DIRECTORY) == (SETTLEMENT_DIRECTORY, linked.pk)
    return linked, now


def settlement_state(linked: EpiasConnection) -> tuple[Any, ...]:
    account = MarketAccount.objects.get(pk=1)
    return (
        (account.kind, account.work_id, account.lease_token, account.reserved_until),
        EpiasConnection.objects.values().get(pk=linked.pk),
        list(
            EpiasCollectionJob.objects.filter(source_kind="settlement_injection")
            .order_by("pk")
            .values()
        ),
    )


def test_a_second_delivery_of_a_settlement_batch_in_flight_reads_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    linked, now = reserved_settlement_batch(monkeypatch)
    first_read = FirstRead()

    class HeldResolver(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            first_read.wait_if_first()
            return super().list_settlement_plants(deadline=deadline)

    monkeypatch.setattr("pyracast.metering.settlement_directory.get_epias_client", HeldResolver)

    reads, account, held_connection, held_jobs, _permit = delivered_again_while_first_reads(
        first_read,
        lambda: deliver_settlement_directory(linked.pk),
        lambda: (
            first_read.count,
            *settlement_state(linked),
            MarketAccount.objects.values().get(pk=1),
        ),
    )

    assert reads == 1
    assert account[:2] == (SETTLEMENT_DIRECTORY, linked.pk)
    assert account[2] is not None
    assert (held_connection["settlement_checked_at"], held_jobs) == (None, [])
    assert first_read.count == 1
    linked.refresh_from_db()
    assert (linked.settlement_checked_at, linked.settlement_plant_id) == (now, 7001)
    periods = list(
        EpiasCollectionJob.objects.filter(source_kind="settlement_injection").values_list(
            "target_date", "period_end_day"
        )
    )
    assert len(periods) == len(set(periods)) == 12
    assert settlement_state(linked)[0] == ("", None, None, None)
    assert not [
        record
        for record in pyracast_logs.records
        if record.levelno >= logging.ERROR or "epias_settlement_" in record.getMessage()
    ]


def test_two_simultaneous_claims_of_a_reserved_settlement_batch_admit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked, now = reserved_settlement_batch(monkeypatch)

    def claim() -> Any:
        return settlement_directory._claim(linked.pk, Clock(now), require_reservation=True)

    winner, loser = behind_open_transaction(claim, claim, expect_waiter="returns")

    assert winner is not None
    assert loser is None
    token, batch = winner
    assert [requested.pk for requested in batch] == [linked.pk]
    assert settlement_state(linked)[0][:3] == (SETTLEMENT_DIRECTORY, linked.pk, token)


@pytest.mark.parametrize("changed", ["eic", "source_id", "source_kind"])
def test_changed_pinned_identity_cannot_publish(
    monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(source_kind="settlement_injection").first()
    assert job is not None
    if changed == "source_kind":
        EpiasCollectionJob.objects.filter(
            connection=linked,
            source_kind="realtime_generation",
            target_date=job.target_date,
            scheduled_for=job.scheduled_for,
        ).delete()

    def fetch(plant: EpiasPlant, day: date) -> EpiasDay:
        if changed == "eic":
            EpiasConnection.objects.filter(pk=linked.pk).update(eic="40W000000000123R")
        elif changed == "source_id":
            EpiasConnection.objects.filter(pk=linked.pk).update(settlement_plant_id=2)
        else:
            EpiasCollectionJob.objects.filter(pk=job.pk).update(source_kind="realtime_generation")
        assert job.period_end_day is not None
        return month_data(plant, day, job.period_end_day)

    assert not run_admitted_epias_job(job.pk, fetch=fetch, now=NOW)
    job.refresh_from_db()
    assert job.status == "superseded"
    assert not EpiasSnapshot.objects.exists()


def test_settlement_publication_persists_while_calibration_preparation_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked = link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(source_kind="settlement_injection").first()
    assert job is not None
    assert job.period_end_day is not None
    data = month_data(SETTLEMENT, job.target_date, job.period_end_day)

    def fail(plant_id: int, now: datetime | None = None) -> None:
        assert EpiasSnapshot.objects.filter(job=job).exists()
        raise RuntimeError("Preparation interrupted")

    monkeypatch.setattr("pyracast.plants.preparation.prepare_calibration", fail)
    assert run_admitted_epias_job(job.pk, fetch=lambda *_: data, now=NOW)
    assert EpiasSnapshot.objects.filter(job=job).count() == 31
    job.refresh_from_db()
    assert (job.status, job.attempts) == ("succeeded", 1)
    plant = Plant.objects.get(pk=linked.plant_id)
    assert plant.calibration_preparation_due_at is not None


@pytest.mark.parametrize("revocation", ["configuration", "approval"])
def test_settlement_discovery_stops_before_http_when_configuration_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
) -> None:
    system, plant, linked = connected(monkeypatch)
    EpiasConnection.objects.filter(pk=linked.pk).update(settlement_checked_at=None)
    if revocation == "configuration":
        Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    else:
        Region.objects.filter(pk=system.region.pk).update(status="suspended")

    def forbidden() -> EpiasClient:
        pytest.fail("Unavailable configurations must not access provider credentials.")

    monkeypatch.setattr("pyracast.metering.settlement_directory.get_epias_client", forbidden)
    assert not refresh_settlement_directory(linked.pk, now=NEXT_NIGHT)
    linked.refresh_from_db()
    assert linked.settlement_checked_at is None


def test_settlement_backfill_requires_a_configuration_and_a_verified_settlement_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant, linked = connected(monkeypatch)
    jobs = list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True))
    assert linked.settlement_plant_id is None
    assert enqueue_settlement_backfill(linked, NOW) == []
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    linked = EpiasConnection.objects.select_related("plant__current_configuration").get(
        pk=linked.pk
    )
    assert production_range(linked, NOW.date()) == ProductionRange()
    assert enqueue_settlement_backfill(linked, NOW) == []
    assert list(EpiasCollectionJob.objects.order_by("pk").values_list("pk", flat=True)) == jobs


def test_a_resolved_settlement_plant_is_never_looked_up_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, linked = connected(monkeypatch)
    now = NEXT_NIGHT + timedelta(hours=1)
    identifiers = enqueue_due_epias_jobs(now=now)
    EpiasCollectionJob.objects.filter(pk__in=identifiers).update(status="succeeded")
    candidates = [{"directory": "settlement", "id": 7001, "name": "Solar"}]
    EpiasConnection.objects.filter(pk=linked.pk).update(
        settlement_plant_id=7001, settlement_candidates=candidates, settlement_checked_at=None
    )
    requests: list[str] = []

    class Directory(SettlementClient):
        def list_settlement_plants(
            self, *, deadline: float | None = None
        ) -> tuple[EpiasPlant, ...]:
            requests.append("list")
            return (EpiasPlant(7001, None, "Solar", "Solar"),)

    monkeypatch.setattr("pyracast.metering.settlement_directory.get_epias_client", Directory)
    assert settlement_candidate(now) is None
    assert not refresh_settlement_directory(linked.pk, now=now)
    linked.refresh_from_db()
    assert (linked.settlement_plant_id, linked.settlement_candidates) == (7001, candidates)
    assert linked.settlement_checked_at is None
    assert requests == []


def _assert_published_day(
    link: EpiasConnection,
    day: date,
    cutoff: datetime,
    expected: EpiasSnapshot | None,
    energy: float,
) -> None:
    from pyracast.plants.production import native_production_days

    configuration = link.plant.current_configuration
    assert configuration is not None
    start, end = local_day_bounds(day, configuration.timezone)
    rows, ids = select_measurements(configuration, start, end, cutoff)
    (native,) = native_production_days(link.plant, day, day, cutoff).days
    if expected is None:
        assert (rows, ids) == ([], [])
        assert not native.complete
        assert native.total_mwh is None
        return
    kind = expected.source_kind
    assert ids == [expected.pk]
    assert [(row.starts_at, row.ends_at, row.energy_mwh, row.source) for row in rows] == [
        (start + timedelta(hours=h), start + timedelta(hours=h + 1), energy, kind)
        for h in range(24)
    ]
    assert native.complete
    assert native.total_mwh == pytest.approx(24 * energy)
    assert [slot.effective and slot.effective["provisional"] for slot in native.slots] == [
        kind == "realtime_generation"
    ] * 24


@pytest.mark.parametrize("product", ["settlement", "with-realtime", "realtime", "mixed"])
def test_meter_publications_change_only_at_complete_replacements(
    monkeypatch: pytest.MonkeyPatch, product: str
) -> None:
    from tests.support.meter_periods import job_for
    from tests.support.metering import PROVIDER_PLANT, day_data

    link = link_settlement(monkeypatch)
    configuration = link.plant.current_configuration
    assert configuration is not None
    day = date(2026, 9, 1)
    realtime = day_data(PROVIDER_PLANT, day)
    month = month_data(SETTLEMENT, day, date(2026, 9, 30))
    template = realtime if product == "realtime" else month

    def collect(at: datetime, data: EpiasDay, error: str = "") -> EpiasSnapshot:
        job = job_for(
            link,
            configuration,
            data.source_kind,
            day,
            at,
            period_end_day=data.end_day,
            retry_until=at + timedelta(hours=3),
        )
        raw = {
            "items": [
                {
                    "date": r.timestamp.isoformat(),
                    "hour": r.timestamp.hour,
                    "total": str(r.total) if r.total is not None else None,
                }
                for r in data.readings
            ]
        }
        reply = replace(data, collected_at=at - timedelta(seconds=1), raw_payload=json.dumps(raw))
        assert run_admitted_epias_job(job.pk, fetch=lambda *_: reply, now=at) == (not error)
        job.refresh_from_db()
        pending = "pending" if data.end_day is None else "awaiting_publication"
        assert (job.status, job.last_error, job.attempts) == (
            pending if error else "succeeded",
            error,
            1,
        )
        return EpiasSnapshot.objects.get(job=job, target_date=day)

    fallback = None
    if product == "with-realtime":
        fallback = collect(
            NOW + timedelta(minutes=1),
            replace(
                realtime,
                readings=tuple(replace(r, total=Decimal("1.2")) for r in realtime.readings),
            ),
        )
    mixed = product == "mixed"
    initial = replace(month, readings=month.readings[:25]) if mixed else template
    first = collect(NOW + timedelta(hours=1), initial, "partial_data" if mixed else "")
    partial = collect(
        NOW + timedelta(hours=2),
        replace(
            template,
            readings=(
                replace(template.readings[0], total=Decimal(0)),
                replace(template.readings[1], total=None),
            ),
        ),
        "partial_data",
    )
    empty = collect(
        NOW + timedelta(hours=3),
        replace(template, readings=()),
        "partial_data" if product == "realtime" else "unpublished_data",
    )
    corrected = collect(
        NOW + timedelta(hours=4),
        replace(
            template, readings=tuple(replace(r, total=Decimal("2.25")) for r in template.readings)
        ),
    )
    editions = [first, partial, empty, corrected]
    assert list(
        EpiasSnapshot.objects.filter(
            connection=link, target_date=day, source_kind=template.source_kind
        )
        .order_by("pk")
        .values_list("pk", "complete")
    ) == [(first.pk, True), (partial.pk, False), (empty.pk, False), (corrected.pk, True)]
    if mixed:
        for offset, expected in [(1, [1.5]), (2, [])]:
            other = day + timedelta(days=offset)
            start, end = local_day_bounds(other, configuration.timezone)
            rows, _ = select_measurements(configuration, start, end, empty.available_at)
            assert [r.energy_mwh for r in rows] == expected
            rows, _ = select_measurements(configuration, start, end, corrected.available_at)
            assert [r.energy_mwh for r in rows] == [2.25] * 24
    previous = fallback
    for edition in editions:
        for instant in (edition.collected_at, edition.available_at):
            for cutoff in (instant - timedelta(microseconds=1), instant):
                selected = (
                    edition
                    if edition.complete
                    and cutoff >= max(edition.collected_at, edition.available_at)
                    else previous
                )
                energy = 2.25 if selected == corrected else 1.5 if selected == first else 1.2
                _assert_published_day(link, day, cutoff, selected, energy)
        if edition.complete:
            previous = edition
