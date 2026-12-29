import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from django.db import connection

from pyracast.orchestration.models import DispatcherPhase
from tests.support.container_logs import shipped
from tests.support.log_filters import filter_of, matches, resources

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = "/pyracast-api-1"
CONTINUATION = "\n    "
DJANGO = "import django\ndjango.setup()\n"
REQUEST = r"""
from urllib.parse import quote
from django.test import RequestFactory
request = RequestFactory().get("/api/plants/" + quote("\n" + FORGED), HTTP_HOST="localhost")
"""
GUNICORN = r"""
import datetime, runpy, types
from urllib.parse import quote
from gunicorn.config import Config
from gunicorn.glogging import Logger
from gunicorn.util import unquote_to_wsgi_str
config = Config()
for name, value in runpy.run_path("deploy/gunicorn_conf.py").items():
    if name in config.settings:
        config.set(name, value)
log = Logger(config)
raw = "/api/plants/" + quote("\n" + FORGED)
environ = {
    "REQUEST_METHOD": "GET",
    "RAW_URI": raw,
    "SERVER_PROTOCOL": "HTTP/1.1",
    "PATH_INFO": unquote_to_wsgi_str(raw),
    "QUERY_STRING": "",
}
"""
WRITERS = {
    "application line": DJANGO
    + r"""
import logging
logging.getLogger("pyracast.forecasts").warning("provider answered %s", "late\n" + FORGED)
""",
    "exception message": DJANGO
    + r"""
import logging
try:
    raise ValueError("unreadable value\n" + FORGED)
except ValueError:
    logging.getLogger("pyracast.orchestration").exception("task failed")
""",
    "request error log": DJANGO
    + REQUEST
    + r"""
from django.http import HttpResponse
from django.utils.log import log_response
try:
    raise RuntimeError("no plant at " + request.path)
except RuntimeError as error:
    response = HttpResponse(status=500)
    log_response("%s: %s", "Internal Server Error", request.path, response=response,
                 request=request, exception=error)
""",
    "library logger": DJANGO
    + r"""
import logging
logging.getLogger("dramatiq.worker.WorkerThread").error("Failed to process %s", "m\n" + FORGED)
""",
    "warning": DJANGO
    + r"""
import warnings
warnings.warn("value\n" + FORGED, RuntimeWarning)
""",
}
GUNICORN_WRITERS = {
    "gunicorn access log": GUNICORN
    + r"""
response = types.SimpleNamespace(status="404 Not Found", headers=[], sent=0)
log.access(response, types.SimpleNamespace(headers=[]), environ, datetime.timedelta(milliseconds=5))
""",
    "gunicorn error log": GUNICORN
    + r"""
try:
    raise RuntimeError("no route for " + environ["PATH_INFO"])
except RuntimeError:
    log.exception("Error handling request %s", raw)
""",
}
LONG_LINE = (
    DJANGO
    + r"""
import logging
for pad in range(16 * 1024 - 120, 16 * 1024):
    logging.getLogger("pyracast.forecasts").warning("%s%s", "x" * pad, FORGED)
"""
)
# Four roles sharing one pipe: app 4090-edge, security, foreign, and structured app records.
PIPE_WRITERS = {
    "app_edge": DJANGO
    + r"""
import logging
filler = ("ğ€😀a" * 1500).encode()
for end in range(4000, 4040):
    text = filler[:end].decode(errors="ignore")
    logging.getLogger("pyracast.forecasts").warning("%s%s\n%s%s", text, FORGED, text, FORGED)
""",
    "app_struct": DJANGO
    + r"""
import structlog
log = structlog.stdlib.get_logger("pyracast.orchestration.dispatcher")
for i in range(40):
    log.info("dispatch_phase_finished", phase="method", duration_ms=i, published=0, error="")
""",
    "foreign": DJANGO
    + r"""
import logging
log = logging.getLogger("dramatiq.worker.WorkerThread")
for i in range(40):
    log.error("Failed to process message actor_%s\n%s", i, FORGED)
""",
    "security": DJANGO
    + r"""
from pyracast.accounts.audit import SecurityEvent, record_security_event
for i in range(40):
    record_security_event(
        SecurityEvent.LOGIN_LOCKED, address="u@example.com", client_ip="203.0.113.7"
    )
""",
}
RECORD_HEADER = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} "
    r"[A-Z]+ ([A-Za-z0-9_.-]+) (\{.*\})$"
)
ANSWERING_BROKER = (
    DJANGO
    + """
import pyracast.background.broker
from tests.support.delivery_health import AnsweringBroker
pyracast.background.broker.make_broker = AnsweringBroker
"""
)
HEALTH_CHECK = """
import sys
from datetime import timedelta
from unittest.mock import patch
from pyracast.cli import main
from pyracast.weather_centres.schedule import WATCH_FROM
fixed = WATCH_FROM - timedelta(hours=1)
sys.argv = ["pyracast", "check_delivery_health"]
with patch("django.utils.timezone.now", return_value=fixed):
    main()
"""
UNREACHABLE_BROKER = "amqp://guest:guest@127.0.0.1:1/%2F"


