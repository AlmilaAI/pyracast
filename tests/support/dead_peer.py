"""Talks to the PostgreSQL server that PG* names until the test removes it from the network.

Mode `phase` runs one dispatcher cycle whose only phase waits in `pg_sleep`; mode `idle` keeps a
session open, then uses it again once a line arrives on stdin.
"""

import sys
from unittest.mock import patch

import django
from django.db import connection
from dramatiq.brokers.stub import StubBroker

from pyracast.background.failures import PhaseOutcome

PROBE = "SELECT pg_sleep(600)"


def probe() -> PhaseOutcome:
    print("probe started", flush=True)
    with connection.cursor() as cursor:
        cursor.execute(PROBE)
    return PhaseOutcome()


def run_phase() -> None:
    from pyracast.orchestration import dispatcher
    from pyracast.shutdown import ShutdownRequest

    with (
        patch.object(dispatcher, "make_broker", StubBroker),
        patch.object(dispatcher, "phases", lambda _actors, _now: (("probe", probe),)),
        # The server holds no schema, so no restore hold can stand on it.
        patch.object(dispatcher, "standing_hold", lambda: None),
    ):
        dispatcher.run(ShutdownRequest(), loop=False, interval=0, heartbeat=None)


def reuse_idle_session() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    print("idle", flush=True)
    sys.stdin.readline()
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")


def main(mode: str) -> None:
    django.setup()
    if mode == "phase":
        run_phase()
    else:
        reuse_idle_session()


if __name__ == "__main__":
    main(sys.argv[1])
