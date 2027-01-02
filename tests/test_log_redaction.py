import logging
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg.errors
import pytest
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import RequestFactory
from django.utils import timezone

from pyracast.api.errors import exception_handler, log_server_error
from pyracast.background.failures import log_failure, log_retry, log_yield
from pyracast.errors import ErrorCode
from pyracast.incidents import api as incidents_api
from pyracast.log_redact import (
    MAX_CAUSE_DEPTH,
    MAX_FRAMES,
    ErrorSummary,
    failure_origin,
    format_error_summary,
    is_sensitive_key,
    sanitize_field,
    sanitize_text,
    summarize_error,
)
from pyracast.method_forecasts import past_build
from tests.support.plant_operations import make_plant

CANARY_SECRET = "CANARY_SECRET_9f2a"  # noqa: S105 -- intentional test canary string.
CANARY_EMAIL = "canary@example.invalid"
CANARY_BEARER = "Bearer CANARY_TOK"
CANARY_QUERY = "?api_key=CANARY_KEY"
CANARIES = (
    CANARY_SECRET,
    CANARY_EMAIL,
    "CANARY_TOK",
    CANARY_BEARER,
    "CANARY_KEY",
    CANARY_QUERY,
)
CANARY_BLOB = (
    f"https://alice:{CANARY_SECRET}@api.example.invalid/v1/items{CANARY_QUERY} "
    f"Authorization: {CANARY_BEARER} email={CANARY_EMAIL}"
)


def _assert_no_canaries(text: str) -> None:
    for canary in CANARIES:
        assert canary not in text, f"leaked {canary!r} in {text!r}"


def _raise_chain(depth: int, *, message: str) -> BaseException:
    error: BaseException = ValueError(f"root {message}")
    for step in range(depth):
        try:
            raise error
        except BaseException as cause:
            try:
                raise RuntimeError(f"layer-{step} {message}") from cause
            except RuntimeError as wrapped:
                error = wrapped
    return error


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("password", True),
        ("user_passwd", True),
        ("client_secret", True),
        ("access_token", True),
        ("Set-Cookie", True),
        ("Authorization", True),
        ("X-API-Key", True),
        ("private_key", True),
        ("credentials", True),
        ("user_email", True),
        ("job", False),
        ("plant_id", False),
        ("status", False),
        ("origin", False),
    ],
)
def test_is_sensitive_key_matches_secret_and_pii_names(key: str, expected: bool) -> None:
    assert is_sensitive_key(key) is expected


def test_sanitize_text_scrubs_userinfo_queries_tokens_and_emails() -> None:
    raw = (
        f"GET https://alice:{CANARY_SECRET}@epias.com.tr/v1/plan{CANARY_QUERY}&x=1#frag "
        f"path=/api/plants/{CANARY_QUERY} standalone {CANARY_QUERY} "
        f"Authorization: {CANARY_BEARER}, Basic dXNlcjpwYXNz "
        f"Key (email)=({CANARY_EMAIL}) sent to {CANARY_EMAIL}."
    )
    cleaned = sanitize_text(raw)

    _assert_no_canaries(cleaned)
    assert "dXNlcjpwYXNz" not in cleaned
    assert "https://[redacted]@epias.com.tr/v1/plan?[redacted]#frag" in cleaned
    assert "path=/api/plants/?[redacted]" in cleaned
    assert "standalone ?[redacted]" in cleaned
    assert "Bearer [redacted]" in cleaned
    assert "Basic [redacted]" in cleaned
    assert "Key (email)=([redacted-email])" in cleaned
    assert "sent to [redacted-email]." in cleaned
    assert sanitize_text("Why did it fail?") == "Why did it fail?"


