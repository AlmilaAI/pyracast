import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event, Lock
from typing import Literal

import pytest
from django.db import connection, connections, transaction
from django.db.models import Model

# A hosted run once needed more than ten seconds before its client reached the lock.
REACHES_LOCK_SECONDS = 30


def _waits_for(holder_pid: int, waiter_pid: int) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT %s = ANY(pg_blocking_pids(%s))", [holder_pid, waiter_pid])
        row = cursor.fetchone()
    return bool(row and row[0])


def _activity(pid: int | None) -> object:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT state, wait_event_type, wait_event, query FROM pg_stat_activity WHERE pid = %s",
            [pid],
        )
        return cursor.fetchone()


def behind_open_transaction[T, U](
    holder: Callable[[], T],
    waiter: Callable[[], U],
    *,
    expect_waiter: Literal["blocks", "returns"] | None = None,
) -> tuple[T, U]:
    # The holder commits only once the waiter blocks on one of its locks (or has finished), so
    # whatever the waiter reads before it blocks comes from the state before the holder's change.
    # `expect_waiter` asserts which of the two happened while the holder was still open.
    held, release = Event(), Event()
    holder_pid: list[int] = []
    waiter_pid: list[int] = []
    waiter_ready = Event()

    def hold() -> T:
        try:
            with transaction.atomic():
                result = holder()
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    holder_pid.extend(cursor.fetchone() or ())
                held.set()
                assert release.wait(timeout=10)
            return result
        finally:
            connections.close_all()

    def wait() -> U:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                waiter_pid.extend(cursor.fetchone() or ())
            waiter_ready.set()
            return waiter()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        holding = pool.submit(hold)
        try:
            assert held.wait(timeout=10), holding.exception(timeout=0)
            waiting = pool.submit(wait)
            assert waiter_ready.wait(timeout=10)
            deadline = time.monotonic() + 10
            blocked = False
            while not waiting.done():
                if blocked := _waits_for(holder_pid[0], waiter_pid[0]):
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
            if expect_waiter is not None:
                assert holder_pid[0] != waiter_pid[0]
                expected = "block on" if expect_waiter == "blocks" else "return before"
                assert blocked == (expect_waiter == "blocks"), (
                    f"Expected the waiter to {expected} the open holder."
                )
        finally:
            release.set()
        return holding.result(timeout=20), waiting.result(timeout=20)


def _backend_pid() -> int:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_backend_pid()")
        row = cursor.fetchone()
    assert row is not None
    return int(row[0])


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
            deadline = time.monotonic() + 10
            while not held.is_set():
                assert not holding.done(), holding.exception(timeout=0)
                assert time.monotonic() < deadline
                time.sleep(0.02)
            waiting = pool.submit(run, "waiter", waiter)
            while "waiter" not in pids or not _waits_for(pids["holder"], pids["waiter"]):
                if waiting.done():
                    break
                assert time.monotonic() < deadline
                time.sleep(0.02)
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

    def pause(*args: object, **kwargs: object) -> object:
        result = original(*args, **kwargs) if after else None
        paused.set()
        assert resume.wait(timeout=REACHES_LOCK_SECONDS + 10)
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
            assert paused.wait(timeout=10)
            reaching = pool.submit(run, "other", other)
            deadline = time.monotonic() + REACHES_LOCK_SECONDS
            while "other" not in pids or not _waits_for(pids["holder"], pids["other"]):
                if reaching.done():
                    assert not require_blocking, "The second transaction never blocked."
                    break
                assert time.monotonic() < deadline, (
                    f"The other client never reached the lock: {_activity(pids.get('other'))}"
                )
                time.sleep(0.02)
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
