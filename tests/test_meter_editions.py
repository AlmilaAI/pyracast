import functools
import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import cast
from uuid import UUID

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.background.failures import ItemsFailedError
from pyracast.epias import (
    AUTH_URL,
    TIMEZONE,
    EpiasCall,
    EpiasClient,
    EpiasCredentialsError,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    canonical_decimal,
)
from pyracast.metering import acquisition
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryScope
from pyracast.metering.directory_reconcile import reconcile_market_directory
from pyracast.metering.jobs import (
    LEASE_DURATION,
    expire_meter_jobs,
    reconcile_completed_meter_jobs,
)
from pyracast.metering.market_checks import stored_meter_hours
from pyracast.metering.market_priority import METER, leading
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    MeterEdition,
    MeterPeriod,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterRequirement,
    MeterSend,
    MeterTransmission,
    MeterWithdrawal,
)
from pyracast.metering.periods import (
    reconcile_pending_meter_publications,
    store_answer,
    withdraw_meter_edition,
)
from pyracast.metering.status import (
    connection_reading_days,
    production_source,
)
from pyracast.metering.subscriptions import reconcile_projections
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.capacity import Row, Values, assumed_array_for_mounting, record_capacity
from pyracast.plants.measurements import meter_hours_by_source, select_plant_meter
from pyracast.plants.models import CapacityOrigin, Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import committed_elsewhere, row_locked_elsewhere, short_lock_timeout
from tests.support.domain import NOW, make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.job_states import fail_meter_requirements
from tests.support.market_directory import UNRELATED, publish
from tests.support.meter_acquisition import FixtureMeter
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.meter_acquisition import run_meter_job as run_epias_job
from tests.support.meter_periods import (
    OTHER_CODE,
    Meter,
    attach,
    release,
    second_plant,
    seed_revision,
)
from tests.support.metering import (
    NEXT_NIGHT,
    allow_background_production,
    connected,
    day_data,
    disconnect,
    night_jobs,
    repair_jobs,
    run_admitted_epias_job,
)
from tests.support.metering_settlement import month_data
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

MONTH = date(2026, 10, 1)
HOUR = timedelta(hours=1)


class _Directory(Meter):
    def list_settlement_plants(self, *, deadline: float | None = None) -> tuple[EpiasPlant, ...]:
        match = self.resolve_settlement_plant(self.identity.eic or "")
        return (match, UNRELATED) if match else (UNRELATED,)


