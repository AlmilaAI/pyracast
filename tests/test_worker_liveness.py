import importlib
import runpy
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any

import dramatiq
import pytest
from django.core.management import call_command
from dramatiq import Worker
from dramatiq.brokers.stub import StubBroker
from dramatiq.middleware import SkipMessage

from pyracast.background.deadlines import ACTORS
from pyracast.orchestration.management.commands import worker as worker_command

START = 5000.0


def liveness() -> ModuleType:
    return importlib.import_module("pyracast.background.liveness")


def middleware() -> ModuleType:
    return importlib.import_module("pyracast.background.liveness_middleware")


class Skipping(dramatiq.Middleware):
    def before_process_message(self, broker: dramatiq.Broker, message: Any) -> None:
        raise SkipMessage("too old")


@contextmanager
def watched_worker(
    directory: Path,
    run: Callable[[], None],
    *,
    name: str = "collect_forecast",
    queued_before_start: bool = False,
    skipped: bool = False,
) -> Iterator[Callable[[], None]]:
    broker = StubBroker()
    broker.add_middleware(
        middleware().ThreadLiveness(directory, clock=lambda: START),
        before=type(broker.middleware[0]),
    )
    if skipped:
        broker.add_middleware(Skipping())
    actor = dramatiq.actor(broker=broker, actor_name=name, queue_name="default", max_retries=0)(
        lambda: run()
    )
    if queued_before_start:
        actor.send()
    worker = Worker(broker, worker_threads=1, worker_timeout=50)

    def finish() -> None:
        broker.join(actor.queue_name, timeout=10_000, fail_fast=False)
        worker.join()

    worker.start()
    try:
        if not queued_before_start:
            actor.send()
        yield finish
    finally:
        worker.stop(timeout=10_000)
        broker.close()


def wait_for_record(directory: Path) -> None:
    deadline = time.monotonic() + 10
    while not list(directory.glob("*.json")):
        assert time.monotonic() < deadline, "no busy record appeared"
        time.sleep(0.01)


def blocked_until(released: threading.Event) -> Callable[[], None]:
    def run() -> None:
        assert released.wait(10)

    return run


def bound_of(name: str) -> float:
    return float(middleware().liveness_bound(name).total_seconds())


def check(directory: Path, now: float, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(liveness(), "monotonic", lambda: now)
    return int(liveness().main([str(directory)]))


@pytest.mark.parametrize("name", sorted(ACTORS))
def test_a_thread_is_stuck_only_once_it_runs_past_its_actors_bound(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = tmp_path / "liveness"
    released = threading.Event()
    bound = bound_of(name)

    with watched_worker(directory, blocked_until(released), name=name) as finish:
        wait_for_record(directory)
        assert check(directory, START + bound - 1, monkeypatch) == 0
        assert check(directory, START + bound + 1, monkeypatch) == 1
        assert capsys.readouterr().out.split() == [name]
        released.set()
        finish()

    assert list(directory.iterdir()) == []
    assert check(directory, START + bound + 1, monkeypatch) == 0


def test_the_bound_is_the_actors_longest_run_plus_the_slack() -> None:
    deadlines = importlib.import_module("pyracast.background.deadlines")

    for name, bound in ACTORS.items():
        expected = bound.longest_run + deadlines.WORKER_LIVENESS_SLACK
        assert middleware().liveness_bound(name) == expected
    assert middleware().liveness_bound("unknown") == (
        deadlines.DRAIN + deadlines.WORKER_LIVENESS_SLACK
    )


def fails() -> None:
    raise RuntimeError("job failed")


@pytest.mark.parametrize(("run", "skipped"), [(fails, False), (lambda: None, True)])
def test_a_message_that_raises_or_is_skipped_leaves_no_record(
    run: Callable[[], None], skipped: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "liveness"

    with watched_worker(directory, run, skipped=skipped) as finish:
        finish()

    assert list(directory.iterdir()) == []
    assert check(directory, START + 10 * bound_of("collect_forecast"), monkeypatch) == 0


def test_a_message_queued_before_the_worker_starts_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "liveness"
    released = threading.Event()

    with watched_worker(directory, blocked_until(released), queued_before_start=True) as finish:
        wait_for_record(directory)
        assert check(directory, START + bound_of("collect_forecast") + 1, monkeypatch) == 1
        released.set()
        finish()


def test_a_missing_directory_is_unhealthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert check(tmp_path / "never-created", START, monkeypatch) == 1


@pytest.mark.parametrize("name", ["1234.json.tmp", ".1234.json"])
def test_files_that_are_not_finished_records_are_ignored(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / name).write_text('{"actor": "collect_forecast", "deadline": 0}')

    assert check(tmp_path, START, monkeypatch) == 0


@pytest.mark.parametrize(
    ("deadline", "status", "printed"), [(0.0, 1, ["collect_forecast"]), (1e12, 0, [])]
)
def test_the_container_check_runs_the_module_and_exits_with_its_verdict(
    deadline: float,
    status: int,
    printed: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    liveness().mark_busy(tmp_path, 1, "collect_forecast", deadline)
    monkeypatch.setattr(sys, "argv", ["liveness", str(tmp_path)])
    monkeypatch.delitem(sys.modules, "pyracast.background.liveness")

    with pytest.raises(SystemExit) as exited:
        runpy.run_module("pyracast.background.liveness", run_name="__main__")

    assert exited.value.code == status
    assert capsys.readouterr().out.split() == printed


def test_a_record_removed_while_it_is_read_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    liveness().mark_busy(tmp_path, 1, "collect_forecast", 0.0)
    liveness().mark_busy(tmp_path, 2, "send_outbound_mail", 0.0)
    read = Path.read_text

    def finished_meanwhile(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == "1.json":
            path.unlink()
            raise FileNotFoundError(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", finished_meanwhile)

    assert liveness().stuck_actors(tmp_path, START) == ["send_outbound_mail"]


def test_the_worker_command_records_every_message_before_any_other_middleware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[type[dramatiq.Middleware]]] = []
    broker = StubBroker()

    class Recorded:
        def __init__(self, broker: dramatiq.Broker, **_options: object) -> None:
            seen.append([type(item) for item in broker.middleware])

        def start(self) -> None:
            raise KeyboardInterrupt

        def stop(self, timeout: int) -> None:
            pass

    monkeypatch.setattr(worker_command, "make_broker", lambda: broker)
    monkeypatch.setattr(worker_command, "Worker", Recorded)

    call_command("worker", "--threads", "1", "--liveness-dir", str(tmp_path / "liveness"))

    ((first, *_rest),) = seen
    assert first is middleware().ThreadLiveness
