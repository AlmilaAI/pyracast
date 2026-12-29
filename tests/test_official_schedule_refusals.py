import re
from collections.abc import Callable
from datetime import timedelta

import httpx
import pytest
from django.db import IntegrityError, transaction

from pyracast import epias
from pyracast.background.clock import Clock
from pyracast.epias import EpiasClient, EpiasError
from pyracast.metering import official_schedules
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    OfficialAttempt,
    OfficialScheduleJob,
)
from pyracast.metering.official_schedule_runtime import run_official_schedule_job
from pyracast.metering.official_schedule_scheduler import (
    DAY,
    enqueue_official_schedule_jobs,
    queue_official_schedule_backfill,
)
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.epias import PASSWORD, TICKET, USERNAME
from tests.support.official_schedule import automatic_mapping, stored_snapshot
from tests.support.official_schedule_jobs import TODAY, UNIT, JobProvider, manual_mapping, refused
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)
JITTER = timedelta(seconds=30)


@pytest.fixture(autouse=True)
def _deterministic_clock(
    monkeypatch: pytest.MonkeyPatch, retry_jitter: Callable[[int], None]
) -> None:
    monkeypatch.setattr(Clock, "elapsed", lambda _clock: 0.0)
    retry_jitter(30)


def _failure_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    return [
        record.msg
        for record in caplog.records
        if isinstance(record.msg, dict)
        and record.msg.get("event") == "official_schedule_fetch_failed"
    ]


@pytest.mark.parametrize("daily", [True, False], ids=["daily", "history"])
@pytest.mark.parametrize(
    "call",
    ["plant_list", "units_by_plant", "units_by_org", "organization_list", "unit_check", "plan"],
)
def test_refused_lookup_or_plan_records_only_the_call_and_status(
    setup: tuple[System, Plant, JobProvider],
    caplog: pytest.LogCaptureFixture,
    call: str,
    daily: bool,
) -> None:
    system, plant, provider = setup
    plant_eic = "40W000000000788C"
    mapping = (
        manual_mapping(system, plant)
        if call == "units_by_org"
        else automatic_mapping(system, plant, TODAY - DAY, NOW, plant_eic=plant_eic, unit=UNIT)
    )
    day = TODAY if daily else TODAY - DAY
    if daily:
        enqueue_official_schedule_jobs(NOW)
    else:
        queue_official_schedule_backfill(system.admin, plant.pk, day, day, now=NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=day)
    assert (job.retry_until is not None) is daily
    error = refused(call, 400)
    error.args = (
        f"https://epias.com.tr/{UNIT.uevcb_id}/{UNIT.organization_id} "
        f"{UNIT.uevcb_eic} {plant_eic} {USERNAME} {PASSWORD} {TICKET}",
    )
    provider.calls.clear()
    provider.refusals[call] = error

    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.last_call, job.last_call_status, job.last_error) == (
        call,
        "400",
        EpiasJobError.PROVIDER_FAILURE,
    )
    assert job.status == EpiasJobStatus.PENDING
    if daily and call == "plan":
        assert job.automatic_returns == 0
    else:
        assert job.automatic_returns == 1
        assert job.available_at == NOW + timedelta(hours=1) + JITTER
    assert provider.calls[-1] == (call, day)
    attempt = OfficialAttempt.objects.get(last_call=call, last_call_status="400")
    assert attempt.error_code == attempt.request.last_error == "epias_request_failed"
    [payload] = _failure_lines(caplog)
    assert payload["job"] == job.pk
    assert payload["call"] == call
    assert payload["status"] == "400"
    assert payload["error_type"] == "EpiasError"
    if daily and call == "plan":
        assert payload.get("outcome") == "deferred"
    else:
        assert "outcome" not in payload
    origin = str(payload["origin"])
    assert re.fullmatch(r"pyracast(\.[a-z_]+)+:\d+:([a-z_]+|<[a-z]+>)", origin), origin
    details = str({k: v for k, v in payload.items() if k not in {"job", "origin"}})
    for value in (
        str(UNIT.uevcb_id),
        str(UNIT.organization_id),
        UNIT.uevcb_eic,
        plant_eic,
        "http",
        "epias.com.tr",
        USERNAME,
        PASSWORD,
        TICKET,
    ):
        assert value not in details