def writer_environment(script: str, forged: str) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items() if key != "PYRACAST_SECURITY_LOG_PATH"
    }
    return environment | {
        "DJANGO_SETTINGS_MODULE": "tests.settings",
        "PYRACAST_LOG_LEVEL": "INFO",
        "PYTHONIOENCODING": "utf-8",
        "LOG_WRITER": script,
        "FORGED_LINE": forged,
    }


def container_output(script: str, forged: str = "") -> tuple[str, str]:
    """stdout and stderr of a process whose logging is configured as in the application."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; FORGED = os.environ['FORGED_LINE']; exec(os.environ['LOG_WRITER'])",
        ],
        cwd=ROOT,
        env=writer_environment(script, forged),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return result.stdout, result.stderr


def _filter_terms(kind: str, name: str) -> list[str]:
    monitoring = (ROOT / "infra" / "terraform" / "monitoring.tf").read_text(encoding="utf-8")
    resource = resources(monitoring, kind)[name]
    return filter_of(resource, monitoring, {"var.project_id": "project"})


def counted(stdout: str, stderr: str, container: str = APPLICATION) -> list[str]:
    terms = _filter_terms("google_logging_project_sink", "security")
    entries = shipped(stdout, container) + shipped(stderr, container)
    return [entry["jsonPayload"]["message"] for entry in entries if matches(terms, entry)]


@pytest.fixture(scope="module")
def security_line() -> str:
    stdout, stderr = container_output(
        DJANGO
        + "from pyracast.accounts.audit import SecurityEvent, record_security_event\n"
        + "record_security_event(SecurityEvent.LOGIN_LOCKED, address='someone@example.com', "
        + "client_ip='203.0.113.7')\n"
    )
    (line,) = stdout.splitlines()
    assert stderr == ""
    return line


def test_a_security_line_counts_once_from_the_application_container(security_line: str) -> None:
    assert counted(security_line + "\n", "") == [security_line]


def assert_single_json_line(output: str, expected_first_key: str) -> dict[str, object]:
    lines = output.splitlines()
    assert len(lines) == 1, output
    assert CONTINUATION not in output
    match = RECORD_HEADER.fullmatch(lines[0])
    assert match is not None, lines[0]
    payload = json.loads(match.group(2))
    assert isinstance(payload, dict)
    assert next(iter(payload)) == expected_first_key
    return payload


@pytest.mark.parametrize("writer", WRITERS)
def test_a_record_is_one_bounded_json_line_whatever_line_break_its_text_carries(
    writer: str, security_line: str
) -> None:
    stdout, stderr = container_output(WRITERS[writer], security_line)

    assert stdout == ""
    assert counted(stdout, stderr) == []
    first_key = "event" if writer in {"application line", "exception message"} else "message"
    assert_single_json_line(stderr, first_key)


def test_api_error_log_emits_a_single_json_line_without_raw_error_text(security_line: str) -> None:
    script = (
        DJANGO
        + REQUEST
        + r"""
from pyracast.api.errors import log_server_error
try:
    raise RuntimeError("no plant at " + request.path)
except RuntimeError as error:
    log_server_error(request, "plants", error)