def retained(value: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name <> 'django_admin_log'
              AND data_type IN ('json', 'jsonb', 'text', 'character varying')
            """
        )
        for table, column in cursor.fetchall():
            cursor.execute(
                sql.SQL("SELECT 1 FROM {} WHERE strpos({}::text, %s) > 0 LIMIT 1").format(
                    sql.Identifier(table), sql.Identifier(column)
                ),
                [value],
            )
            if cursor.fetchone():
                return True
    return False


def serve(
    monkeypatch: pytest.MonkeyPatch,
    totals: dict[int, float],
    *,
    on_last: Callable[[], None] = lambda: None,
) -> list[int]:
    calls: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        number = body["page"]["number"]
        calls.append(number)
        start = datetime.fromisoformat(body["startDate"])
        count = (datetime.fromisoformat(body["endDate"]) - start) // HOUR + 1
        rows = [
            {
                "date": (start + index * HOUR).isoformat(),
                "hour": index % 24 if "powerplantId" in body else f"{index % 24:02}:00",
                "total": totals.get(index, 1.5),
            }
            for index in range((number - 1) * 100, min(number * 100, count))
        ]
        if number * 100 >= count:
            on_last()
        return httpx.Response(200, json={"items": rows, "page": {**body["page"], "total": count}})

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(respond)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
    return calls


def nightly(link: EpiasConnection) -> EpiasCollectionJob:
    return EpiasCollectionJob.objects.get(
        pk__in=night_jobs(link, NEXT_NIGHT),
        target_date=NEXT_NIGHT.astimezone(TIMEZONE).date() - timedelta(days=1),
    )


@pytest.mark.parametrize("cancel", ["bin", "suspend", "reconfigure", "disconnect"])
def test_cancellation_after_final_page_retains_whole_platform_edition(
    monkeypatch: pytest.MonkeyPatch, cancel: str
) -> None:
    system, plant, link = connected(monkeypatch)
    job = nightly(link)

    def revoke() -> None:
        if cancel == "bin":
            trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        elif cancel == "suspend":
            Region.objects.filter(pk=plant.region_id).update(status="suspended")
        elif cancel == "reconfigure":
            Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
        else:
            assert disconnect(plant, system.admin)

    calls = serve(
        monkeypatch, {0: 17.3456, 23: 28.9012}, on_last=lambda: committed_elsewhere(revoke)
    )
    assert not run_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    assert calls == [1]
    assert job.status == "superseded"
    assert not EpiasSnapshot.objects.exists()
    assert retained("17.3456")
    assert retained("28.9012")


@pytest.mark.parametrize(("zone", "skip"), [("Europe/Istanbul", 0), ("UTC", 3)])
def test_settlement_month_retains_full_744_hours_before_clipping_days_1_to_19(
    monkeypatch: pytest.MonkeyPatch, zone: str, skip: int
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system = make_system(approved=True)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    first = MONTH.replace(day=20)
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=first, name="October"),
        Values(100, 130, first),
    )
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(settlement=7001))
    job = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )
    calls = serve(monkeypatch, {96: 19.4567, 456 + skip - 1: 38.9012})
    assert run_admitted_epias_job(job.pk, now=NOW)
    assert calls == list(range(1, 9))
    private = list(EpiasSnapshot.objects.filter(job=job).order_by("target_date"))
    assert [row.target_date for row in private] == [first + timedelta(days=i) for i in range(12)]
    assert all(row.complete for row in private)
    assert sum(len(row.readings) for row in private) == 288 - skip
    assert private[0].readings[0]["hour"] == f"{skip:02}:00"
    assert retained("19.4567")
    assert retained("38.9012")


def test_implausible_energy_retains_platform_edition_and_fails_private_job_with_alarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, link = connected(monkeypatch)
    job = nightly(link)
    account, _ = MarketAccount.objects.update_or_create(
        pk=1, defaults={"last_call": "realtime_generation", "last_call_status": "503"}
    )
    calls = serve(monkeypatch, {10: 1000.01, 11: 3.4567})
    assert not run_epias_job(job.pk, now=NEXT_NIGHT)
    job.refresh_from_db()
    account.refresh_from_db()
    assert calls == [1]
    assert (job.status, job.last_error) == ("failed", "epias_response_changed")
    assert (job.last_call, job.last_call_status) == ("", "")
    assert job.attempt_ended_at is not None
    assert account.lease_token is None
    assert not EpiasSnapshot.objects.exists()
    assert (
        delivery_health(NEXT_NIGHT + timedelta(seconds=5), timedelta(minutes=5)).counts[
            "market_response_changed"
        ]
        == 1
    )
    assert (retained("3.4567"), account.last_call, account.last_call_status) == (True, "", "")


def test_post_commit_interruption_recovers_private_outcome_after_permit_reassignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    other = second_plant(system, monkeypatch)
    job_a = nightly(link)
    job_b = nightly(attach(monkeypatch, other, system.admin, NOW, Meter(8, code=OTHER_CODE)))
    cutoff = job_a.retry_until
    assert cutoff is not None
    origin = time.monotonic()
    elapsed = 0.0
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: origin + elapsed)
    )
    successor: list[UUID] = []

    def reassign() -> None:
        nonlocal elapsed
        elapsed = 360.0
        lease = committed_elsewhere(
            lambda: claim_epias_job(job_b.pk, cutoff - timedelta(minutes=1))
        )
        assert lease is not None
        successor.append(lease.token)

    calls = serve(monkeypatch, {}, on_last=reassign)
    assert not run_epias_job(job_a.pk, now=cutoff - timedelta(minutes=7))
    assert len(successor) == 1
    expire_meter_jobs(cutoff)
    reconcile(cutoff)
    run_epias_job(job_a.pk, now=cutoff)
    job_a.refresh_from_db()
    assert calls == [1]
    assert job_a.attempts == 1
    assert MarketAccount.objects.get(pk=1).lease_token == successor[0]
    assert (job_a.status, job_a.last_error) == ("succeeded", "")
    assert EpiasSnapshot.objects.get(job=job_a).complete


@pytest.mark.parametrize("minutes_left", [60, 11, 6])
def test_lease_loss_before_the_first_page_preserves_the_nightly_retry_window(
    monkeypatch: pytest.MonkeyPatch, minutes_left: int
) -> None:
    system, plant, link = connected(monkeypatch)
    job = nightly(link)
    cutoff = job.retry_until
    assert cutoff is not None
    start = cutoff - timedelta(minutes=minutes_left)
    origin = time.monotonic()
    elapsed = 0.0

    def stall(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        assert str(request.url) == AUTH_URL
        elapsed = 360.0
        return httpx.Response(201, text=TICKET)

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(stall)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: origin + elapsed)
    )
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
    assert not run_epias_job(job.pk, now=start)
    receipt = MeterReceipt.objects.get()
    assert (receipt.outcome, receipt.error_code) == ("interrupted", "market_request_cancelled")
    assert MeterSend.objects.get().call_kind == "sign_in"
    reconcile_completed_meter_jobs(start + timedelta(minutes=6))
    job.refresh_from_db()
    assert job.requirement is not None
    req = job.requirement
    assert req.active_meter_request_id is None
    assert req.attempts == 1
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: start + timedelta(minutes=6))
        status = production_source(plant.pk, access=Member(system.member))
    assert status.connected
    assert status.update_failed is (minutes_left == 6)
    if minutes_left == 6:
        assert (req.status, req.last_error) == ("failed", "retry_window_expired")
        return
    assert req.status == "pending"
    assert req.available_at == min(start + timedelta(minutes=30), cutoff - LEASE_DURATION)
    calls = serve(monkeypatch, {})
    assert run_epias_job(job.pk, now=req.available_at)
    job.refresh_from_db()
    req.refresh_from_db()
    assert (job.status, req.attempts, calls) == ("succeeded", 2, [1])


def test_settlement_lease_loss_between_pages_respects_the_three_attempt_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(7, 99))
    job = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )
    assert job.period_end_day is not None
    month = month_data(EpiasPlant(**job.provider_plant), MONTH, job.period_end_day)
    items = json.loads(month.raw_payload)["items"]
    origin = time.monotonic()
    elapsed = 0.0

    def stall(request: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        page = json.loads(request.content)["page"]
        assert page["number"] == 1
        elapsed += 360
        return httpx.Response(200, json={"items": items[:100], "page": {**page, "total": 744}})

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(stall)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: origin + elapsed)
    )
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
    for attempt in range(1, 4):
        at = NOW + (attempt - 1) * HOUR
        assert not run_admitted_epias_job(job.pk, now=at)
        reconcile_completed_meter_jobs(at + timedelta(minutes=6))
        job.refresh_from_db()
        assert job.requirement is not None
        req = job.requirement
        assert req.attempts == attempt
        assert req.status == ("pending" if attempt < 3 else "failed")
        assert req.active_meter_request_id is None
    assert req.last_error == "retry_window_expired"
    assert not run_admitted_epias_job(job.pk, now=NOW + 3 * HOUR)
    assert MeterReceipt.objects.filter(outcome="interrupted", received_item_count=100).count() == 3
    assert MeterSend.objects.filter(page_number=1).count() == 3
    assert not MeterSend.objects.filter(page_number=2).exists()
    assert not MeterPublication.objects.exists()


def test_failed_directory_check_cannot_date_a_later_settlement_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, link = connected(monkeypatch)
    checked = NEXT_NIGHT + timedelta(days=1)

    class Unavailable:
        def list_settlement_plants(self, *, deadline: float) -> tuple[EpiasPlant, ...]:
            raise EpiasError("epias_request_failed")

    before_checked = link.settlement_checked_at
    monkeypatch.setattr(timezone, "now", lambda: checked)
    assert (
        publish(DirectoryScope.REALTIME, cast(EpiasClient, Meter()), checked).status == "succeeded"
    )
    failed = publish(DirectoryScope.SETTLEMENT, cast(EpiasClient, Unavailable()), checked)
    assert failed.status == "pending"
    assert failed.published_edition is None
    reconcile_market_directory(checked)
    link.refresh_from_db()
    assert link.settlement_plant_id is None
    assert link.settlement_checked_at == before_checked
    matched = checked + 2 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: matched)
    assert (
        publish(DirectoryScope.SETTLEMENT, cast(EpiasClient, _Directory(7, 99)), matched).status
        == "succeeded"
    )
    enriched = attach(monkeypatch, plant, system.admin, matched, Meter(7, 99))
    assert enriched.revision == link.revision
    job = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )
    serve(monkeypatch, {})
    assert run_admitted_epias_job(job.pk, now=matched)
    request = MeterRequest.objects.get()
    assert (request.eic, request.directory_matched_at) == (link.eic, matched)


def test_a_carried_settlement_id_has_no_match_and_is_not_rechecked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.accounts.authorization import Platform
    from pyracast.metering.code_state import plant_code_state
    from pyracast.metering.operations import disconnect_epias

    system, plant = make_plant(monkeypatch)
    attach(monkeypatch, plant, system.admin, NOW, Meter(7, 99))
    replaced = attach(monkeypatch, plant, system.admin, NOW + HOUR, Meter(8))
    assert replaced.settlement_plant_id is None
    attach(monkeypatch, plant, system.admin, NOW + 2 * HOUR, Meter(8, 99))
    assert disconnect_epias(
        plant.pk,
        access=Platform(system.admin),
        expected_version=plant_code_state(plant).version,
    )
    link = attach(monkeypatch, plant, system.admin, NOW + 3 * HOUR, Meter(8))
    assert link.settlement_plant_id == 99
    assert not EpiasCollectionJob.objects.filter(
        connection=link,
        connection_revision=link.revision,
        source_kind="settlement_injection",
    ).exists()
    at = NEXT_NIGHT + timedelta(days=1)

    class Directory:
        def list_plants(self, *, deadline: float) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(8, link.eic, "Solar", "Solar"),)

        def list_settlement_plants(self, *, deadline: float) -> tuple[EpiasPlant, ...]:
            return (EpiasPlant(99, link.eic, "Solar", "Solar"),)

    monkeypatch.setattr(timezone, "now", lambda: at)
    for scope in DirectoryScope:
        assert publish(scope, cast(EpiasClient, Directory()), at).status == "succeeded"
    reconcile_market_directory(at)
    reconcile_market_directory(at)
    assert not DirectoryRefresh.objects.filter(status="pending").exists()
    job = EpiasCollectionJob.objects.get(
        connection=link,
        connection_revision=link.revision,
        target_date=MONTH,
        source_kind="settlement_injection",
    )
    serve(monkeypatch, {})
    assert run_admitted_epias_job(job.pk, now=at + HOUR)
    request = MeterRequest.objects.get()
    # Public acquisition attests requests strictly from the published public directory.
    assert (request.provider_identifier, request.eic, request.directory_matched_at) == (
        99,
        link.eic,
        at,
    )


@pytest.mark.parametrize("stage", ["publication", "projection"])
def test_one_broken_meter_receipt_does_not_block_other_reconciliation(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    _, _, link = connected(monkeypatch)
    first, second = EpiasCollectionJob.objects.filter(connection=link).order_by("requirement_id")[
        :2
    ]
    with monkeypatch.context() as crash:
        crash.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        crash.setattr("pyracast.metering.acquisition._settle_stored", lambda *args: False)
        for job in (first, second):
            assert not collect(job, daily(job))
    assert not MeterPublication.objects.exists()
    assert not EpiasSnapshot.objects.exists()
    later: list[datetime] = []
    at = NOW + HOUR
    failed = False

    def break_first(*args: object, **kwargs: object) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("interrupted write")

    def record_retrospective(moment: datetime, *, admission: object = None) -> None:
        later.append(moment)

    with monkeypatch.context() as fault:
        fault.setattr(
            "pyracast.orchestration.reconcile.reconcile_retrospective", record_retrospective
        )
        if stage == "projection":
            from pyracast.background.clock import Clock
            from pyracast.metering.acquisition import Claim, _settle_stored

            def break_settle(claim: Claim, clock: Clock, stored: MeterReceipt) -> bool:
                break_first()
                return _settle_stored(claim, clock, stored)

            fault.setattr("pyracast.metering.acquisition._settle_stored", break_settle)
        else:
            from pyracast.metering.periods import publish_meter_edition

            def publish(
                edition_id: int, receipt_id: int, now: datetime | None = None
            ) -> MeterPublication:
                break_first()
                return publish_meter_edition(edition_id, receipt_id, now)

            fault.setattr("pyracast.metering.periods.publish_meter_edition", publish)
        with pytest.raises(ItemsFailedError) as error:
            reconcile(at)
    assert error.value.count == 1
    assert later == [at]
    for job in (first, second):
        run_epias_job(job.pk, now=at)
    assert EpiasSnapshot.objects.get(job=second).complete
    assert EpiasSnapshot.objects.filter(job=first).exists() == (stage == "publication")
    reconcile(at + HOUR)
    run_epias_job(first.pk, now=at + HOUR)
    assert EpiasSnapshot.objects.get(job=first).complete
    assert MeterPublication.objects.count() == MeterSend.objects.count() == 2


@pytest.mark.parametrize(
    ("limit", "first_day", "reading", "accepted"),
    [
        (100, MONTH, 1000, True),
        (0, MONTH, 1300, True),
        (0, MONTH, 1300.01, False),
        (100, MONTH.replace(day=2), 46000, True),
    ],
)
def test_the_dated_ceiling_only_limits_the_private_projection(
    monkeypatch: pytest.MonkeyPatch, limit: int, first_day: date, reading: float, accepted: bool
) -> None:
    system, plant, link = connected(monkeypatch)
    record_capacity(
        plant,
        [Row(1, first_day, limit, 130, arrays=(assumed_array_for_mounting("fixed"),))],
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        revision=2,
        recorded_at=NOW,
    )
    job = EpiasCollectionJob.objects.get(connection=link, target_date=MONTH)
    serve(monkeypatch, {10: reading})
    assert run_admitted_epias_job(job.pk, now=NOW) is accepted
    publication = MeterPublication.objects.get()
    assert publication.edition.readings[10]["total_mwh"] == str(reading)
    assert EpiasSnapshot.objects.filter(job=job, meter_publication=publication).exists() is accepted
    job.refresh_from_db()
    assert job.status == ("succeeded" if accepted else "failed")


def test_a_higher_capacity_plant_can_project_the_refused_edition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, link = connected(monkeypatch)
    other = second_plant(system, monkeypatch)
    record_capacity(
        other,
        [Row(1, MONTH, 120, 130, arrays=(assumed_array_for_mounting("fixed"),))],
        actor=system.admin,
        origin=CapacityOrigin.PLATFORM,
        revision=2,
        recorded_at=NOW,
    )
    job = EpiasCollectionJob.objects.get(connection=link, target_date=MONTH)
    calls = serve(monkeypatch, {10: 1000.01})
    assert not run_admitted_epias_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error) == ("failed", "epias_response_changed")
    publication = MeterPublication.objects.get()
    release(monkeypatch, plant, system.admin, NOW + HOUR)
    other_link = attach(monkeypatch, other, system.admin, NOW + 2 * HOUR)
    admitted = EpiasCollectionJob.objects.get(connection=other_link, target_date=MONTH)
    assert run_admitted_epias_job(admitted.pk, now=NOW + 2 * HOUR)
    snapshot = EpiasSnapshot.objects.get()
    assert snapshot.job == admitted
    assert snapshot.meter_publication == publication
    assert snapshot.readings[10]["total_mwh"] == "1000.01"
    assert calls == [1]
    assert publication.edition.receipts.count() == 1


def test_a_repeated_settlement_withdrawal_is_one_notice_and_falls_back_to_realtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(7, 99))
    jobs = EpiasCollectionJob.objects.filter(connection=link, target_date=MONTH)
    realtime = jobs.get(source_kind="realtime_generation")
    settlement = jobs.get(source_kind="settlement_injection")
    assert collect(realtime, daily(realtime, "2"))
    assert settlement.period_end_day is not None
    month = month_data(EpiasPlant(**settlement.provider_plant), MONTH, settlement.period_end_day)
    assert collect(settlement, month)
    edition = MeterEdition.objects.get(product="settlement_injection")
    start = edition.period_start
    hour = start + 10 * HOUR
    at = NOW + 2 * HOUR
    with monkeypatch.context() as interrupted:
        interrupted.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        notice = withdraw(system.admin.pk, edition, at, hour)
        assert withdraw(system.admin.pk, edition, at + HOUR, hour) == notice
    rows, _ = select_plant_meter(plant, start, start + 24 * HOUR, at)
    assert [(row.source, row.energy_mwh) for row in rows] == [
        ("realtime_generation", 2) if index == 10 else ("settlement_injection", 1.5)
        for index in range(24)
    ]


def test_a_settlement_withdrawal_waits_for_the_affected_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(7, 99))
    settlement = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )
    assert settlement.period_end_day is not None
    month = month_data(EpiasPlant(**settlement.provider_plant), MONTH, settlement.period_end_day)
    assert collect(settlement, month)
    edition = MeterEdition.objects.get(product="settlement_injection")
    hour = edition.period_start + 10 * HOUR
    with (
        row_locked_elsewhere(Plant, plant.pk),
        short_lock_timeout(),
        pytest.raises(OperationalError, match="lock timeout"),
    ):
        withdraw(system.admin.pk, edition, NOW, hour)
    assert not MeterWithdrawal.objects.exists()
    assert withdraw(system.admin.pk, edition, NOW, hour)


def reread(job: EpiasCollectionJob, when: datetime) -> EpiasCollectionJob:
    assert job.requirement is not None
    period = job.requirement.period
    MeterRequirement.objects.filter(period=period, status__in=("pending", "running")).update(
        status="superseded"
    )
    key = f"reread:{period.meterrequirement_set.count()}:{when.isoformat()}"
    req = MeterRequirement.objects.create(
        period=period,
        reason="repair",
        check_key=key,
        background=True,
        scheduled_for=when,
        available_at=when,
    )
    return EpiasCollectionJob.objects.create(
        subscription_id=job.subscription_id,
        requirement=req,
        background=True,
        plant_id=job.plant_id,
        connection_id=job.connection_id,
        configuration_id=job.configuration_id,
        connection_revision=job.connection_revision,
        target_date=job.target_date,
        period_end_day=job.period_end_day,
        source_kind=job.source_kind,
        provider_plant=job.provider_plant,
        scheduled_for=when,
        available_at=when,
    )


def daily(job: EpiasCollectionJob, value: str = "1.5", revision: str = "") -> EpiasDay:
    start = day_data(EpiasPlant(**job.provider_plant), job.target_date)
    readings = tuple(replace(row, total=Decimal(value)) for row in start.readings)
    items = [
        {"date": r.timestamp.isoformat(), "hour": r.hour, "total": float(value)} for r in readings
    ]
    return replace(
        start,
        readings=readings,
        raw_payload=json.dumps({"items": items}),
        supplied_revision=revision,
    )


def collect(job: EpiasCollectionJob, data: EpiasDay, at: datetime = NOW) -> bool:
    return run_admitted_epias_job(job.pk, fetch=lambda *_: replace(data, collected_at=at), now=at)


def withdraw(
    actor: int, edition: MeterEdition, when: datetime, start: datetime | None = None
) -> MeterWithdrawal:
    return withdraw_meter_edition(
        actor,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=start or edition.period_start,
        ends_at=start + HOUR if start else edition.period_end,
        notice_reference="notice-790",
        notice_sha256="c" * 64,
        reason="Recalled by operator",
        now=when,
    )


def test_product_namespaces_identity_changes_and_malformed_pages_stay_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    for scope in DirectoryScope:
        assert publish(scope, cast(EpiasClient, _Directory(7, 7)), NOW).status == "succeeded"
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(7, 7))
    realtime = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="realtime_generation"
    )
    settlement = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )
    calls = serve(monkeypatch, {0: 0, 1: 1.2345})
    assert run_admitted_epias_job(realtime.pk, now=NOW)
    assert run_admitted_epias_job(settlement.pk, now=NOW)
    assert calls == [1, *range(1, 9)]
    assert list(MeterSend.objects.order_by("pk").values_list("page_number", flat=True)) == [
        None,
        *calls,
    ]
    assert (
        MeterRequest.objects.filter(
            eic=link.eic, directory_matched_at=NOW, provider_identifier=7
        ).count()
        == 2
    )
    assert set(MeterEdition.objects.values_list("product", flat=True)) == {
        "realtime_generation",
        "settlement_injection",
    }
    assert not {"eic", "directory_matched_at", "directory_edition_ref"} & {
        f.name for f in MeterEdition._meta.fields
    }
    edition = MeterEdition.objects.get(product="settlement_injection")
    assert edition.period_complete
    assert (
        len(edition.readings)
        == len(edition.raw_items)
        == edition.reported_hours
        == edition.expected_hours
        == 744
    )
    assert len(edition.day_completeness) == 31
    assert all(
        day == {"expected_hours": 24, "reported_hours": 24, "complete": True}
        for day in edition.day_completeness.values()
    )
    assert edition.readings[0]["total_mwh"] == "0"
    assert edition.readings[1]["total_mwh"] == "1.2345"
    receipt = edition.receipts.get()
    assert receipt.page_count == 8
    assert receipt.received_item_count == 744
    assert receipt.total_bytes == sum(page["body_bytes"] for page in receipt.pages) > 0
    assert all(len(page["body_sha256"]) == 64 for page in receipt.pages)
    assert EpiasSnapshot.objects.filter(meter_publication=edition.publication).count() == 31

    from pyracast.metering.directory_models import DirectoryHead
    from pyracast.metering.models import EpiasMeterEvidence

    DirectoryHead.objects.filter(scope=DirectoryScope.SETTLEMENT).update(current_edition=None)
    EpiasConnection.objects.filter(pk=link.pk).update(revision=2, settlement_plant_id=99)
    link.refresh_from_db()
    rev2 = seed_revision(
        connection=link,
        revision=2,
        meter_period_start=2,
        code_run_start=1,
        provider_plant_id=link.provider_plant_id,
        eic=link.eic,
        connected_at=NOW + HOUR,
    )
    changed = reread(settlement, NOW + HOUR)
    changed.connection_revision = 2
    changed.provider_plant = {**changed.provider_plant, "id": 99}
    changed.save()
    from tests.support.meter_acquisition import bind_projection

    bind_projection(changed)

    def replace_identity() -> None:
        stamp = NOW + HOUR + timedelta(seconds=1)
        EpiasMeterEvidence.objects.create(
            connection=link,
            connection_revision=rev2,
            source="scheduled_settlement",
            entry_kind="update",
            outcome="absent",
            settlement_plant_id=99,
            observed_at=stamp,
            effective_at=stamp,
            known_at=stamp,
        )

    serve(monkeypatch, {}, on_last=lambda: committed_elsewhere(replace_identity))
    assert not run_admitted_epias_job(changed.pk, now=NOW + HOUR)
    assert MeterRequest.objects.get(provider_identifier=99).eic == ""
    assert MeterEdition.objects.get(provider_identifier=99).period_complete
    assert not EpiasSnapshot.objects.filter(job=changed).exists()
    changed.refresh_from_db()
    assert changed.status == "superseded"

    verified = NOW + 2 * HOUR
    monkeypatch.setattr(timezone, "now", lambda: verified)
    assert (
        publish(DirectoryScope.SETTLEMENT, cast(EpiasClient, _Directory(7, 99)), verified).status
        == "succeeded"
    )
    attach(monkeypatch, plant, system.admin, verified, Meter(7, 99))
    serve(monkeypatch, {})
    confirmed = EpiasCollectionJob.objects.get(
        connection=link,
        target_date=MONTH,
        status="pending",
        source_kind="settlement_injection",
    )
    assert run_admitted_epias_job(confirmed.pk, now=verified)
    same = MeterEdition.objects.get(provider_identifier=99)
    assert list(
        same.receipts.order_by("pk").values_list("request__eic", "request__directory_matched_at")
    ) == [("", None)]
    assert run_admitted_epias_job(
        reread(confirmed, verified + timedelta(minutes=1)).pk, now=verified + timedelta(minutes=1)
    )
    assert list(
        same.receipts.order_by("pk").values_list("request__eic", "request__directory_matched_at")
    ) == [("", None), (link.eic, verified)]
    withdraw(system.admin.pk, same, verified + HOUR, same.period_start)
    link.refresh_from_db()
    monkeypatch.setattr(timezone, "now", lambda: verified + 2 * HOUR)
    repair_jobs(link, NEXT_NIGHT)


@pytest.mark.parametrize("interrupted", [False, True])
def test_unfinished_second_page_cannot_publish(
    monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(settlement=7))
    job = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        if body["page"]["number"] == 2:
            if interrupted:
                raise httpx.ReadTimeout("lost page")
            return httpx.Response(200, json={"items": [], "page": {**body["page"], "total": 100}})
        start = datetime.fromisoformat(body["startDate"])
        rows = [
            {"date": (start + i * HOUR).isoformat(), "hour": i % 24, "total": 1} for i in range(100)
        ]
        return httpx.Response(200, json={"items": rows, "page": {**body["page"], "total": 744}})

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(respond)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
    assert not run_admitted_epias_job(job.pk, now=NOW)
    receipt = MeterReceipt.objects.get()
    assert receipt.edition is None
    assert receipt.outcome == ("interrupted" if interrupted else "invalid_response")
    assert receipt.page_count == (1 if interrupted else 2)
    assert receipt.received_item_count == 100
    assert MeterSend.objects.count() == 3
    assert not MeterPublication.objects.exists()
    assert not MeterEdition.objects.exists()


def test_edition_deduplication_correction_conflict_quarantine_and_uncertain_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("target_date")
    assert collect(job, daily(job, "1.50000", "v1"))
    assert collect(reread(job, NOW + HOUR), daily(job, "1.5", "v1"), NOW + HOUR)
    original = MeterEdition.objects.get()
    assert original.edition_key == "supplied:v1"
    assert original.receipts.count() == 2
    assert MeterPublication.objects.count() == 1
    conflict = reread(job, NOW + 2 * HOUR)
    assert not collect(conflict, daily(job, "2", "v1"), NOW + 2 * HOUR)
    conflict.refresh_from_db()
    assert conflict.requirement is not None
    req = conflict.requirement
    assert (req.status, req.last_error, req.last_call, req.last_call_status) == (
        "failed",
        "response_changed",
        "",
        "",
    )
    assert conflict.status == "superseded"
    receipt = MeterReceipt.objects.get(outcome="quarantined_conflict")
    assert receipt.conflicting_edition == original
    assert receipt.candidate_readings is not None
    assert receipt.candidate_readings[0]["total_mwh"] == "2"
    assert not EpiasSnapshot.objects.filter(job=conflict).exists()
    assert collect(reread(job, NOW + 3 * HOUR), daily(job, "2", "v2"), NOW + 3 * HOUR)
    assert MeterEdition.objects.count() == MeterPublication.objects.count() == 2

    def crash(*_: object) -> EpiasDay:
        raise SystemExit

    interrupted = reread(job, NOW + 4 * HOUR)
    with pytest.raises(SystemExit):
        run_admitted_epias_job(interrupted.pk, fetch=crash, now=NOW + 4 * HOUR)
    assert MeterSend.objects.filter(request__receipt__isnull=True).count() == 1
    assert MeterReceipt.objects.count() == 4
    assert canonical_decimal(Decimal("-0.000")) == "0"
    assert canonical_decimal(Decimal("1.0100E-8")) == "0.0000000101"


@pytest.mark.parametrize("stamped", [True, False])
def test_complete_to_partial_and_empty_rereads_quarantine_without_withdrawal(
    monkeypatch: pytest.MonkeyPatch, stamped: bool
) -> None:
    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("target_date")
    full = daily(job)
    with monkeypatch.context() as interrupted:
        if not stamped:
            interrupted.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
            interrupted.setattr("pyracast.metering.acquisition._settle_stored", lambda *args: False)
        assert collect(job, full) == stamped
    assert MeterPublication.objects.count() == int(stamped)
    original = MeterEdition.objects.get()
    for index, count in enumerate((1, 0), 1):
        at = NOW + index * HOUR
        data = replace(
            full,
            readings=full.readings[:count],
            raw_payload=json.dumps({"items": json.loads(full.raw_payload)["items"][:count]}),
        )
        if stamped:
            assert not collect(reread(job, at), data, at)
        else:
            from uuid import uuid4

            assert job.requirement is not None
            from pyracast.metering.acquisition import _bind_request

            probe = _bind_request(job.requirement, at, eic="", matched_at=None, edition_ref="")
            assert store_answer(probe.pk, uuid4(), at, data).outcome == "quarantined_destructive"
        assert (
            MeterReceipt.objects.filter(
                outcome="quarantined_destructive", conflicting_edition=original
            ).count()
            == index
        )
        assert MeterPublication.objects.count() == int(stamped)
    assert not MeterWithdrawal.objects.exists()
    assert MeterEdition.objects.count() == 1
    reconcile_pending_meter_publications(NOW + 3 * HOUR)
    reconcile_completed_meter_jobs(NOW + 3 * HOUR)
    assert collect(reread(job, NOW + 4 * HOUR), daily(job, "3"), NOW + 4 * HOUR)
    assert MeterPublication.objects.count() == 2


@pytest.mark.parametrize(
    "outcome",
    ["success", "refused", "superseded", "rollback", "throttled", "credentials", "transport"],
)
def test_receipt_recovery_survives_an_interrupted_private_commit(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    system, _, link = connected(monkeypatch)
    job = nightly(link)

    def answer(identity: EpiasPlant, day: date) -> EpiasDay:
        if outcome == "throttled":
            raise EpiasError(
                "epias_request_failed",
                call=EpiasCall.REALTIME_GENERATION,
                http_status=429,
                retry_after_seconds=600,
            )
        if outcome == "credentials":
            raise EpiasCredentialsError(
                "epias_credentials_rejected", call=EpiasCall.SIGN_IN, http_status=401
            )
        if outcome == "transport":
            raise EpiasError(
                "epias_request_failed", call=EpiasCall.REALTIME_GENERATION, transport="network"
            )
        return daily(job, "1001" if outcome == "refused" else "2")

    def stop(*args: object, **kwargs: object) -> EpiasDay:
        raise SystemExit

    with monkeypatch.context() as crash:
        crash.setattr(
            "pyracast.plants.stop_checks.readings_arrived"
            if outcome == "rollback"
            else "pyracast.metering.acquisition._settle_stored",
            stop,
        )
        with pytest.raises(SystemExit):
            run_epias_job(job.pk, now=NEXT_NIGHT, fetch=answer)
    job.refresh_from_db()
    assert job.requirement is not None
    req = job.requirement
    if outcome != "rollback":
        assert req.active_meter_request_id is not None
        assert req.lease_token is not None
        receipt = MeterReceipt.objects.get()
        assert (
            store_answer(req.active_meter_request_id, req.lease_token, NEXT_NIGHT, daily(job))
            == receipt
        )
    else:
        receipt = MeterReceipt.objects.get()
    assert not EpiasSnapshot.objects.exists()
    assert MarketAccount.objects.get().lease_token is None
    if outcome == "superseded":
        Region.objects.filter(pk=system.region.pk).update(status="suspended")
    at = NEXT_NIGHT + LEASE_DURATION + timedelta(seconds=1)
    assert run_epias_job(job.pk, now=at, fetch=stop) == (outcome in ("success", "rollback"))
    job = EpiasCollectionJob.objects.get(pk=job.pk)
    req.refresh_from_db()
    assert req.active_meter_request_id is None
    assert (
        MeterRequest.objects.count()
        == MeterSend.objects.count()
        == MeterReceipt.objects.count()
        == 1
    )
    assert req.attempts == (0 if outcome in ("throttled", "credentials") else 1)
    if outcome == "refused":
        assert (job.status, job.last_error) == ("failed", "epias_response_changed")
        assert delivery_health(at, timedelta(minutes=5)).counts["market_response_changed"] == 1
    elif outcome == "superseded":
        assert job.status == "superseded"
    elif outcome in ("success", "rollback"):
        assert EpiasSnapshot.objects.get().complete
        assert job.status == "succeeded"
    else:
        assert req.status == "pending"
        assert (
            req.last_call_status
            == {"throttled": "429", "credentials": "401", "transport": "network"}[outcome]
        )
        assert (req.last_call, req.last_call_status) == (receipt.call_name, receipt.call_status)


def test_partial_data_and_rate_limit_retries_clear_active_request_reclaim_and_expire_at_nine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    job = nightly(link)
    other = second_plant(system, monkeypatch)
    neighbor = nightly(attach(monkeypatch, other, system.admin, NOW, Meter(8, code=OTHER_CODE)))

    def partial(identity: EpiasPlant, day: date) -> EpiasDay:
        data = day_data(identity, day)
        return replace(data, readings=data.readings[:1])

    def limited(identity: EpiasPlant, day: date) -> EpiasDay:
        raise EpiasError(
            "epias_request_failed",
            http_status=429,
            call=EpiasCall.REALTIME_GENERATION,
            retry_after_seconds=60,
        )

    for fetch in [partial, limited, partial]:
        assert job.requirement is not None
        req = MeterRequirement.objects.filter(
            period_id=job.requirement.period_id, status="pending"
        ).latest("pk")
        with monkeypatch.context() as client:
            client.setattr(acquisition, "get_epias_client", functools.partial(FixtureMeter, fetch))
            acquisition.acquire_meter_period(
                req.pk, admit=allow_background_production, now=req.available_at
            )
        req.refresh_from_db()
        assert req.active_meter_request_id is None
        if fetch is limited:
            assert req.status == "pending"
            assert req.attempts == 0
            assert run_epias_job(neighbor.pk, now=req.available_at, fetch=day_data)
            assert EpiasSnapshot.objects.get(job=neighbor).complete
        else:
            assert req.status == "completed_partial"
            assert req.attempts == 1
    assert list(MeterReceipt.objects.order_by("pk").values_list("outcome", flat=True)) == [
        "admitted",
        "rate_limited",
        "admitted",
        "admitted",
    ]
    assert MeterRequest.objects.count() == MeterSend.objects.count() == 4
    assert MeterRequest.objects.filter(provider_identifier=link.provider_plant_id).count() == 3
    assert job.retry_until is not None
    assert job.requirement is not None
    expire_meter_jobs(job.retry_until)
    final_req = MeterRequirement.objects.filter(period_id=job.requirement.period_id).latest("pk")
    assert (final_req.status, final_req.last_error) == ("failed", "retry_window_expired")


def test_confirmed_withdrawal_masks_effective_readers_and_preserves_historical_issue_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.weather_history_eligibility import (
        MeterEvidenceWindow,
        batched_meter_evidence,
    )

    system, plant, link = connected(monkeypatch)
    day = date(2026, 10, 10)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=day)
    assert collect(job, daily(job, "1"))
    second = reread(job, NOW + HOUR)
    assert collect(second, daily(job, "2"), NOW + HOUR)
    first, new = MeterEdition.objects.order_by("pk")
    at = NOW + 2 * HOUR
    hour = new.period_start + 10 * HOUR
    end = new.period_end
    start = new.period_start

    def values(
        when: datetime, ids: list[int] | None = None, notices: list[int] | None = None
    ) -> list[float]:
        rows, _ = select_plant_meter(
            plant, start, end, when, snapshot_ids=ids, meter_withdrawal_ids=notices
        )
        return [row.energy_mwh for row in rows]

    assert values(at) == [2] * 24
    with pytest.raises(PermissionError):
        withdraw(system.member.pk, new, at, hour)
    notice = withdraw(system.admin.pk, new, at, hour)
    assert withdraw(system.admin.pk, new, at + HOUR, hour) == notice
    assert notice.effective_at == at
    assert values(at - timedelta(microseconds=1)) == [2] * 24
    expected = [2] * 10 + [1] + [2] * 13
    assert values(at) == expected
    from pyracast.plants.measurement_policy import LEGACY_MEASUREMENT_POLICY

    legacy, _ = select_plant_meter(plant, start, end, at, policy=LEGACY_MEASUREMENT_POLICY)
    assert [row.energy_mwh for row in legacy] == expected
    pinned = [EpiasSnapshot.objects.get(job=second).pk]
    assert values(at, pinned, []) == [2] * 24
    assert values(at, pinned, [notice.pk]) == [2] * 23
    assert list(sorted(meter_hours_by_source(plant, start, end, at).provisional.items()))[10] == (
        hour,
        1,
    )
    assert stored_meter_hours(link, EpiasSourceKind.REALTIME_GENERATION, day, day, at)[hour] == 1
    assert collect(reread(job, at + HOUR), daily(job, "3"), at + HOUR)
    assert values(at) == expected
    assert values(at + 2 * HOUR) == [3] * 24
    third = MeterEdition.objects.latest("pk")
    config = job.configuration
    window = MeterEvidenceWindow(config.pk, config.measurement_basis, day, day, start, end)

    def evidence(when: datetime) -> frozenset[date]:
        return batched_meter_evidence({plant.pk: window}, when, {plant.pk: plant})[
            plant.pk
        ].expected

    assert evidence(at + 2 * HOUR) == {day}
    assert connection_reading_days(link, at + 2 * HOUR) == {day}
    monkeypatch.setattr(timezone, "now", lambda: at + 3 * HOUR)
    for edition in [first, new, third]:
        withdraw(system.admin.pk, edition, at + 3 * HOUR)
    assert evidence(at + 3 * HOUR) == set()
    assert connection_reading_days(link, at + 3 * HOUR) == set()
    assert not values(at + 3 * HOUR)
    ids = repair_jobs(link, NEXT_NIGHT)
    repair = EpiasCollectionJob.objects.get(pk__in=ids, target_date=day)
    assert repair.requirement_id is not None
    fail_meter_requirements(
        MeterRequirement.objects.filter(reason="nightly", status="pending"),
        now=NEXT_NIGHT,
        mode="sent_failure",
        extra_live_due=lambda *_: False,
        competing=[(METER, repair.requirement_id)],
        expect_next=(METER, repair.requirement_id),
    )
    nightly_reqs = list(MeterRequirement.objects.filter(reason="nightly"))
    assert nightly_reqs
    assert all(nightly.status == "failed" for nightly in nightly_reqs)
    assert all(
        MeterTransmission.objects.filter(requirement=nightly, status="settled").exists()
        for nightly in nightly_reqs
    )
    winner = leading(NEXT_NIGHT)
    assert winner is not None
    assert (winner.kind, winner.work_id) == (METER, repair.requirement_id)
    assert not collect(repair, daily(job, "3"), NEXT_NIGHT)
    repair.refresh_from_db()
    assert repair.status == "superseded"
    assert not EpiasSnapshot.objects.filter(job=repair).exists()
    assert repair.requirement_id is not None
    req = MeterRequirement.objects.select_related("receipt", "period").get(pk=repair.requirement_id)
    assert req.status == "completed"
    assert req.receipt is not None
    assert (req.receipt.outcome, req.receipt.edition_id) == ("admitted", third.pk)
    assert req.period.repair_nights_used == 0
    assert MeterEdition.objects.count() == 3
    assert not values(NEXT_NIGHT + HOUR)
    following = repair_jobs(link, NEXT_NIGHT + 24 * HOUR)
    assert not EpiasCollectionJob.objects.filter(pk__in=following, target_date=day).exists()


def test_an_unread_negative_hour_does_not_replace_a_withdrawn_hour_again_and_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    day = date(2026, 10, 10)
    job = EpiasCollectionJob.objects.get(connection=link, target_date=day)
    earlier = daily(job, "1")
    readings = list(earlier.readings)
    readings[10] = replace(readings[10], total=Decimal("-0.6"))
    collect(job, replace(earlier, readings=tuple(readings)))
    assert collect(reread(job, NOW + HOUR), daily(job, "2"), NOW + HOUR)
    first, newer = EpiasSnapshot.objects.filter(target_date=day).order_by("pk")
    assert (first.complete, newer.complete) == (False, True)
    edition = MeterEdition.objects.latest("pk")
    at = NOW + 2 * HOUR
    withdraw(system.admin.pk, edition, at, edition.period_start + 10 * HOUR)
    assert job.subscription is not None
    for sweep in range(2):
        reconcile_projections(job.subscription.collection_id, at + sweep * HOUR)
        assert not EpiasCollectionJob.objects.filter(target_date=day, status="pending").exists()


def test_platform_tables_are_immutable_in_postgresql_and_diagnostics_write_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("target_date")
    assert collect(job, daily(job))
    edition = MeterEdition.objects.get()
    start = edition.period_start
    args = [
        "withdraw_meter_edition",
        "--username",
        system.admin.username,
        "--edition-id",
        str(edition.pk),
        "--expected-content-sha256",
        edition.content_sha256,
        "--starts-at",
        start.isoformat(),
        "--ends-at",
        (start + HOUR).isoformat(),
        "--notice-reference",
        "R1",
        "--notice-sha256",
        "e" * 64,
        "--reason",
        "Withdrawn",
    ]
    call_command(*args)
    call_command(*args)
    assert MeterWithdrawal.objects.get().effective_at == NOW
    with pytest.raises(CommandError):
        call_command(*args, "--effective-at", start.isoformat())
    for flag, value in [
        ("--expected-content-sha256", "a" * 64),
        ("--notice-reference", " "),
        ("--notice-sha256", "xxx"),
        ("--starts-at", start.replace(tzinfo=None).isoformat()),
        ("--ends-at", (start - HOUR).isoformat()),
        ("--starts-at", (start - HOUR).isoformat()),
    ]:
        with pytest.raises(CommandError):
            call_command(*args, flag, value)
    for model in (
        MeterRequest,
        MeterSend,
        MeterEdition,
        MeterPublication,
        MeterReceipt,
        MeterWithdrawal,
    ):
        table = sql.Identifier(model._meta.db_table)
        for query in (sql.SQL("UPDATE {} SET id=id"), sql.SQL("DELETE FROM {}")):
            with (
                pytest.raises(IntegrityError) as error,
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(query.format(table))
            assert getattr(error.value.__cause__, "sqlstate", None) == "23514"
    for invalid in [start - HOUR, start + timedelta(seconds=1)]:
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            MeterWithdrawal.objects.create(
                edition=edition,
                starts_at=invalid,
                ends_at=start + HOUR,
                notice_reference="R2",
                notice_sha256="d" * 64,
                reason="Withdrawn",
                recorded_by=system.admin,
                effective_at=NOW,
            )
        assert getattr(error.value.__cause__, "sqlstate", None) == "23514"


def test_purge_while_the_final_settlement_page_arrives_leaves_only_platform_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.trash import purge_expired

    system, plant = make_plant(monkeypatch)
    link = attach(monkeypatch, plant, system.admin, NOW, Meter(settlement=7))
    job = EpiasCollectionJob.objects.get(
        connection=link, target_date=MONTH, source_kind="settlement_injection"
    )

    def erase() -> None:
        trash_region(Member(system.member), system.tenant.pk, plant.region_id)
        assert purge_expired(NOW + timedelta(days=31))["plants"] == 1

    calls = serve(
        monkeypatch, {0: 17.3456, 743: 28.9012}, on_last=lambda: committed_elsewhere(erase)
    )
    assert not run_admitted_epias_job(job.pk, now=NOW)
    assert calls == list(range(1, 9))
    assert not EpiasCollectionJob.objects.exists()
    assert not EpiasSnapshot.objects.exists()
    publication = MeterPublication.objects.get()
    assert publication.edition.readings[0]["total_mwh"] == "17.3456"
    assert publication.edition.readings[-1]["total_mwh"] == "28.9012"
    assert publication.receipt.page_count == 8
    assert MeterSend.objects.count() == 9


@pytest.mark.parametrize("number", ["1.234567890123456789", "1e-10000"])
def test_wire_numbers_cannot_silently_round_or_underflow(
    monkeypatch: pytest.MonkeyPatch, number: str
) -> None:
    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("target_date")

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        body = json.loads(request.content)
        row = {"date": body["startDate"], "hour": "00:00", "total": "wire"}
        encoded = json.dumps({"items": [row], "page": {**body["page"], "total": 1}})
        return httpx.Response(200, text=encoded.replace('"wire"', number))

    client = EpiasClient(
        httpx.Client(transport=httpx.MockTransport(respond)), username=USERNAME, password=PASSWORD
    )
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: client)
    assert not run_admitted_epias_job(job.pk, now=NOW)
    receipt = MeterReceipt.objects.get()
    if number == "1e-10000":
        assert receipt.outcome == "invalid_response"
        assert receipt.error_code == "invalid_epias_energy"
        assert not MeterEdition.objects.exists()
    else:
        edition = MeterEdition.objects.get()
        assert edition.readings[0]["total_mwh"] == edition.raw_items[0]["total"] == number
        assert edition.readings[0]["total_present"]
        assert not edition.readings[0]["sun_present"]


@pytest.mark.parametrize("background", [True, False])
def test_racing_recovery_cannot_reclaim_a_completed_request(
    monkeypatch: pytest.MonkeyPatch, background: bool
) -> None:
    from pyracast.metering import acquisition

    _, _, link = connected(monkeypatch)
    if background:
        job = EpiasCollectionJob.objects.filter(connection=link).earliest("pk")
        when = NOW
    else:
        job = nightly(link)
        when = NEXT_NIGHT
    with monkeypatch.context() as interrupted:
        interrupted.setattr(acquisition, "_settle_stored", lambda *args: False)
        assert not collect(job, daily(job), when)
    at = when + HOUR
    assert claim_epias_job(job.pk, at) is None
    assert MeterRequest.objects.count() == 1
    claim = acquisition._claim_requirement_recovery

    def compete(req_id: int, when: datetime) -> tuple[acquisition.Claim, MeterReceipt] | None:
        monkeypatch.setattr(acquisition, "_claim_requirement_recovery", claim)
        assert run_epias_job(job.pk, now=when)
        return claim(req_id, when)

    monkeypatch.setattr(acquisition, "_claim_requirement_recovery", compete)
    reconcile_completed_meter_jobs(at)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.attempts == 1
    assert EpiasSnapshot.objects.filter(job=job).count() == 1
    assert MeterSend.objects.count() == 1


@pytest.mark.parametrize("error", [OSError("private diagnostic"), EpiasError("private diagnostic")])
def test_acquisition_before_operation_and_transport_failure_never_supply_private_hours(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    from pyracast.metering.period_store import period_data

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("pk")
    job.target_date = job.configuration.production_start - timedelta(days=1)
    job.save(update_fields=("target_date",))
    assert job.requirement is not None
    MeterPeriod.objects.filter(pk=job.requirement.period_id).update(
        period_start=job.target_date, period_end=job.target_date
    )
    assert not collect(job, daily(job))
    job.refresh_from_db()
    assert job.status == "superseded"
    assert MeterEdition.objects.get().period_complete

    def fail(*_: object) -> EpiasDay:
        raise error

    followup = reread(job, NOW + HOUR)
    assert not run_admitted_epias_job(followup.pk, now=NOW + HOUR, fetch=fail)
    receipt = MeterReceipt.objects.get(outcome="transport_failed")
    assert not receipt.error_code
    with pytest.raises(ValueError, match="no period data"):
        period_data(receipt, EpiasPlant(**job.provider_plant))
    assert not EpiasSnapshot.objects.exists()


def test_a_null_hour_can_be_filled_and_a_withdrawn_hour_can_be_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).earliest("pk")
    full = daily(job)
    first, second = full.readings[:2]
    items = json.loads(full.raw_payload)["items"]
    items[0]["total"] = None
    partial = replace(
        full,
        readings=(replace(first, total=None), second),
        raw_payload=json.dumps({"items": items[:2]}),
    )
    assert not collect(job, partial)
    edition = MeterEdition.objects.get()
    assert edition.readings[0]["total_present"]
    assert edition.readings[0]["total_mwh"] is None
    withdraw(system.admin.pk, edition, NOW + HOUR, second.period_start)
    replacement = replace(
        full,
        readings=(first,),
        raw_payload=json.dumps({"items": json.loads(full.raw_payload)["items"][:1]}),
    )
    assert not collect(reread(job, NOW + 2 * HOUR), replacement, NOW + 2 * HOUR)
    assert MeterEdition.objects.count() == 2
    assert MeterReceipt.objects.filter(outcome="admitted").count() == 2


def test_recovered_meter_publication_is_immediately_ready_for_same_cycle_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.jobs import pending_epias_ids
    from pyracast.metering.periods import publish_meter_edition

    _, _, link = connected(monkeypatch)
    job = EpiasCollectionJob.objects.filter(connection=link).order_by("requirement_id").first()
    assert job is not None
    with monkeypatch.context() as crash:
        crash.setattr(transaction, "on_commit", lambda *args, **kwargs: None)
        crash.setattr("pyracast.metering.acquisition._settle_stored", lambda *args: False)
        assert not collect(job, daily(job))
    assert not MeterPublication.objects.exists()

    at = NOW + HOUR
    origin = time.monotonic()
    elapsed = 0.0
    monkeypatch.setattr(
        "pyracast.background.clock.time", SimpleNamespace(monotonic=lambda: origin + elapsed)
    )

    def slow_publish(
        edition_id: int, receipt_id: int, now: datetime | None = None
    ) -> MeterPublication:
        nonlocal elapsed
        elapsed += 1.0
        return publish_meter_edition(edition_id, receipt_id, now)

    with monkeypatch.context() as slow:
        slow.setattr("pyracast.metering.periods.publish_meter_edition", slow_publish)
        reconcile_completed_meter_jobs(at)

    # Reconciliation at ``at`` must not push the projection's available_at past ``at``.
    assert job.pk in pending_epias_ids(at)
    assert run_epias_job(job.pk, now=at)
    assert EpiasSnapshot.objects.get(job=job).complete