def test_a_plan_response_with_status_600_ends_the_attempt_and_schedules_a_return(
    setup: tuple[System, Plant, JobProvider], monkeypatch: pytest.MonkeyPatch
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)

    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == epias.AUTH_URL:
            return httpx.Response(201, text=TICKET)
        if request.url.path.endswith("/uevcb-list"):
            return httpx.Response(
                200, json={"items": [{"id": UNIT.uevcb_id, "eic": UNIT.uevcb_eic}]}
            )
        assert request.url.path.endswith("/dpp-first-version")
        return httpx.Response(600)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: client)
        assert not run_official_schedule_job(job.pk, now=NOW)

    job.refresh_from_db()
    assert (job.status, job.last_call, job.last_call_status, job.last_error) == (
        EpiasJobStatus.PENDING,
        "plan",
        "600",
        EpiasJobError.PROVIDER_FAILURE,
    )
    assert job.lease_token is None
    assert job.automatic_returns == 1
    assert job.available_at == NOW + timedelta(hours=1) + JITTER


def test_a_plan_timeout_is_recorded_until_a_successful_attempt(
    setup: tuple[System, Plant, JobProvider], caplog: pytest.LogCaptureFixture
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    provider.error = EpiasError(
        "epias_request_failed", call=epias.EpiasCall.PLAN, transport="timeout"
    )

    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_call, job.last_call_status) == (
        EpiasJobStatus.PENDING,
        "plan",
        "timeout",
    )
    assert (
        _failure_lines(caplog)[0]["call"],
        _failure_lines(caplog)[0]["status"],
        _failure_lines(caplog)[0]["error_type"],
    ) == ("plan", "timeout", "EpiasError")

    provider.error = None
    assert run_official_schedule_job(job.pk, now=job.available_at)
    job.refresh_from_db()
    assert (job.status, job.last_call, job.last_call_status) == (EpiasJobStatus.SUCCEEDED, "", "")


def test_only_the_sign_in_attempt_that_sent_a_request_records_the_refusal(
    setup: tuple[System, Plant, JobProvider],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    enqueue_official_schedule_jobs(NOW)
    job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY)
    deadline = job.retry_until
    assert deadline is not None
    requests: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        assert str(request.url) == epias.AUTH_URL
        return httpx.Response(401)

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = EpiasClient(http, username=USERNAME, password=PASSWORD)
        monkeypatch.setattr(official_schedules, "get_epias_client", lambda: client)
        assert not run_official_schedule_job(job.pk, now=NOW)
        job.refresh_from_db()
        assert (job.status, job.attempts, job.last_error, job.last_call, job.last_call_status) == (
            EpiasJobStatus.PENDING,
            0,
            EpiasJobError.CREDENTIALS_REJECTED,
            "sign_in",
            "401",
        )
        assert (job.automatic_returns, job.retry_until) == (0, deadline)
        assert job.available_at == NOW + timedelta(minutes=15)
        assert not run_official_schedule_job(job.pk, now=job.available_at)

    job.refresh_from_db()
    assert (job.status, job.last_error, job.last_call, job.last_call_status) == (
        EpiasJobStatus.PENDING,
        EpiasJobError.CREDENTIALS_REJECTED,
        "",
        "",
    )
    assert requests == [epias.AUTH_URL]
    refused_line, cached_line = _failure_lines(caplog)
    assert (refused_line["call"], refused_line["status"], refused_line["error_type"]) == (
        "sign_in",
        "401",
        "EpiasCredentialsError",
    )
    assert (cached_line["call"], cached_line["status"], cached_line["error_type"]) == (
        "-",
        "-",
        "EpiasCredentialsError",
    )