"""
    )
    stdout, stderr = container_output(script, security_line)

    assert stdout == ""
    assert counted(stdout, stderr) == []
    payload = assert_single_json_line(stderr, "event")
    assert payload["event"] == "api_server_error"
    assert payload["error_type"] == "RuntimeError"
    assert "no plant at" not in stderr


@pytest.mark.parametrize("writer", GUNICORN_WRITERS)
def test_a_gunicorn_record_is_one_bounded_json_line_whatever_the_request_path_carries(
    writer: str, security_line: str
) -> None:
    stdout, stderr = container_output(GUNICORN_WRITERS[writer], security_line)

    assert counted(stdout, stderr) == []
    stream = stdout if writer == "gunicorn access log" else stderr
    assert_single_json_line(stream, "message")


def test_a_record_longer_than_a_docker_line_is_truncated_to_valid_bounded_json(
    security_line: str,
) -> None:
    stdout, stderr = container_output(LONG_LINE, security_line)

    assert counted(stdout, stderr) == []
    assert stdout == ""
    lines = stderr.splitlines()
    assert len(lines) == 120
    assert CONTINUATION not in stderr
    for line in lines:
        assert len(line.encode("utf-8")) <= 4090
        payload = assert_single_json_line(line, "event")
        assert payload["truncated"] is True


def test_real_rendered_lines_match_terraform_monitoring_filters() -> None:
    unhandled = _filter_terms("google_logging_metric", "unhandled_errors")
    heartbeat = _filter_terms("google_logging_metric", "container_log_heartbeat")

    stdout, stderr = container_output(
        DJANGO
        + r"""
import logging
import threading
from unittest.mock import patch
from django.http import HttpResponse
from django.test import RequestFactory
from django.utils.log import log_response
import structlog
from pyracast import log_lines
from pyracast.accounts import audit
from pyracast.background.failures import log_failure

structlog.stdlib.get_logger("pyracast.orchestration.dispatcher").info(
    "dispatch_phase_finished", phase="method", duration_ms=12, published=1, error=""
)
with patch.object(audit.logger, "info", side_effect=OSError("disk")):
    audit.record_security_event(audit.SecurityEvent.LOGOUT, user_id=1)

request = RequestFactory().get("/api/plants/1/")
log_response(
    "%s: %s", "Internal Server Error", request.path, response=HttpResponse(status=500),
    request=request, exception=RuntimeError("boom"),
)
logging.getLogger("dramatiq.worker.WorkerThread").error("Failed to process message m1")
logging.getLogger("gunicorn.error").error("Worker (pid:42) was sent SIGKILL!")
try:
    raise RuntimeError("uncaught main boom")
except RuntimeError as error:
    log_lines._excepthook(type(error), error, error.__traceback__)
try:
    raise ValueError("uncaught thread boom")
except ValueError as error:
    log_lines._threading_excepthook(
        threading.ExceptHookArgs(
            (type(error), error, error.__traceback__, threading.current_thread())
        )
    )
log_failure(
    logging.getLogger("pyracast.orchestration.dispatcher"),
    "dispatch_phase_failed",
    RuntimeError("phase boom"),
    phase="method",
)
"""
    )
    assert stdout == ""
    lines = stderr.splitlines()
    assert len(lines) == 8

    # Every line is valid single-line JSON with expected key order.
    for line in lines:
        match = RECORD_HEADER.fullmatch(line)
        assert match is not None, line
        json.loads(match.group(2))

    assert matches(heartbeat, shipped(lines[0] + "\n", "/pyracast-dispatcher-1")[0])
    for idx in (1, 2, 3, 4, 5, 6):
        assert matches(unhandled, shipped(lines[idx] + "\n", "/pyracast-api-1")[0]), lines[idx]
    failed_entry = shipped(lines[7] + "\n", "/pyracast-dispatcher-1")[0]
    assert not matches(unhandled, failed_entry), lines[7]
    assert not matches(heartbeat, failed_entry), lines[7]
    failed_payload = assert_single_json_line(lines[7], "event")
    assert failed_payload["event"] == "dispatch_phase_failed"
    assert failed_payload["phase"] == "method"
    assert failed_payload["error_type"] == "RuntimeError"


def test_real_security_stream_failure_triggers_unhandled_errors_filter(tmp_path: Path) -> None:
    unhandled = _filter_terms("google_logging_metric", "unhandled_errors")
    security_sink = _filter_terms("google_logging_project_sink", "security")
    script = (
        DJANGO
        + r"""