def test_sanitize_field_redacts_sensitive_keys_free_text_and_non_scalars() -> None:
    assert sanitize_field("api_key", CANARY_SECRET) == "[redacted]"
    assert sanitize_field("email", CANARY_EMAIL) == "[redacted]"
    cleaned = sanitize_field("url", f"https://u:{CANARY_SECRET}@host/p{CANARY_QUERY}")
    assert cleaned == "https://[redacted]@host/p?[redacted]"
    assert sanitize_field("job", 42) == 42
    assert sanitize_field("empty", None) is None
    assert sanitize_field("day", date(2026, 11, 9)) == date(2026, 11, 9)
    assert sanitize_field("payload", {"secret": CANARY_SECRET}) == "<dict>"

    class CustomBox:
        def __str__(self) -> str:
            return CANARY_BLOB

    assert sanitize_field("box", CustomBox()) == "<CustomBox>"


def test_summarize_error_bounds_cause_chain_and_handles_cycles_and_suppressed_context() -> None:
    deep = _raise_chain(MAX_CAUSE_DEPTH + 3, message=CANARY_BLOB)
    summary = summarize_error(deep)
    assert summary.error_type == "RuntimeError"
    assert len(summary.cause_types) == MAX_CAUSE_DEPTH
    assert summary.cause_types == ("RuntimeError",) * MAX_CAUSE_DEPTH
    _assert_no_canaries(format_error_summary(summary, include_frames=True))

    # Implicit __context__ is followed unless __suppress_context__ is set.
    try:
        try:
            raise KeyError(CANARY_BLOB)
        except KeyError:
            raise ValueError(CANARY_BLOB)  # noqa: B904 -- intentionally testing implicit context.
    except ValueError as implicit:
        implicit_summary = summarize_error(implicit)
    assert implicit_summary.cause_types == ("KeyError",)

    try:
        try:
            raise KeyError(CANARY_BLOB)
        except KeyError:
            raise ValueError(CANARY_BLOB) from None
    except ValueError as suppressed:
        suppressed_summary = summarize_error(suppressed)
    assert suppressed_summary.cause_types == ()

    # Cyclic cause references terminate cleanly.
    first = RuntimeError(CANARY_SECRET)
    second = ValueError(CANARY_EMAIL)
    first.__cause__ = second
    second.__cause__ = first
    cyclic_summary = summarize_error(first)
    assert cyclic_summary.error_type == "RuntimeError"
    assert cyclic_summary.cause_types == ("ValueError",)


def test_summarize_error_extracts_origin_and_prioritizes_app_frames_up_to_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No traceback -> unknown origin, no frames.
    bare = ValueError(CANARY_BLOB)
    assert failure_origin(bare) == "unknown"
    bare_summary = summarize_error(bare)
    assert bare_summary.frames == ()
    assert format_error_summary(bare_summary, include_frames=True) == (
        "error_type=ValueError origin=unknown"
    )

    # Frame with missing __name__ falls back to filename stem (never full path).
    namespace: dict[str, Any] = {}
    code = compile("raise ValueError('boom')", "/secret/dir/custom_module.py", "exec")
    try:
        exec(code, namespace)  # noqa: S102 -- exercises unnamed frame module fallback.
    except ValueError as unnamed:
        unnamed_summary = summarize_error(unnamed, include_frames=True)
        no_frames_summary = summarize_error(unnamed)
    assert no_frames_summary.frames == ()
    assert unnamed_summary.origin == "unknown"
    assert unnamed_summary.frames[-1].startswith("custom_module:1:")
    assert "/secret/dir" not in format_error_summary(unnamed_summary, include_frames=True)

    # More than MAX_FRAMES non-app frames: keeps last MAX_FRAMES.
    def recurse_non_app(remaining: int) -> None:
        if remaining == 0:
            raise RuntimeError(CANARY_BLOB)
        recurse_non_app(remaining - 1)

    deep_non_app_error: RuntimeError
    try:
        recurse_non_app(MAX_FRAMES + 4)
    except RuntimeError as deep_non_app:
        deep_non_app_error = deep_non_app
    non_app_summary = summarize_error(deep_non_app_error, include_frames=True)
    assert len(non_app_summary.frames) == MAX_FRAMES
    assert non_app_summary.origin == "unknown"

    # Mix of app frames (< MAX_FRAMES) and non-app frames (total > MAX_FRAMES): keeps app frames.
    def recurse_to_app(remaining: int) -> None:
        if remaining == 0:
            past_build.calculation_build()
            return
        recurse_to_app(remaining - 1)

    def fail_build() -> set[Any]:
        raise ValueError(CANARY_BLOB)

    monkeypatch.setattr(past_build, "calculation_files", fail_build)
    mixed_error: ValueError
    try:
        recurse_to_app(MAX_FRAMES + 2)
    except ValueError as mixed:
        mixed_error = mixed
    mixed_summary = summarize_error(mixed_error, include_frames=True)
    assert len(mixed_summary.frames) == MAX_FRAMES
    assert any(
        frame.startswith("pyracast.method_forecasts.past_build:") for frame in mixed_summary.frames
    )
    assert mixed_summary.origin.startswith("pyracast.method_forecasts.past_build:")
    assert failure_origin(mixed_error) == mixed_summary.origin

    # More than MAX_FRAMES app frames: keeps last MAX_FRAMES app frames.
    from pyracast import log_redact

    def fake_location(
        filename: str, module_name: object, lineno: int, func: str
    ) -> tuple[str, bool]:
        return (f"pyracast.fake:{lineno}:{func}", True)

    monkeypatch.setattr(log_redact, "_frame_location", fake_location)
    app_heavy_summary = summarize_error(deep_non_app_error, include_frames=True)
    assert len(app_heavy_summary.frames) == MAX_FRAMES
    assert all(frame.startswith("pyracast.fake:") for frame in app_heavy_summary.frames)