def test_a_refusal_is_logged_when_another_path_saved_the_plan(
    setup: tuple[System, Plant, JobProvider], caplog: pytest.LogCaptureFixture
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    error = refused("plan", 400)

    def store_then_refuse() -> None:
        stored_snapshot(mapping, TODAY, NOW)
        raise error

    provider.before_reply = store_then_refuse
    assert run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_error, job.last_call, job.last_call_status) == (
        EpiasJobStatus.SUCCEEDED,
        "",
        "",
        "",
    )
    assert (
        _failure_lines(caplog)[0]["call"],
        _failure_lines(caplog)[0]["status"],
        _failure_lines(caplog)[0]["error_type"],
    ) == ("plan", "400", "EpiasError")


def test_an_invalid_answer_replaces_the_previous_refusal_with_no_call(
    setup: tuple[System, Plant, JobProvider], caplog: pytest.LogCaptureFixture
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        last_call="plan",
        last_call_status="400",
    )
    provider.error = EpiasError("invalid_epias_schema")
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.last_error, job.last_call, job.last_call_status) == (
        EpiasJobError.PROVIDER_FAILURE,
        "",
        "",
    )
    assert (
        _failure_lines(caplog)[0]["call"],
        _failure_lines(caplog)[0]["status"],
        _failure_lines(caplog)[0]["error_type"],
    ) == ("-", "-", "EpiasError")


def test_a_worker_that_lost_its_lease_logs_but_keeps_the_newer_outcome(
    setup: tuple[System, Plant, JobProvider], caplog: pytest.LogCaptureFixture
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    earlier_error = refused("plan", 400)

    def collect_under_new_lease() -> None:
        job.refresh_from_db()
        assert job.lease_expires_at is not None
        provider.before_reply = lambda: None
        provider.error = refused("plan", 403)
        assert not run_official_schedule_job(job.pk, now=job.lease_expires_at)
        raise earlier_error

    provider.before_reply = collect_under_new_lease
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.attempts, job.automatic_returns, job.last_call, job.last_call_status) == (
        2,
        1,
        "plan",
        "403",
    )
    newer, earlier = _failure_lines(caplog)
    assert (newer["call"], newer["status"], newer["error_type"]) == ("plan", "403", "EpiasError")
    assert (earlier["call"], earlier["status"], earlier["error_type"]) == (
        "plan",
        "400",
        "EpiasError",
    )


def test_ending_at_claim_keeps_the_last_finished_attempt(
    setup: tuple[System, Plant, JobProvider], caplog: pytest.LogCaptureFixture
) -> None:
    system, plant, provider = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        last_call="plan",
        last_call_status="400",
    )
    stored_snapshot(mapping, TODAY, NOW)
    provider.calls.clear()
    assert not run_official_schedule_job(job.pk, now=NOW)
    job.refresh_from_db()
    assert (job.status, job.last_call, job.last_call_status) == (
        EpiasJobStatus.SUCCEEDED,
        "plan",
        "400",
    )
    assert provider.calls == []
    assert _failure_lines(caplog) == []


@pytest.mark.parametrize(
    ("call", "status"),
    [
        ("xx", "400"),
        ("plan", "4000"),
        ("plan", "abc"),
        ("plan", "http://x"),
        ("plan", ""),
        ("", "400"),
    ],
)
def test_the_database_rejects_invalid_or_unpaired_call_details(
    setup: tuple[System, Plant, JobProvider], call: str, status: str
) -> None:
    system, plant, _ = setup
    mapping = manual_mapping(system, plant)
    job = OfficialScheduleJob.objects.create(mapping=mapping, target_date=TODAY, available_at=NOW)
    with pytest.raises(IntegrityError), transaction.atomic():
        OfficialScheduleJob.objects.filter(pk=job.pk).update(
            last_call=call, last_call_status=status
        )
