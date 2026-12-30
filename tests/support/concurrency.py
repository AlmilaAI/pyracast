import gc
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock
from typing import Literal

import pytest
from django.db import connection, connections, transaction
from django.db.models import Model

WAIT_SECONDS = 10


def _waits_for(holder_pid: int, waiter_pid: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder_pid, waiter_pid])
        row = cursor.fetchone()
    return bool(row and row[0])


def _backend_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


class _Watch:
    """Waits until the waiter blocks on the holder; a wait that runs out says what stood still."""

    def __init__(self, pids: dict[str, int]) -> None:
        self._pids = pids
        self._restart()

    def _restart(self) -> None:
        self._began = time.monotonic()
        self._collected = gc.get_stats()[2]
        self._looks = 0
        self._longest_look = 0.0

    def waiter_blocks[T](self, waiting: Future[T]) -> bool:
        # False once the waiter has finished without being seen behind the holder.
        self._restart()
        while not waiting.done():
            if "waiter" in self._pids and self._look():
                return True
            assert time.monotonic() - self._began < WAIT_SECONDS, self.report()
            time.sleep(0.02)
        return False

    def _look(self) -> bool:
        began = time.monotonic()
        blocked = _waits_for(self._pids["holder"], self._pids["waiter"])
        self._looks += 1
        self._longest_look = max(self._longest_look, time.monotonic() - began)
        return blocked

    def report(self) -> str:
        waited = time.monotonic() - self._began
        collected = gc.get_stats()[2]
        collections = collected["collections"] - self._collected["collections"]
        collecting = collected["duration"] - self._collected["duration"]
        # The stacks come first: the threads go on while the database answers.
        stacks = _thread_stacks()
        return "\n".join(
            [
                f"Waited {waited:.2f} s of {WAIT_SECONDS} s; {self._looks} looks at the lock, "
                f"the longest {self._longest_look:.2f} s; "
                f"{collections} full garbage collections, {collecting:.2f} s.",
                *_database_sessions({pid: role for role, pid in self._pids.items()}),
                *stacks,
            ]
        )


def _database_sessions(roles: dict[int, str]) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pid, state, wait_event_type, wait_event, pg_blocking_pids(pid), "
            "clock_timestamp() - state_change, left(query, 200) "
            "FROM pg_stat_activity WHERE datname = current_database() ORDER BY pid"
        )
        rows = cursor.fetchall()
    return [
        f"Session {pid} ({roles.get(pid, 'other')}): {state} for {since}, "
        f"waits for {kind}/{event}, blocked by {blockers}: {query}"
        for pid, state, kind, event, blockers, since, query in rows
    ]


def _thread_stacks() -> list[str]:
    frames = sys._current_frames()
    return [
        f"Thread {thread.name}:\n{''.join(traceback.format_stack(frames[thread.ident]))}"
        for thread in threading.enumerate()
        if thread is not threading.current_thread() and thread.ident in frames
    ]


def behind_open_transaction[T, U](
    holder: Callable[[], T],
    waiter: Callable[[], U],
    *,
    expect_waiter: Literal["blocks", "returns"] | None = None,
    before_release: Callable[[], None] | None = None,
) -> tuple[T, U]:
    # The holder commits only once the waiter blocks on one of its locks (or has finished), so
    # whatever the waiter reads before it blocks comes from the state before the holder's change.
    # `expect_waiter` asserts which of the two happened while the holder was still open.
    held, release = Event(), Event()
    pids: dict[str, int] = {}

    def hold() -> T:
        try:
            with transaction.atomic():
                result = holder()
                pids["holder"] = _backend_pid()
                held.set()
                assert release.wait(timeout=10)
            return result
        finally:
            connections.close_all()

    def wait() -> U:
        try:
            pids["waiter"] = _backend_pid()
            return waiter()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(hold)
        try:
            assert held.wait(timeout=10), holding.exception(timeout=0)
            waiting = pool.submit(wait)
            blocked = _Watch(pids).waiter_blocks(waiting)
            if expect_waiter is not None:
                assert pids["holder"] != pids["waiter"]
                expected = "block on" if expect_waiter == "blocks" else "return before"
                assert blocked == (expect_waiter == "blocks"), (
                    f"Expected the waiter to {expected} the open holder."
                )
            if before_release is not None:
                before_release()
        finally:
            release.set()
        return holding.result(timeout=20), waiting.result(timeout=20)