def test_summarize_error_extracts_pg_diagnostics_without_detail_or_str() -> None:
    # Duck-typed diag with sqlstate, constraint_name and poisoned message_detail.
    class FakePgError(Exception):
        def __init__(self) -> None:
            super().__init__(f"DETAIL: {CANARY_BLOB}")
            self.diag = SimpleNamespace(
                sqlstate="23505",
                constraint_name="accounts_user_email_key",
                message_detail=f"Key (email)=({CANARY_EMAIL}) {CANARY_SECRET}",
            )

    try:
        try:
            raise FakePgError()
        except FakePgError as cause:
            raise IntegrityError(f"duplicate {CANARY_BLOB}") from cause
    except IntegrityError as error:
        summary = summarize_error(error)

    rendered = format_error_summary(summary, include_frames=True)
    _assert_no_canaries(rendered)
    assert summary.error_type == "IntegrityError"
    assert summary.cause_types == ("FakePgError",)
    assert summary.sqlstate == "23505"
    assert summary.constraint_name == "accounts_user_email_key"
    assert "sqlstate=23505" in rendered
    assert "constraint_name=accounts_user_email_key" in rendered

    # Fallback to exc.sqlstate when diag.sqlstate is None (e.g. bare psycopg UniqueViolation),
    # plus non-string / empty diagnostic attributes ignored cleanly.
    uv = psycopg.errors.UniqueViolation(CANARY_BLOB)
    uv_summary = summarize_error(uv)
    assert uv_summary.sqlstate == "23505"
    assert uv_summary.constraint_name is None
    _assert_no_canaries(format_error_summary(uv_summary, include_frames=True))

    class SplitDiagParentError(Exception):
        diag = SimpleNamespace(sqlstate="", constraint_name="outer_constraint")

    class SplitDiagCauseError(Exception):
        sqlstate = "23503"
        diag = SimpleNamespace(sqlstate=123, constraint_name="")

    parent = SplitDiagParentError(CANARY_BLOB)
    parent.__cause__ = SplitDiagCauseError(CANARY_BLOB)
    split_summary = summarize_error(parent)
    assert split_summary.sqlstate == "23503"
    assert split_summary.constraint_name == "outer_constraint"

    reverse_parent = SplitDiagCauseError(CANARY_BLOB)
    reverse_parent.__cause__ = SplitDiagParentError(CANARY_BLOB)
    reverse_summary = summarize_error(reverse_parent)
    assert reverse_summary.sqlstate == "23503"
    assert reverse_summary.constraint_name == "outer_constraint"

    # Hostile diag property that raises and poisoned sqlstate/constraint_name/class name
    # never crash summarize_error and never leak canaries.
    class BrokenDiagError(Exception):
        @property
        def diag(self) -> object:
            raise RuntimeError(CANARY_BLOB)

        sqlstate = f"BAD {CANARY_SECRET}"

    broken_summary = summarize_error(BrokenDiagError(CANARY_BLOB))
    assert broken_summary.sqlstate is None
    assert broken_summary.constraint_name is None
    _assert_no_canaries(format_error_summary(broken_summary, include_frames=True))

    class PoisonedDiagError(Exception):
        diag = SimpleNamespace(
            sqlstate=f"23505 {CANARY_SECRET}",
            constraint_name=f"bad {CANARY_EMAIL}",
        )

    poisoned_summary = summarize_error(PoisonedDiagError(CANARY_BLOB))
    assert poisoned_summary.sqlstate is None
    assert poisoned_summary.constraint_name is None
    _assert_no_canaries(format_error_summary(poisoned_summary, include_frames=True))

    hostile_cls = type(f"Bad {CANARY_SECRET} Error", (Exception,), {})
    hostile_summary = summarize_error(hostile_cls(CANARY_BLOB))
    assert hostile_summary.error_type == "Exception"
    _assert_no_canaries(format_error_summary(hostile_summary, include_frames=True))


