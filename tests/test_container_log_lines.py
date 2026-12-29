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
# Mostly characters of two to four bytes; the security line at every offset around 4096 bytes of a
# record's first line and of a further line.
LONG_RECORDS = (
    DJANGO
    + r"""
import logging
filler = ("ğ€😀a" * 1500).encode()
for end in range(4000, 4100):
    text = filler[:end].decode(errors="ignore")
    logging.getLogger("pyracast.forecasts").warning("%s%s\n%s%s", text, FORGED, text, FORGED)
"""
)
LONG_RECORDS_EACH = 100
RECORD_START = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} WARNING pyracast[.]forecasts "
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
        # The child reads its program and the text a caller would send from the environment.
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


def security_filter() -> list[str]:
    monitoring = (ROOT / "infra" / "terraform" / "monitoring.tf").read_text(encoding="utf-8")
    sink = resources(monitoring, "google_logging_project_sink")["security"]
    return filter_of(sink, monitoring, {"var.project_id": "project"})


def counted(stdout: str, stderr: str, container: str = APPLICATION) -> list[str]:
    terms = security_filter()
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


def assert_one_line_start(script: str, security_line: str) -> str:
    stdout, stderr = container_output(script, security_line)

    assert counted(stdout, stderr) == []
    assert CONTINUATION + security_line[: security_line.index("{")] in stdout + stderr
    return stdout


@pytest.mark.parametrize("writer", WRITERS)
def test_a_record_starts_one_line_whatever_line_break_its_text_carries(
    writer: str, security_line: str
) -> None:
    assert assert_one_line_start(WRITERS[writer], security_line) == ""


def test_api_error_log_emits_a_single_line_without_raw_error_text(security_line: str) -> None:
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
    assert len(stderr.splitlines()) == 1
    assert CONTINUATION not in stderr
    assert "no plant at" not in stderr
    assert "error_type=RuntimeError" in stderr


@pytest.mark.parametrize("writer", GUNICORN_WRITERS)
def test_a_gunicorn_record_starts_one_line_whatever_the_request_path_carries(
    writer: str, security_line: str
) -> None:
    assert_one_line_start(GUNICORN_WRITERS[writer], security_line)


def test_a_record_longer_than_a_docker_line_starts_no_further_entry(security_line: str) -> None:
    stdout, stderr = container_output(LONG_LINE, security_line)

    assert counted(stdout, stderr) == []
    assert stdout == ""
    assert max(len(line.encode()) for line in stderr.split("\n")) < 16 * 1024
    assert stderr.replace(CONTINUATION, "").count(security_line) == 120


def test_records_of_processes_sharing_one_pipe_start_no_line_but_their_own(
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
            env=writer_environment(LONG_RECORDS, security_line),
            stdout=write_end,
            stderr=write_end,
        )
        for _ in range(3)
    ]
    os.close(write_end)
    received = bytearray()
    # Small reads keep the pipe close to full while the writers write.
    while chunk := os.read(read_end, 1024):
        received += chunk
    os.close(read_end)

    assert [writer.wait() for writer in writers] == [0, 0, 0]
    lines = bytes(received).split(b"\n")
    assert lines.pop() == b""
    assert max(len(line) + len(b"\n") for line in lines) <= 4096
    texts = [line.decode().removesuffix("\r") for line in lines]
    starts = [text for text in texts if not text.startswith(CONTINUATION.removeprefix("\n"))]
    assert len(starts) == 3 * LONG_RECORDS_EACH
    assert [text for text in starts if not RECORD_START.match(text)] == []
    assert counted("\n".join(texts) + "\n", "") == []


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
    unreadable = " ERROR pyracast.orchestration.delivery_health health_broker_unreadable "
    assert (unreadable in result.stderr) is (broker == "unreachable")
