import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import httpx
import pytest

from pyracast.background.deadlines import HTTP_READ_SECONDS
from pyracast.epias import AUTH_URL, TIMEZONE, EpiasClient, EpiasDay, EpiasError, EpiasPlant
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.metering import run_admitted_epias_job
from tests.support.metering_settlement import SETTLEMENT, SettlementClient, link_settlement

# The ladder lets a request start until 100 s after the job began (time limit 210 s, minus one
# 50 s provider request and one 60 s statement for the commit).
LAST_REQUEST_START_SECONDS = 100
MONTH_START, MONTH_END = date(2026, 10, 1), date(2026, 10, 31)


def month_rows() -> list[dict[str, object]]:
    start = datetime.combine(MONTH_START, datetime.min.time(), TIMEZONE)
    return [
        {"date": (start + timedelta(hours=hour)).isoformat(), "hour": hour % 24, "total": 1.5}
        for hour in range(31 * 24)
    ]


def test_a_month_stops_between_pages_once_its_deadline_has_passed() -> None:
    rows = month_rows()
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        number = json.loads(request.content)["page"]["number"]
        pages.append(number)
        time.sleep(0.2)
        return httpx.Response(
            200,
            json={
                "items": rows[(number - 1) * 100 : number * 100],
                "page": {"number": number, "size": 100, "total": len(rows)},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded") as error:
            client.fetch_settlement(
                SETTLEMENT, MONTH_START, MONTH_END, deadline=time.monotonic() + 0.1
            )
        assert error.value.retryable is True
        assert pages == [1]
        complete = client.fetch_settlement(
            SETTLEMENT, MONTH_START, MONTH_END, deadline=time.monotonic() + 60
        )
    assert len(complete.readings) == len(rows)
    assert pages == [1, *range(1, 9)]


def test_a_sign_in_that_ends_past_the_deadline_sends_no_data_request() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            time.sleep(0.2)
            return httpx.Response(201, text=TICKET)
        pages.append(json.loads(request.content)["page"]["number"])
        return httpx.Response(200, json={"items": [], "page": {"number": 1, "size": 100}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
            client.fetch_settlement(
                SETTLEMENT, MONTH_START, MONTH_END, deadline=time.monotonic() + 0.1
            )

    assert pages == []


def test_sign_in_rechecks_the_deadline_after_waiting_for_the_ticket_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 10.0
    requests: list[str] = []

    @contextmanager
    def ticket_lock() -> Iterator[None]:
        nonlocal now
        now = 11.0
        yield

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(201, text=TICKET)

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(client, "_ticket_lock", ticket_lock())
        monkeypatch.setattr(time, "monotonic", lambda: now)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
            client.fetch_day(SETTLEMENT, MONTH_START, deadline=11.0)
    assert requests == []


@pytest.mark.parametrize("directory", ["list_plants", "list_settlement_plants"])
def test_directory_requests_obey_the_last_start_before_sign_in(directory: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Unexpected request to {request.url.path}")

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with pytest.raises(EpiasError, match="epias_deadline_exceeded"):
            getattr(client, directory)(deadline=time.monotonic())


@pytest.mark.parametrize(
    "operation",
    ["realtime_directory", "settlement_directory", "realtime_generation", "settlement_injection"],
)
def test_generation_refusals_identify_the_directory_or_data_call(operation: str) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(503, headers={"Retry-After": "75"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        operations: dict[str, Callable[[], object]] = {
            "realtime_directory": client.list_plants,
            "settlement_directory": client.list_settlement_plants,
            "realtime_generation": lambda: client.fetch_day(SETTLEMENT, MONTH_START),
            "settlement_injection": lambda: client.fetch_settlement(
                SETTLEMENT, MONTH_START, MONTH_END
            ),
        }
        with pytest.raises(EpiasError, match="epias_request_failed") as refused:
            operations[operation]()
    assert (refused.value.call, refused.value.http_status, refused.value.retry_after_seconds) == (
        operation,
        503,
        75,
    )


class Dripping(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b'{"items": [], "pad": "'
        for _ in range(10):
            yield b"x"
        yield b'"}'


def test_a_dripping_answer_ends_at_the_body_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = iter(
        [httpx.Response(200, json={"items": []}), httpx.Response(200, stream=Dripping())]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return next(answers)

    ticks = iter(range(0, 10_000, HTTP_READ_SECONDS))
    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        assert client.list_plants() == ()
        monkeypatch.setattr("time.monotonic", lambda: next(ticks))
        with pytest.raises(EpiasError, match="epias_request_failed") as error:
            client.list_plants()

    assert error.value.retryable is True


def test_an_oversized_answer_is_refused_without_a_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return httpx.Response(200, json={"items": [], "pad": "x" * 64})

    with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        assert client.list_plants() == ()
        monkeypatch.setattr("pyracast.epias.MAX_RESPONSE_BYTES", 32)
        with pytest.raises(EpiasError, match="epias_response_too_large") as error:
            client.list_plants()

    assert error.value.retryable is False


@pytest.mark.django_db(transaction=True)
def test_a_job_lets_requests_start_only_inside_its_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    link_settlement(monkeypatch)
    job = EpiasCollectionJob.objects.filter(source_kind="settlement_injection").first()
    assert job is not None
    deadlines: list[float | None] = []

    class Interrupted(SettlementClient):
        def fetch_settlement(
            self,
            plant: EpiasPlant,
            start: date,
            end: date,
            *,
            deadline: float | None = None,
            whole: bool = False,
        ) -> EpiasDay:
            deadlines.append(deadline)
            raise EpiasError("epias_deadline_exceeded")

    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", lambda: Interrupted())
    before = time.monotonic()
    assert not run_admitted_epias_job(job.pk, now=NOW)
    after = time.monotonic()

    [deadline] = deadlines
    assert deadline is not None
    assert before + LAST_REQUEST_START_SECONDS <= deadline <= after + LAST_REQUEST_START_SECONDS
    job.refresh_from_db()
    assert job.requirement
    assert (job.requirement.status, job.requirement.attempts) == ("pending", 0)
    assert job.requirement.generation == 1
    assert not EpiasSnapshot.objects.filter(job=job).exists()
