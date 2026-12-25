import re
from collections.abc import Iterator
from typing import Any

from tests.support.workflows import commands, workflow, workflow_files

# Linux gives ports from 32768 up to outgoing connections, so a download on the runner may hold one
# at the moment a server binds it.
FIRST_OUTGOING_PORT = 32768
PUBLISHED_PORT = re.compile(r"(?:-p|--publish)[ =](?:[\d.]+:)?(\d+):\d+")


def jobs_with_steps() -> Iterator[dict[str, Any]]:
    for path in workflow_files():
        yield from (job for job in workflow(path.name)["jobs"].values() if "steps" in job)


def database_ports() -> list[int]:
    return [
        int(job["env"]["PGPORT"])
        for job in jobs_with_steps()
        if "scripts.start_postgres" in commands(job)
    ]


def published_ports() -> list[int]:
    return [
        int(port) for job in jobs_with_steps() for port in PUBLISHED_PORT.findall(commands(job))
    ]


def test_every_hosted_database_uses_the_same_port() -> None:
    assert len(set(database_ports())) == 1


def test_no_hosted_server_binds_a_port_that_outgoing_connections_take() -> None:
    taken = [
        port for port in [*database_ports(), *published_ports()] if port >= FIRST_OUTGOING_PORT
    ]

    assert not taken