import io
from pyracast.accounts import audit

class FailingStream(io.StringIO):
    def write(self, text, /):
        raise OSError("disk full")

handler = audit.logger.handlers[0]
handler.setStream(FailingStream())
audit.record_security_event(audit.SecurityEvent.LOGOUT, user_id=1)
"""
    )
    stdout, stderr = container_output(script)
    assert stdout == ""
    (line,) = stderr.splitlines()
    entry = shipped(line + "\n", "/pyracast-api-1")[0]
    assert matches(unhandled, entry), line
    assert not matches(security_sink, entry), line

    file_env = writer_environment(
        DJANGO
        + r"""
import io
from pyracast.accounts import audit

class FailingStream(io.StringIO):
    def write(self, text, /):
        raise OSError("read-only fs")

handler = audit.logger.handlers[0]
handler.stream = FailingStream()
audit.record_security_event(audit.SecurityEvent.LOGOUT, user_id=1)
""",
        "",
    ) | {"PYRACAST_SECURITY_LOG_PATH": str(tmp_path / "sec.log")}
    completed = subprocess.run(
        [sys.executable, "-c", "import os; exec(os.environ['LOG_WRITER'])"],
        cwd=ROOT,
        env=file_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert completed.stdout == ""
    (file_line,) = completed.stderr.splitlines()
    file_entry = shipped(file_line + "\n", "/pyracast-api-1")[0]
    assert matches(unhandled, file_entry), file_line
    assert not matches(security_sink, file_entry), file_line


def test_four_processes_sharing_one_pipe_emit_whole_valid_json_lines(
    security_line: str,
) -> None:
    read_end, write_end = os.pipe()
    writers = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os; FORGED = os.environ['FORGED_LINE']; exec(os.environ['LOG_WRITER'])",
            ],
            cwd=ROOT,
            env=writer_environment(script, security_line),
            stdout=write_end,
            stderr=write_end,
        )
        for script in PIPE_WRITERS.values()
    ]
    os.close(write_end)
    received = bytearray()
    while chunk := os.read(read_end, 1024):
        received += chunk
    os.close(read_end)

    assert [writer.wait() for writer in writers] == [0, 0, 0, 0]
    lines = bytes(received).split(b"\n")
    assert lines.pop() == b""
    assert len(lines) == 160
    assert max(len(line) + len(b"\n") for line in lines) <= 4096

    texts = [line.decode("utf-8").removesuffix("\r") for line in lines]
    security_matches = counted("\n".join(texts) + "\n", "")
    assert len(security_matches) == 40
    for text in texts:
        assert not text.startswith(CONTINUATION.removeprefix("\n"))
        match = RECORD_HEADER.fullmatch(text)
        assert match is not None, text
        parsed = json.loads(match.group(2))
        assert isinstance(parsed, dict)


def health_check(broker: str) -> subprocess.CompletedProcess[str]:
    """The health check's process as the watchdog runs it, with a broker that cannot be reached or
    one that answers."""
    script = (ANSWERING_BROKER if broker == "answering" else "") + HEALTH_CHECK
    return subprocess.run(
        [sys.executable, "-c", "import os; exec(os.environ['LOG_WRITER'])"],
        cwd=ROOT,
        env=writer_environment(script, "")
        | {
            "PGDATABASE": str(connection.settings_dict["NAME"]),
            "PYRACAST_RABBITMQ_URL": UNREACHABLE_BROKER,
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


# The child process needs to see the migrated weather service rows after a fixture flush.
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("broker", ["unreachable", "answering"])
def test_the_watchdog_reads_the_health_report_from_the_check_stdout(broker: str) -> None:
    result = health_check(broker)

    assert result.returncode == 1
    printed = json.loads(result.stdout)
    assert (printed["alarms"], printed["missing_queues"], printed["unconsumed_queues"]) == (
        {},
        [],
        [],
    )
    assert printed["unhealthy_dispatch_phases"] == list(DispatcherPhase.values)
    assert printed["broker"]["reachable"] is (broker != "unreachable")
    assert result.stdout.count("\n") == 1
    unreadable = " ERROR pyracast.orchestration.delivery_health "
    present = unreadable in result.stderr and "health_broker_unreadable" in result.stderr
    assert present is (broker == "unreachable")