@pytest.mark.django_db(transaction=True)
def test_real_postgres_integrity_error_redacts_canary_detail_and_keeps_constraint(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    user_model = get_user_model()
    user_model.objects.create(username=CANARY_EMAIL, email=CANARY_EMAIL)
    try:
        with transaction.atomic():
            user_model.objects.create(username=CANARY_EMAIL, email=CANARY_EMAIL)
    except IntegrityError as error:
        request = RequestFactory().post(f"/api/tenants/{CANARY_EMAIL}")
        request_id = log_server_error(request, "TenantsView", error)
    else:
        raise AssertionError("Expected duplicate username IntegrityError.")

    [record] = [r for r in pyracast_logs.records if r.name == "pyracast.api"]
    payload = record.msg
    assert isinstance(payload, dict)
    _assert_no_canaries(str(payload))
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert payload["event"] == "api_server_error"
    assert payload["request_id"] == request_id
    assert payload["error_type"] == "IntegrityError"
    assert payload["cause_types"] == ["UniqueViolation"]
    assert payload["sqlstate"] == "23505"
    assert payload["constraint_name"]
    assert payload["origin"]
    assert payload["frames"]


def test_httpx_error_with_secret_url_never_leaks_canaries(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    secret_url = f"https://alice:{CANARY_SECRET}@api.example.invalid/v1/data{CANARY_QUERY}"
    request = httpx.Request("GET", secret_url, headers={"Authorization": CANARY_BEARER})
    response = httpx.Response(502, request=request, text=f"{CANARY_EMAIL} {CANARY_BEARER}")
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        test_logger = logging.getLogger("pyracast.tests.redaction")
        log_failure(
            test_logger,
            "provider_request_failed",
            error,
            url=secret_url,
            authorization=CANARY_BEARER,
            api_key=CANARY_SECRET,
        )

    [record] = [r for r in pyracast_logs.records if r.name == "pyracast.tests.redaction"]
    payload = record.msg
    assert isinstance(payload, dict)
    _assert_no_canaries(str(payload))
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert payload["event"] == "provider_request_failed"
    assert payload["error_type"] == "HTTPStatusError"
    assert payload["origin"]
    assert payload["authorization"] == "[redacted]"
    assert payload["api_key"] == "[redacted]"
    assert payload["url"] == "https://[redacted]@api.example.invalid/v1/data?[redacted]"


def test_log_retry_and_log_yield_emit_safe_warning_and_info(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    test_logger = logging.getLogger("pyracast.tests.outcomes")
    error = RuntimeError(CANARY_BLOB)
    log_retry(test_logger, "sample_job_failed", error, job=7, secret_note=CANARY_SECRET)
    log_yield(test_logger, "sample_job_failed", error, job=8, detail=CANARY_BLOB)

    records = [r for r in pyracast_logs.records if r.name == "pyracast.tests.outcomes"]
    assert len(records) == 2
    retry_record, yield_record = records
    assert retry_record.levelno == logging.WARNING
    assert retry_record.exc_info is None
    assert isinstance(retry_record.msg, dict)
    assert retry_record.msg["event"] == "sample_job_failed"
    assert retry_record.msg["outcome"] == "deferred"
    assert retry_record.msg["secret_note"] == "[redacted]"  # noqa: S105
    _assert_no_canaries(str(retry_record.msg))

    assert yield_record.levelno == logging.INFO
    assert yield_record.exc_info is None
    assert isinstance(yield_record.msg, dict)
    assert yield_record.msg["event"] == "sample_job_failed"
    assert yield_record.msg["outcome"] == "yielded"
    _assert_no_canaries(str(yield_record.msg))


@pytest.mark.django_db(transaction=True)
def test_dbp_notice_failed_uses_log_failure_without_canary_or_traceback(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    _system, plant = make_plant(monkeypatch, label="dbp-redact")

    def boom(*_args: Any, **_kwargs: Any) -> dict[int, Any]:
        raise RuntimeError(CANARY_BLOB)

    monkeypatch.setattr(incidents_api, "dbp_notices_for_list", boom)
    assert incidents_api._safe_dbp_notices(plant, [], timezone.now()) == {}

    [record] = [r for r in pyracast_logs.records if r.name == incidents_api.__name__]
    payload = record.msg
    assert isinstance(payload, dict)
    _assert_no_canaries(str(payload))
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert payload["event"] == "dbp_notice_failed"
    assert payload["plant_id"] == plant.pk
    assert payload["error_type"] == "RuntimeError"
    assert str(payload["origin"]).startswith("pyracast.incidents.api:")


def test_past_build_unavailable_logs_structured_error_without_canary_or_traceback(
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    def boom() -> bytes:
        raise ValueError(CANARY_BLOB)

    monkeypatch.setattr(past_build, "calculation_build", boom)
    assert past_build.known_build() == b""

    [record] = [r for r in pyracast_logs.records if r.name == past_build.__name__]
    message = record.getMessage()
    _assert_no_canaries(message)
    assert record.levelno == logging.ERROR
    assert record.exc_info is None
    assert "forecast_build_unavailable" in message
    assert "error_type=ValueError" in message
    assert "origin=pyracast.method_forecasts.past_build:" in message


@pytest.mark.django_db(transaction=True)
def test_api_503_request_timeout_logs_warning_without_frames_or_canaries(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout = '50ms'")
            cursor.execute(f"SELECT pg_sleep(2) /* {CANARY_BLOB} */")
    except Exception as error:
        request = RequestFactory().get(f"/api/plants/{CANARY_EMAIL}")
        response = exception_handler(error, {"request": request})
    else:
        raise AssertionError("Expected statement timeout.")

    assert response is not None
    assert response.status_code == 503
    assert response.data["code"] == ErrorCode.REQUEST_TIMEOUT.value
    [record] = [r for r in pyracast_logs.records if r.name == "pyracast.api"]
    payload = record.msg
    assert isinstance(payload, dict)
    _assert_no_canaries(str(payload))
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert payload["event"] == "api_request_timeout"
    assert payload["sqlstate"] == "57014"
    assert "frames" not in payload
    assert payload["request_id"] == response.data["request_id"]


def test_log_server_error_handles_none_error_and_unexpected_500(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    request = RequestFactory().get(f"/api/items/{CANARY_EMAIL}")
    bare_id = log_server_error(request, "-", None)
    try:
        raise RuntimeError(CANARY_BLOB)
    except RuntimeError as error:
        exc_id = log_server_error(request, "ItemsView", error)

    bare_record, exc_record = [r for r in pyracast_logs.records if r.name == "pyracast.api"]
    bare_payload = bare_record.msg
    exc_payload = exc_record.msg
    assert isinstance(bare_payload, dict)
    assert isinstance(exc_payload, dict)
    assert bare_record.levelno == logging.ERROR
    assert bare_record.exc_info is None
    assert bare_payload["request_id"] == bare_id
    assert "error_type" not in bare_payload
    _assert_no_canaries(str(bare_payload))

    assert exc_record.levelno == logging.ERROR
    assert exc_record.exc_info is None
    assert exc_payload["request_id"] == exc_id
    assert exc_payload["error_type"] == "RuntimeError"
    assert exc_payload["frames"]
    _assert_no_canaries(str(exc_payload))


def test_format_error_summary_includes_all_optional_fields() -> None:
    summary = ErrorSummary(
        error_type="IntegrityError",
        origin="pyracast.api.errors:100:log_server_error",
        cause_types=("UniqueViolation",),
        frames=("pyracast.api.errors:100:log_server_error",),
        sqlstate="23505",
        constraint_name="unique_slug",
    )
    assert format_error_summary(summary, include_frames=True) == (
        "error_type=IntegrityError origin=pyracast.api.errors:100:log_server_error "
        "cause_types=UniqueViolation sqlstate=23505 constraint_name=unique_slug "
        "frames=pyracast.api.errors:100:log_server_error"
    )


def test_structured_formatter_scrubs_canaries_across_foreign_and_app_loggers() -> None:
    import json
    import logging as std_logging

    from pyracast.log_lines import StructuredLineFormatter

    class CanaryRepr:
        def __repr__(self) -> str:
            return CANARY_BLOB

    formatter = StructuredLineFormatter(console=False)

    foreign_samples = [
        ("gunicorn.error", f"Error handling request /api/x{CANARY_QUERY}"),
        ("django.request", f"Internal Server Error: /api/{CANARY_EMAIL}{CANARY_QUERY}"),
        ("dramatiq.worker.WorkerThread", f"Failed to process {CANARY_BEARER} {CANARY_EMAIL}"),
        ("py.warnings", f"UserWarning: https://user:{CANARY_SECRET}@host/path{CANARY_QUERY}"),
    ]
    for logger_name, message in foreign_samples:
        try:
            raise RuntimeError(CANARY_BLOB)
        except RuntimeError:
            record = std_logging.makeLogRecord(
                {
                    "name": logger_name,
                    "levelno": std_logging.ERROR,
                    "levelname": "ERROR",
                    "msg": message,
                    "exc_info": True,
                }
            )
            line = formatter.format(record)
        _assert_no_canaries(line)
        body = json.loads(line.split(" ", 4)[4])
        assert next(iter(body)) == "message"
        assert body["error_type"] == "RuntimeError"

    app_payload: dict[str, Any] = {
        "event": "canary_check",
        "obj": CanaryRepr(),
        "nested": {
            "authorization": CANARY_BEARER,
            "email": CANARY_EMAIL,
            "apiKey": CANARY_SECRET,
        },
        "password": CANARY_SECRET,
    }
    app_record = std_logging.makeLogRecord(
        {
            "name": "pyracast.test",
            "levelno": std_logging.INFO,
            "levelname": "INFO",
            "msg": app_payload,
            "_logger": object(),
            "_name": "info",
        }
    )
    app_line = formatter.format(app_record)
    _assert_no_canaries(app_line)
    parsed = json.loads(app_line.split(" ", 4)[4])
    assert parsed["obj"] == "<CanaryRepr>"
    assert parsed["password"] == "[redacted]"  # noqa: S105 -- expected redaction marker.
    assert parsed["nested"] == {
        "authorization": "[redacted]",
        "email": "[redacted]",
        "apiKey": "[redacted]",
    }


def test_signed_one_click_url_token_and_assignments_are_redacted_linearly() -> None:
    import time

    signed = "12345678-1234-5678-1234-567812345678:CANARY_SIG_99"
    for sample in (
        f"GET /api/forecast-email/one-click/{signed}/ 404 0.002",
        f"Internal Server Error: /api/forecast-email/one-click/{signed}/",
        f"https://app.example/app/stop-forecast-emails/#token={signed}",
        f"password={CANARY_SECRET} api_key={CANARY_SECRET}",
    ):
        cleaned = sanitize_text(sample)
        assert signed not in cleaned
        assert CANARY_SECRET not in cleaned
        assert "[redacted]" in cleaned

    # Linear-time email scrubbing on 16,000-character unbroken input (no ReDoS backtracking).
    started = time.monotonic()
    unbroken = "a.b.c" * 3200 + "@x"
    assert sanitize_text(unbroken) == unbroken
    assert time.monotonic() - started < 0.05

    assert is_sensitive_key("apiKey") is True
    assert is_sensitive_key("privateKey") is True
    assert is_sensitive_key("apikey") is True
    assert sanitize_text("user@example.com") == "[redacted-email]"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("?foo/bar?x=y", "?foo/bar?[redacted]"),
        ("/path?", "/path?"),
        ("/path?#frag", "/path?#frag"),
        ("/path? /next?a=1", "/path? /next?[redacted]"),
        ("/path#frag?foo", "/path#frag?foo"),
        ("/path#frag?a=1", "/path#frag?[redacted]"),
        ("/path?secret#frag", "/path?[redacted]#frag"),
        ("/path\u00a0foo?bar", "/path\u00a0foo?bar"),
        ("/path?secret\u00a0tail", "/path?[redacted]\u00a0tail"),
        ("?k=v\u00a0rest", "?[redacted]\u00a0rest"),
        ('/a"b?c=1', '/a"b?[redacted]'),
        ('/a?b=1"/c?d=2', '/a?[redacted]"/c?[redacted]'),
        ("<https://host/p?tok=1>", "<https://host/p?[redacted]>"),
        ("/p?a=1/b?c=2", "/p?[redacted]"),
        ("/p ?foo", "/p ?foo"),
        ("?foo?bar x=1", "?foo?bar x=1"),
        ("?foo?bar=1", "?[redacted]"),
        ("?=1", "?[redacted]"),
    ],
)
def test_sanitize_text_query_scanner_edge_cases(raw: str, expected: str) -> None:
    assert sanitize_text(raw) == expected


@pytest.mark.parametrize(
    ("family", "builder"),
    [
        ("/", lambda n: "/" * n + "?"),
        ("?", lambda n: "?" * n + " ="),
        ("://", lambda n: "://" * (n // 3) + " @"),
        ("=", lambda n: "=" * n + " ?"),
        ("password ", lambda n: "password" + " " * n + "x"),
        ("Bearer ", lambda n: "Bearer" + " " * n),
        ("@", lambda n: "a.b" * (n // 3) + "@"),
    ],
)
def test_sanitize_text_scales_linearly_on_adversarial_inputs(
    family: str,
    builder: Any,
) -> None:
    import time

    # Below a few milliseconds a sample measures the machine, not the scanner.
    small, large = 100_000, 400_000
    batch = 4
    fastest: dict[int, float] = {}
    for size in (small, large):
        payload: str = builder(size)
        # Warm up and verify exact output before measuring.
        assert sanitize_text(payload) == payload
        samples: list[float] = []
        for _ in range(5):
            started = time.process_time()
            for _ in range(batch):
                result = sanitize_text(payload)
                assert result == payload
            samples.append(time.process_time() - started)
        # Other work on the machine only ever adds time.
        fastest[size] = min(samples)

    assert fastest[large] / batch < 1.0, (
        f"{family!r} took {fastest[large] / batch:.4f}s per call at n={large}"
    )
    ratio = fastest[large] / max(fastest[small], 1e-4)
    assert ratio <= 8.0, (
        f"{family!r} 4x CPU ratio {ratio:.2f} exceeded linear bound "
        f"({small}={fastest[small]:.6f}s, {large}={fastest[large]:.6f}s)"
    )
