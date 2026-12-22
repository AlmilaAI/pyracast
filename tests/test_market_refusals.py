import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from itertools import pairwise

import httpx
import pytest

from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient
from pyracast.metering import client as market_client
from pyracast.metering.models import EpiasCollectionJob, MeterRequirement
from pyracast.metering.requirements import schedule_night
from pyracast.metering.scheduler import enqueue_due_epias_jobs
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.metering import NEXT_NIGHT, connected, run_admitted_epias_job
from tests.test_market_response_changes import meter_rows, pages

pytestmark = pytest.mark.django_db(transaction=True)


class Exchange:
    """The process client against a market that refuses the first sign-in or the first reading."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, sign_in: int = 0, reading: int = 0):
        self.sign_in, self.reading = sign_in, reading
        self.refuses_readings = False
        self.sent: list[str] = []
        self.elapsed = 0.0
        monkeypatch.setattr(time, "monotonic", lambda: self.elapsed)
        self.day = NEXT_NIGHT.astimezone(TIMEZONE).date() - timedelta(days=1)
        monkeypatch.setattr(
            market_client,
            "build_epias_client",
            lambda: EpiasClient(
                httpx.Client(transport=httpx.MockTransport(self.handle)),
                username=USERNAME,
                password=PASSWORD,
            ),
        )

    def handle(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            self.sent.append("sign_in")
            status, self.sign_in = self.sign_in, 0
            return httpx.Response(status) if status else httpx.Response(201, text=TICKET)
        self.sent.append("reading")
        status = self.reading
        if not self.refuses_readings:
            self.reading = 0
        return httpx.Response(status) if status else pages(meter_rows(self.day))(request)


@pytest.fixture(autouse=True)
def fresh_process_client() -> Iterator[None]:
    market_client._cached_client.cache_clear()
    yield
    market_client._cached_client.cache_clear()


def yesterdays_job(monkeypatch: pytest.MonkeyPatch) -> EpiasCollectionJob:
    connected(monkeypatch)
    jobs = enqueue_due_epias_jobs(now=NEXT_NIGHT)
    return EpiasCollectionJob.objects.get(
        pk__in=jobs, target_date=NEXT_NIGHT.astimezone(TIMEZONE).date() - timedelta(days=1)
    )


def requirement(job: EpiasCollectionJob) -> MeterRequirement:
    assert job.requirement_id
    return MeterRequirement.objects.get(pk=job.requirement_id)


@pytest.mark.parametrize("status", [401, 403])
def test_collection_resumes_after_one_refused_sign_in(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    exchange = Exchange(monkeypatch, sign_in=status)
    job = yesterdays_job(monkeypatch)
    now = NEXT_NIGHT
    tries = []
    while (req := requirement(job)).status == "pending":
        at = max(now, req.available_at)
        exchange.elapsed += (at - now).total_seconds()
        now = at
        run_admitted_epias_job(job.pk, now=now)
        tries.append(now.astimezone(TIMEZONE).strftime("%H:%M"))
        if len(tries) > 60:
            break
    req = requirement(job)
    assert (req.status, exchange.sent.count("sign_in")) == ("completed", 2)


@pytest.mark.parametrize("status", [400, 403, 404])
def test_yesterday_is_asked_for_again_after_one_refused_reading(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    exchange = Exchange(monkeypatch, reading=status)
    job = yesterdays_job(monkeypatch)
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    refused = requirement(job)
    later = NEXT_NIGHT + timedelta(minutes=30)
    exchange.elapsed = 1800
    schedule_night(refused.period.collection_id, later)
    enqueue_due_epias_jobs(now=later)
    run_admitted_epias_job(job.pk, now=later)
    assert (refused.status, requirement(job).status) == ("pending", "completed")
    assert exchange.sent.count("reading") == 2


@pytest.mark.parametrize(("days_back", "last_try", "tries"), [(1, "08:55", 13), (2, "04:00", 3)])
def test_a_refused_reading_is_asked_for_half_hourly_within_its_window(
    monkeypatch: pytest.MonkeyPatch,
    retry_jitter: Callable[[int], None],
    days_back: int,
    last_try: str,
    tries: int,
) -> None:
    retry_jitter(0)
    exchange = Exchange(monkeypatch, reading=404)
    exchange.refuses_readings = True
    yesterday = yesterdays_job(monkeypatch)
    job = EpiasCollectionJob.objects.get(
        requirement__retry_until__isnull=False,
        source_kind="realtime_generation",
        target_date=yesterday.target_date - timedelta(days=days_back - 1),
    )
    MeterRequirement.objects.exclude(pk=requirement(job).pk).update(status="superseded")
    asked = []
    while (req := requirement(job)).status == "pending":
        now = max(NEXT_NIGHT, req.available_at)
        exchange.elapsed = (now - NEXT_NIGHT).total_seconds()
        run_admitted_epias_job(job.pk, now=now)
        asked.append(now.astimezone(TIMEZONE))
    assert req.status == "failed"
    assert len(asked) == exchange.sent.count("reading") == tries
    waits = [later - earlier for earlier, later in pairwise(asked[:-1])]
    assert min(waits) >= timedelta(minutes=30)
    assert f"{asked[-1]:%H:%M}" == last_try


def test_a_refused_reading_without_a_deadline_waits_for_its_repair_night(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exchange = Exchange(monkeypatch, reading=404)
    job = yesterdays_job(monkeypatch)
    MeterRequirement.objects.filter(pk=requirement(job).pk).update(retry_until=None)
    assert not run_admitted_epias_job(job.pk, now=NEXT_NIGHT)
    assert requirement(job).status == "failed"
    assert exchange.sent.count("reading") == 1
