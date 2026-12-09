import os
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg
import pytest

from pyracast.background import deadlines
from scripts.start_postgres import production_image

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(
    os.environ.get("PYRACAST_DEAD_PEER_TEST") != "1",
    reason="needs Docker on Linux and PYRACAST_DEAD_PEER_TEST=1",
)


@dataclass(frozen=True)
class Server:
    container: str
    network: str
    address: str


def docker(*arguments: str) -> str:
    executable = shutil.which("docker")
    assert executable is not None
    return subprocess.run(  # noqa: S603 -- The Docker CLI with arguments this test builds.
        [executable, *arguments], check=True, capture_output=True, text=True, timeout=120
    ).stdout.strip()


def wait_until_accepting(address: str) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            with psycopg.connect(
                host=address, port=5432, user="postgres", dbname="postgres", connect_timeout=1
            ):
                return
        except psycopg.OperationalError:
            assert time.monotonic() < deadline, "PostgreSQL did not start"
            time.sleep(0.5)


@contextmanager
def server_on_its_own_network() -> Iterator[Server]:
    network = docker("network", "create", f"pyracast-dead-peer-{uuid.uuid4().hex}")
    container = ""
    try:
        container = docker(
            "run",
            "--detach",
            "--network",
            network,
            "--env",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            production_image(),
        )
        address = docker(
            "inspect",
            "--format",
            "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
            container,
        )
        wait_until_accepting(address)
        yield Server(container, network, address)
    finally:
        if container:
            docker("rm", "--force", "--volumes", container)
        docker("network", "rm", network)


@contextmanager
def application(server: Server, mode: str) -> Iterator[subprocess.Popen[str]]:
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith(("PG", "DJANGO"))
    }
    environment |= {
        "DJANGO_SETTINGS_MODULE": "tests.settings",
        "PGHOST": server.address,
        "PGPORT": "5432",
        "PGUSER": "postgres",
        "PGDATABASE": "postgres",
    }
    process = subprocess.Popen(  # noqa: S603 -- This interpreter on the repository's own script.
        [sys.executable, "-m", "tests.support.dead_peer", mode],
        cwd=ROOT,
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


def wait_for_active_probe(server: Server) -> None:
    deadline = time.monotonic() + 30
    query = "SELECT count(*) FROM pg_stat_activity WHERE query = 'SELECT pg_sleep(600)'"
    while docker("exec", server.container, "psql", "-U", "postgres", "-tAc", query) != "1":
        assert time.monotonic() < deadline, "the probe never reached the server"
        time.sleep(0.2)


def disconnect_and_wait(
    server: Server, process: subprocess.Popen[str], *, resume: bool
) -> tuple[float, str]:
    docker("network", "disconnect", server.network, server.container)
    disconnected = time.monotonic()
    if resume:
        assert process.stdin is not None
        process.stdin.write("go\n")
        process.stdin.flush()
    # No database call may legally outlast the statement bound.
    limit = deadlines.DATABASE_STATEMENT_SECONDS + deadlines.DATABASE_CONNECT_SECONDS + 10
    try:
        _, error = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        process.kill()
        pytest.fail("phase still blocked")
    return time.monotonic() - disconnected, error


def detection_bound() -> float:
    return float(
        deadlines.DATABASE_DEAD_PEER_SECONDS
        + deadlines.DATABASE_KEEPALIVE_INTERVAL_SECONDS
        + deadlines.DATABASE_CONNECT_SECONDS
        + 10
    )


def first_line(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    return process.stdout.readline().strip()


def test_a_dispatcher_phase_waiting_on_a_gone_database_fails_within_the_bound() -> None:
    with server_on_its_own_network() as server, application(server, "phase") as process:
        assert first_line(process) == "probe started"
        wait_for_active_probe(server)

        elapsed, error = disconnect_and_wait(server, process, resume=False)

    assert process.returncode != 0
    assert "CommandError: Failed dispatch phase(s): probe" in error
    assert elapsed < detection_bound()


def test_an_idle_kept_session_used_after_its_peer_is_gone_fails_within_the_bound() -> None:
    with server_on_its_own_network() as server, application(server, "idle") as process:
        assert first_line(process) == "idle"

        elapsed, error = disconnect_and_wait(server, process, resume=True)

    assert process.returncode != 0
    assert "OperationalError" in error
    assert elapsed < detection_bound()
