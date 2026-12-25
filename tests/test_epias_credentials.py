import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import httpx
import pytest
from django.conf import LazySettings

from pyracast.background.clock import Clock
from pyracast.epias import AUTH_URL, EpiasClient, EpiasError
from pyracast.metering import client
from pyracast.metering.acquisition import expire_requirements
from pyracast.metering.jobs import pending_epias_ids
from pyracast.metering.models import EpiasCollectionJob, MeterRequirement
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, PLANT, TICKET, USERNAME
from tests.support.meter_acquisition import claim_market_job as claim_epias_job
from tests.support.metering import allow_background_production, connected, run_admitted_epias_job

CREDENTIAL = "fixture-value"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def no_cached_client() -> Iterator[None]:
    client._cached_client.cache_clear()
    yield
    client._cached_client.cache_clear()


def provider(handler: Handler, requests: list[str]) -> EpiasClient:
    def record(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return handler(request)

    return EpiasClient(
        httpx.Client(transport=httpx.MockTransport(record)), username=USERNAME, password=PASSWORD
    )


@pytest.mark.parametrize("status", [401, 403])
def test_a_rejected_sign_in_pauses_further_sign_ins_of_the_process(status: int) -> None:
    requests: list[str] = []
    rejected = provider(lambda _: httpx.Response(status), requests)

    for _ in range(2):
        with pytest.raises(EpiasError, match="epias_credentials_rejected") as error:
            rejected.fetch_day(PLANT, NOW.date())
        assert error.value.retryable is False

    assert requests == [AUTH_URL]


def refused_reads(client: EpiasClient) -> str:
    with pytest.raises(EpiasError) as error:
        client.fetch_day(PLANT, NOW.date())
    return str(error.value)


def test_a_wrong_password_is_tried_at_most_fifteen_times_a_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minute = 0
    monkeypatch.setattr(time, "monotonic", lambda: minute * 60.0)
    requests: list[str] = []
    tried: list[int] = []
    rejected = provider(lambda _: httpx.Response(401), requests)
    for minute in range(24 * 60):
        before = len(requests)
        assert refused_reads(rejected) == "epias_credentials_rejected"
        if len(requests) > before:
            tried.append(minute)
    assert tried[:6] == [0, 15, 45, 105, 225, 345]
    assert len(tried) == 15


def test_an_accepted_sign_in_starts_the_pauses_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    at, accepted = 0, False
    monkeypatch.setattr(time, "monotonic", lambda: at * 60.0)
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) != AUTH_URL:
            return httpx.Response(200, json={"items": []})
        return httpx.Response(201, text=TICKET) if accepted else httpx.Response(403)

    client = provider(answer, requests)
    assert refused_reads(client) == "epias_credentials_rejected"
    at = 15
    assert refused_reads(client) == "epias_credentials_rejected"
    at, accepted = 45, True
    client.list_plants()
    at, accepted = 45 + 119, False
    assert refused_reads(client) == "epias_credentials_rejected"
    at, accepted = at + 14, True
    assert refused_reads(client) == "epias_credentials_rejected"
    assert requests.count(AUTH_URL) == 4
    at += 1
    client.list_plants()
    assert requests.count(AUTH_URL) == 5


def test_two_workers_after_a_refused_sign_in_send_one_request() -> None:
    requests: list[str] = []
    rejected = provider(lambda _: httpx.Response(401), requests)
    with ThreadPoolExecutor(2) as workers:
        errors = list(workers.map(refused_reads, [rejected, rejected]))
    assert errors == ["epias_credentials_rejected"] * 2
    assert requests == [AUTH_URL]


def test_a_refused_ticket_is_renewed_at_the_next_try() -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(401)

    client = provider(answer, requests)
    with pytest.raises(EpiasError) as error:
        client.list_plants()
    assert error.value.retryable is True


