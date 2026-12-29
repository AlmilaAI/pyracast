import json
import logging
from collections.abc import Callable
from typing import Any

import pytest
from django.conf import settings
from django.test import Client

from pyracast.api import csp_reports, permissions
from pyracast.log_lines import StructuredLineFormatter

URL = "/api/csp-reports/"
REPORT = {"csp-report": {"effective-directive": "img-src"}}


def padded(report: object, size: int) -> bytes:
    body = json.dumps(report).encode()
    return body + b" " * (size - len(body))


Logged = Callable[[], list[dict[str, Any]]]


@pytest.fixture
def logged(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Logged:
    csp_logger = logging.getLogger("pyracast.csp")
    monkeypatch.setattr(csp_logger, "handlers", [caplog.handler])
    monkeypatch.setattr(csp_logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=csp_logger.name)
    formatter = StructuredLineFormatter(console=False)

    def entries() -> list[dict[str, Any]]:
        parsed: list[dict[str, Any]] = []
        for record in caplog.records:
            line = formatter.format(record)
            _date, _time, level, name, payload = line.split(" ", 4)
            assert level == "INFO"
            assert name == "pyracast.csp"
            entry = json.loads(payload)
            assert isinstance(entry, dict)
            request_id = entry.pop("request_id", None)
            assert isinstance(request_id, str)
            assert len(request_id) == 32
            parsed.append(entry)
        return parsed

    return entries


def send(body: object, content_type: str) -> Any:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    # The test client drops the content type of an empty body unless it is sent as a header.
    return Client(enforce_csrf_checks=True).post(
        URL, data, content_type=content_type, headers={"Content-Type": content_type}
    )


def post(body: object, content_type: str = "application/csp-report") -> int:
    status: int = send(body, content_type).status_code
    return status


def test_both_policies_report_their_violations_to_the_endpoint() -> None:
    assert settings.SECURE_CSP["report-uri"] == [URL]


@pytest.mark.parametrize(
    "content_type",
    [
        "application/csp-report",
        "application/csp-report; charset=utf-8",
        "application/reports+json",
        "application/reports+json; charset=utf-8",
        "Application/CSP-Report",
    ],
)
def test_reports_are_taken_in_each_browser_type_with_or_without_parameters(
    logged: Logged, content_type: str
) -> None:
    assert post(REPORT, content_type) == 204
    assert [entry["directive"] for entry in logged()] == ["img-src"]


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (REPORT, "application/json"),
        (REPORT, "text/plain"),
        (b"", "application/json"),
        (b"", "text/plain"),
        (b"", ""),
        (REPORT, "*/*"),
        (REPORT, "application/*"),
    ],
)
def test_other_content_types_are_refused_through_the_error_contract(
    logged: Logged, body: object, content_type: str
) -> None:
    response = send(body, content_type)

    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_media_type"
    assert logged() == []


def test_a_report_at_the_body_limit_is_taken(logged: Logged) -> None:
    assert post(padded(REPORT, csp_reports.MAX_REPORT_BYTES)) == 204
    assert [entry["directive"] for entry in logged()] == ["img-src"]


def test_a_report_uri_violation_is_logged_by_origin_and_first_path_segment(
    logged: Logged,
) -> None:
    report = {
        "csp-report": {
            "document-uri": "https://user:secret@pyracast.example/invitations/accept/?key=secret#x",
            "blocked-uri": "https://user:secret@cdn.example/script.js?token=secret",
            "effective-directive": "script-src-elem",
            "violated-directive": "script-src-elem",
            "disposition": "enforce",
            "script-sample": "alert('secret')",
        }
    }

    assert post(report) == 204
    assert logged() == [
        {
            "event": "csp_violation",
            "directive": "script-src-elem",
            "blocked": "https://cdn.example",
            "document": "/invitations/",
            "disposition": "enforce",
        }
    ]


@pytest.mark.parametrize(
    ("blocked", "origin"),
    [
        ("https://cdn.example:8443/x", "https://cdn.example:8443"),
        ("https://user:secret@CDN.example:8443/x", "https://cdn.example:8443"),
        ("https://[2001:db8::1]:8443/x", "https://[2001:db8::1]:8443"),
        ("wss://user@socket.example/x", "wss://socket.example"),
    ],
)
def test_a_blocked_url_is_logged_as_its_origin_without_credentials(
    logged: Logged, blocked: str, origin: str
) -> None:
    report = {"csp-report": {"effective-directive": "connect-src", "blocked-uri": blocked}}

    assert post(report) == 204
    assert [entry["blocked"] for entry in logged()] == [origin]


@pytest.mark.parametrize(
    ("document", "route"),
    [
        ("https://pyracast.example/", "/"),
        ("https://pyracast.example/app", "/app/"),
        ("https://pyracast.example/admin/regions/region/3/change/", "/admin/"),
        ("https://pyracast.example/reset/key/secret-token/", "/reset/"),
        ("about:blank", ""),
        ("https://[", ""),
        ("https://[x]/", ""),
    ],
)
def test_a_document_is_logged_by_its_first_path_segment(
    logged: Logged, document: str, route: str
) -> None:
    report = {"csp-report": {"effective-directive": "img-src", "document-uri": document}}

    assert post(report) == 204
    assert [entry["document"] for entry in logged()] == [route]