def behind_held_statement[T, U](
    matches: Callable[[str], bool], holder: Callable[[], T], waiter: Callable[[], U]
) -> tuple[T, U]:
    # The holder's first statement that `matches` runs in a transaction of its own, kept open
    # until the waiter blocks on one of its locks (or has finished); then it commits.
    held, release = Event(), Event()
    pids: dict[str, int] = {}

    def hold(execute: Callable[..., object], sql: str, *args: object) -> object:
        if held.is_set() or not matches(sql):
            return execute(sql, *args)
        with transaction.atomic():
            result = execute(sql, *args)
            held.set()
            assert release.wait(timeout=20)
        return result

    def run[R](name: str, action: Callable[[], R]) -> R:
        try:
            pids[name] = _backend_pid()
            if name == "waiter":
                return action()
            with connection.execute_wrapper(hold):
                return action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(run, "holder", holder)
        try:
            deadline = time.monotonic() + WAIT_SECONDS
            while not held.is_set():
                assert not holding.done(), holding.exception(timeout=0)
                assert time.monotonic() < deadline
                time.sleep(0.02)
            waiting = pool.submit(run, "waiter", waiter)
            _Watch(pids).waiter_blocks(waiting)
        finally:
            release.set()
        return holding.result(timeout=20), waiting.result(timeout=20)


def paused_in[T, U](
    monkeypatch: pytest.MonkeyPatch,
    owner: object,
    step: str,
    holder: Callable[[], T],
    other: Callable[[], U],
    *,
    after: bool = False,
    require_blocking: bool = False,
) -> tuple[T, U]:
    # The holder pauses when it calls `owner.step`, keeping every lock it took before; it goes on
    # once the other client waits for one of those locks or has finished.
    original = getattr(owner, step)
    paused, resume = Event(), Event()
    pids: dict[str, int] = {}
    watch = _Watch(pids)

    def pause(*args: object, **kwargs: object) -> object:
        result = original(*args, **kwargs) if after else None
        paused.set()
        assert resume.wait(timeout=20)
        return result if after else original(*args, **kwargs)

    def run[R](name: str, action: Callable[[], R]) -> R:
        try:
            pids[name] = _backend_pid()
            return action()
        finally:
            connections.close_all()

    monkeypatch.setattr(owner, step, pause)
    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(run, "holder", holder)
        try:
            assert paused.wait(timeout=WAIT_SECONDS), watch.report()
            reaching = pool.submit(run, "waiter", other)
            blocked = watch.waiter_blocks(reaching)
            assert blocked or not require_blocking, "The second transaction never blocked."
        finally:
            resume.set()
        return holding.result(timeout=20), reaching.result(timeout=20)


def committed_elsewhere[T](action: Callable[[], T]) -> T:
    # Runs the action in its own transaction on another connection and returns once it commits.
    def run() -> T:
        try:
            with transaction.atomic():
                return action()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(run).result(timeout=20)


@contextmanager
def short_lock_timeout() -> Iterator[None]:
    with connection.cursor() as cursor:
        cursor.execute("SET lock_timeout = '300ms'")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("RESET lock_timeout")


@contextmanager
def row_locked_elsewhere(model: type[Model], pk: int) -> Iterator[None]:
    held, release = Event(), Event()

    def hold() -> None:
        try:
            with transaction.atomic():
                model._default_manager.select_for_update().get(pk=pk)
                held.set()
                assert release.wait(timeout=30)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold)
        try:
            assert held.wait(timeout=10)
            yield
        finally:
            release.set()
            holder.result(timeout=10)


@contextmanager
def locks_until_waited_for(model: type[Model]) -> Iterator[Callable[[int], None]]:
    """Gives a function that has another connection lock a row, which lets go once this one waits
    for it or the block ends."""
    waiter, held, ended = _backend_pid(), Event(), Event()

    def hold(pk: int) -> None:
        try:
            with transaction.atomic():
                model._default_manager.select_for_update().get(pk=pk)
                holder = _backend_pid()
                held.set()
                while not _waits_for(holder, waiter) and not ended.wait(0.02):
                    pass
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        holding: list[Future[None]] = []

        def lock(pk: int) -> None:
            holding.append(pool.submit(hold, pk))
            assert held.wait(timeout=10)

        try:
            yield lock
        finally:
            ended.set()
            for holder in holding:
                holder.result(timeout=10)


class FirstRead:
    """An outside read whose first call waits until released; every call is counted."""

    def __init__(self) -> None:
        self.entered, self.released = Event(), Event()
        self._count = 0
        self._lock = Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return self._count

    def wait_if_first(self) -> None:
        with self._lock:
            self._count += 1
            first = self._count == 1
        if first:
            self.entered.set()
            assert self.released.wait(timeout=20)


def _on_own_connection[T](action: Callable[[], T]) -> T:
    try:
        return action()
    finally:
        connections.close_all()


def delivered_again_while_first_reads[S](
    first_read: FirstRead, deliver: Callable[[], object], state: Callable[[], S]
) -> S:
    # The first delivery is held inside its first outside read; the second runs on its own
    # connection and must finish meanwhile, leaving `state` as the first delivery's claim left it.
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_on_own_connection, deliver)
        try:
            assert first_read.entered.wait(timeout=10), first.exception(timeout=0)
            held = state()
            assert pool.submit(_on_own_connection, deliver).result(timeout=20) is None
            assert state() == held
        finally:
            first_read.released.set()
        assert first.result(timeout=20) is None
    return held
