import json
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from django.db import connection
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.authorization import Member
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient
from pyracast.metering.jobs import claim_epias_job, expire_meter_jobs, run_epias_job
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasSnapshot,
    MarketAccount,
)
from pyracast.metering.scheduler import enqueue_connection
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.reconcile import reconcile
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.trash import trash_region
from tests.support.concurrency import committed_elsewhere
from tests.support.domain import NOW, make_system
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.meter_periods import OTHER_CODE, Meter, attach, second_plant
from tests.support.metering import NEXT_NIGHT, connected, disconnect, run_admitted_epias_job

pytestmark = pytest.mark.django_db(transaction=True)

MONTH = date(2026, 10, 1)
HOUR = timedelta(hours=1)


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
    monkeypatch.setattr("pyracast.metering.jobs.get_epias_client", lambda: client)
    return calls


def nightly(link: EpiasConnection) -> EpiasCollectionJob:
    return EpiasCollectionJob.objects.get(
        pk__in=enqueue_connection(link, NEXT_NIGHT),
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