@pytest.mark.parametrize("url", ["https://[", "https://[x]/", "https://cdn.example:port/"])
def test_a_malformed_blocked_url_is_logged_as_unreadable(logged: Logged, url: str) -> None:
    report = {"csp-report": {"effective-directive": "img-src", "blocked-uri": url}}

    assert post(report) == 204
    assert [entry["blocked"] for entry in logged()] == [""]


def test_reporting_api_batches_log_only_their_csp_violations(logged: Logged) -> None:
    reports = [
        {
            "type": "csp-violation",
            "url": "https://pyracast.example/app/",
            "body": {
                "documentURL": "https://pyracast.example/app/?tab=1",
                "blockedURL": "inline",
                "effectiveDirective": "style-src-attr",
                "disposition": "report",
            },
        },
        {"type": "deprecation", "body": {"id": "x"}},
    ]

    assert post(reports, "application/reports+json") == 204
    assert logged() == [
        {
            "event": "csp_violation",
            "directive": "style-src-attr",
            "blocked": "inline",
            "document": "/app/",
            "disposition": "report",
        }
    ]


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"", "application/csp-report"),
        (b"not json", "application/csp-report"),
        (b"\xff", "application/reports+json"),
        ({"csp-report": "x"}, "application/csp-report"),
        ([{"type": "csp-violation", "body": []}], "application/reports+json"),
        (padded(REPORT, csp_reports.MAX_REPORT_BYTES + 1), "application/csp-report"),
    ],
)
def test_unreadable_unexpected_or_oversized_reports_are_dropped(
    logged: Logged, body: object, content_type: str
) -> None:
    assert post(body, content_type) == 204
    assert logged() == []


def test_a_batch_logs_at_most_its_bounded_number_of_violations(logged: Logged) -> None:
    violation = {"type": "csp-violation", "body": {"effectiveDirective": "img-src"}}

    assert post([violation] * 50, "application/reports+json") == 204
    assert len(logged()) == csp_reports.MAX_REPORTS


def test_report_fields_have_individual_log_limits(logged: Logged) -> None:
    report = {
        "csp-report": {
            "effective-directive": "d" * 1000,
            "blocked-uri": "https://" + "a" * 1000 + ".example/script.js?secret=value",
            "document-uri": "https://pyracast.example/app/?secret=value",
            "disposition": "r" * 1000,
        }
    }

    assert post(report) == 204
    assert logged() == [
        {
            "event": "csp_violation",
            "directive": "d" * 64,
            "blocked": "https://" + "a" * 120,
            "document": "/app/",
            "disposition": "r" * 32,
        }
    ]


def test_only_posted_reports_are_accepted() -> None:
    assert Client().get(URL).status_code == 405


@pytest.mark.parametrize(
    ("blocked", "logged_as"),
    [("data:image/png;base64,c2VjcmV0", "data"), ("eval", "eval"), ("x" * 40, "x" * 32)],
)
def test_a_blocked_resource_without_an_origin_is_logged_by_its_scheme_or_keyword(
    logged: Logged, blocked: str, logged_as: str
) -> None:
    report = {"csp-report": {"effective-directive": "img-src", "blocked-uri": blocked}}

    assert post(report) == 204
    assert [entry["blocked"] for entry in logged()] == [logged_as]


def test_a_report_needs_no_csrf_token_because_browsers_send_none() -> None:
    client = Client(enforce_csrf_checks=True)

    response = client.post(URL, b"{}", content_type="application/csp-report")

    assert response.status_code == 204


def test_reporting_enforces_the_route_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        permissions,
        "ROUTE_POLICIES",
        {**permissions.ROUTE_POLICIES, "api/csp-reports/": {"POST": permissions.ACCOUNT}},
    )

    response = Client(enforce_csrf_checks=True).post(
        URL, b"{}", content_type="application/csp-report"
    )

    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"


def test_csp_violation_renders_as_single_level_structured_json_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    csp_logger = logging.getLogger("pyracast.csp")
    monkeypatch.setattr(csp_logger, "handlers", [caplog.handler])
    monkeypatch.setattr(csp_logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=csp_logger.name)

    assert post(REPORT) == 204
    [record] = caplog.records
    line = StructuredLineFormatter(console=False).format(record)
    _date, _time, _level, name, payload = line.split(" ", 4)
    assert name == "pyracast.csp"
    parsed = json.loads(payload)
    assert parsed["event"] == "csp_violation"
    assert parsed["directive"] == "img-src"
    assert parsed["blocked"] == ""
    assert parsed["document"] == ""
    assert parsed["disposition"] == ""
    assert isinstance(parsed["request_id"], str)
    assert len(parsed["request_id"]) == 32
