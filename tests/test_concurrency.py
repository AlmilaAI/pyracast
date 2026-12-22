import re
import time
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event

import pytest
from django.db import connection, connections, transaction

from tests.support import concurrency
from tests.support.concurrency import _backend_pid, _waits_for, paused_in

pytestmark = pytest.mark.django_db(transaction=True)


def test_lock_observation_identifies_the_waiter_instead_of_an_unrelated_session() -> None:
    held, release = Event(), Event()
    holder_pid: Queue[int] = Queue()
    waiter_pid: Queue[int] = Queue()

    def hold() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid(), pg_advisory_xact_lock(46301)")
                holder_pid.put(cursor.fetchone()[0])
                held.set()
                assert release.wait(timeout=10)
        finally:
            connections.close_all()

    def wait() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                waiter_pid.put(cursor.fetchone()[0])
                cursor.execute("SELECT pg_advisory_xact_lock(46301)")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(hold)
        try:
            assert held.wait(timeout=10)
            holder = holder_pid.get(timeout=5)
            waiting = pool.submit(wait)
            waiter = waiter_pid.get(timeout=5)
            deadline = time.monotonic() + 5
            with connection.cursor() as cursor:
                while True:
                    cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder, waiter])
                    if cursor.fetchone()[0]:
                        break
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                cursor.execute("SELECT pg_backend_pid()")
                unrelated = cursor.fetchone()[0]
            assert _waits_for(holder, waiter)
            assert not _waits_for(holder, unrelated)
        finally:
            release.set()
        holding.result(timeout=10)
        waiting.result(timeout=10)


class _Holder:
    @staticmethod
    def step() -> None:
        pass


def test_a_wait_that_runs_out_names_the_blocker_and_what_every_thread_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waiter_pid: Queue[int] = Queue()

    def cancel_the_waiter_after_the_step() -> None:
        _Holder.step()
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_cancel_backend(%s)", [waiter_pid.get(timeout=5)])

    def wait_for_a_third_session() -> None:
        waiter_pid.put(_backend_pid())
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(46302)")

    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(46302)")
        third = _backend_pid()

        def time_runs_out_behind_the_third_session(_holder: int, waiter: int) -> bool:
            if _waits_for(third, waiter):
                monkeypatch.setattr(concurrency, "WAIT_SECONDS", 0)
            return False

        monkeypatch.setattr(concurrency, "_waits_for", time_runs_out_behind_the_third_session)
        with pytest.raises(AssertionError) as stalled:
            paused_in(
                monkeypatch,
                _Holder,
                "step",
                cancel_the_waiter_after_the_step,
                wait_for_a_third_session,
            )

    report = str(stalled.value)
    assert re.search(
        r"\(waiter\): active .* waits for Lock/advisory, blocked by "
        rf"\[{third}\]: SELECT pg_advisory_lock",
        report,
    )
    assert re.search(r"\(holder\): idle ", report)
    assert "in wait_for_a_third_session" in report
    assert "in pause" in report
    assert "full garbage collections" in report