@pytest.mark.parametrize("status", [429, 500, 503])
def test_an_unavailable_sign_in_service_is_an_outage_tried_again(status: int) -> None:
    requests: list[str] = []
    unavailable = provider(lambda _: httpx.Response(status), requests)

    for _ in range(2):
        with pytest.raises(EpiasError, match="epias_request_failed") as error:
            unavailable.list_plants()
        assert error.value.retryable is True

    assert requests == [AUTH_URL, AUTH_URL]


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("no_cached_client")
def test_missing_credentials_keep_the_attempt_and_name_their_cause(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    connected(monkeypatch)
    settings.PYRACAST_EPIAS_USERNAME = ""
    settings.PYRACAST_EPIAS_PASSWORD = ""
    job = EpiasCollectionJob.objects.order_by("pk").first()
    assert job is not None

    assert not run_admitted_epias_job(job.pk, now=NOW)

    assert job.requirement_id
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    assert (req.status, req.attempts, req.last_error) == (
        "pending",
        0,
        "credentials_missing",
    )
    assert req.available_at == NOW + timedelta(minutes=15)
    assert req.lease_token is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("status", "outcome"),
    [
        (401, ("pending", 0, "credentials_rejected")),
        (503, ("pending", 1, "http_5xx")),
    ],
)
def test_a_job_tells_rejected_credentials_from_a_provider_outage(
    monkeypatch: pytest.MonkeyPatch, status: int, outcome: tuple[str, int, str]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    connected(monkeypatch)
    requests: list[str] = []
    answer = provider(lambda _: httpx.Response(status), requests)
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: answer)
    job = EpiasCollectionJob.objects.order_by("pk").first()
    assert job is not None

    assert not run_admitted_epias_job(job.pk, now=NOW)

    assert job.requirement_id
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    assert (req.status, req.attempts, req.last_error) == outcome
    assert req.available_at == NOW + (
        timedelta(minutes=15) if status == 401 else timedelta(seconds=60)
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("expire", ["publication", "claim"])
@pytest.mark.parametrize("error", ["credentials_missing", "credentials_rejected"])
def test_a_night_that_ends_without_usable_credentials_keeps_their_cause(
    monkeypatch: pytest.MonkeyPatch, expire: str, error: str
) -> None:
    connected(monkeypatch)
    job = EpiasCollectionJob.objects.order_by("pk").first()
    assert job is not None
    assert job.requirement_id is not None
    MeterRequirement.objects.filter(pk=job.requirement_id).update(
        retry_until=NOW, available_at=NOW, last_error=error
    )
    other = EpiasCollectionJob.objects.exclude(pk=job.pk).order_by("pk").first()
    assert other is not None
    assert other.requirement_id is not None
    MeterRequirement.objects.filter(pk=other.requirement_id).update(
        retry_until=NOW, available_at=NOW
    )

    expire_requirements(NOW)
    if expire == "publication":
        assert job.pk not in pending_epias_ids(NOW)
    else:
        assert claim_epias_job(job.pk, NOW, admit_background=allow_background_production) is None

    assert job.requirement_id
    req = MeterRequirement.objects.get(pk=job.requirement_id)
    assert (req.status, req.attempts, req.last_error) == ("failed", 0, error)
    if expire == "publication":
        assert other.requirement_id
        other_req = MeterRequirement.objects.get(pk=other.requirement_id)
        assert (other_req.status, other_req.last_error) == ("failed", "retry_window_expired")


@pytest.mark.usefixtures("no_cached_client")
def test_the_process_client_names_missing_credentials(settings: LazySettings) -> None:
    settings.PYRACAST_EPIAS_USERNAME = ""
    settings.PYRACAST_EPIAS_PASSWORD = CREDENTIAL

    with pytest.raises(EpiasError, match="epias_credentials_missing"):
        client.get_epias_client()


def test_a_signed_in_client_keeps_its_ticket_across_data_requests() -> None:
    requests: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": []})

    signed_in = provider(answer, requests)
    signed_in.list_plants()
    signed_in.list_settlement_plants()

    assert requests.count(AUTH_URL) == 1
