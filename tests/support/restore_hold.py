"""The steps a database restore and its operator take, as the host runs them: the restore's hold
once the archive is back and before any process starts, then the operator's preview and lift."""

import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from io import StringIO
from typing import Any

import pytest
from django.core.management import CommandError, call_command
from dramatiq import Message, Worker
from dramatiq.brokers.stub import StubBroker

from pyracast.orchestration import dispatcher
from pyracast.orchestration.kinds import OUTBOUND_MAIL, REMINDER

ARCHIVE = "postgres/2026/11/10/20261110T065800Z-prerelease-0123456789abcdef.dump"
RECOVERY = re.compile(r"^Recovery id: (\S+)$", re.MULTILINE)
PROPOSED = re.compile(r"^Proposed cutoff: (\S+)$", re.MULTILINE)
MAIL = OUTBOUND_MAIL.actor
REMINDERS = REMINDER.actor


def run(name: str, *arguments: str) -> str | None:
    """The command's output; None at a release before the restore hold, which held nothing."""
    output = StringIO()
    try:
        call_command(name, *arguments, stdout=output)
    except CommandError as error:
        if str(error).startswith("Unknown command"):
            return None
        raise
    return output.getvalue()


def hold(archive: str = ARCHIVE) -> str | None:
    """The recovery id of the hold the restore sets."""
    output = run("hold_after_restore", "--archive", archive)
    found = None if output is None else RECOVERY.search(output)
    return None if found is None else found[1]


def preview(username: str, suppress_through: datetime | None = None) -> str:
    chosen = (
        () if suppress_through is None else ("--suppress-through", suppress_through.isoformat())
    )
    return run("lift_restore_hold", "--username", username, "--dry-run", *chosen) or ""


def proposed_cutoff(previewed: str) -> datetime | None:
    found = PROPOSED.search(previewed)
    return None if found is None else datetime.fromisoformat(found[1])


def lift(username: str, recovery: str | None, suppress_through: datetime) -> str:
    return (
        run(
            "lift_restore_hold",
            "--username",
            username,
            "--recovery",
            str(recovery),
            "--suppress-through",
            suppress_through.isoformat(),
        )
        or ""
    )


@dataclass
class Ticks:
    """A dispatcher shutdown request that lets the given number of mail ticks pass."""

    left: int
    before_tick: Callable[[], object] = field(default=lambda: None)

    @property
    def requested(self) -> bool:
        return False

    def wait(self, timeout: float | None = None) -> bool:
        if not self.left:
            return True
        self.left -= 1
        self.before_tick()
        return False


def published(broker: StubBroker) -> Counter[str]:
    return Counter(
        Message.decode(data).actor_name for queue in broker.queues.values() for data in queue.queue
    )


def drain(broker: StubBroker) -> None:
    """Sends what the dispatcher published for the mail queue through the registered actors."""
    worker = Worker(broker, queues={REMINDER.queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        broker.join(REMINDER.queue, timeout=30000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()


def dispatch(monkeypatch: pytest.MonkeyPatch, ticks: Ticks | None = None) -> Counter[str]:
    """One `pyracast dispatch` run, with `--loop` when ticks are given; returns the publications
    per actor once they are delivered."""
    broker = StubBroker()
    monkeypatch.setattr(dispatcher, "make_broker", lambda: broker)
    arguments: list[str] = []
    if ticks is not None:
        arguments.append("--loop")

        @contextmanager
        def control(_stop_file: Any = None) -> Iterator[Ticks]:
            yield ticks

        monkeypatch.setattr(
            "pyracast.orchestration.management.commands.dispatch.shutdown_control", control
        )
    with suppress(CommandError):
        call_command("dispatch", *arguments)
    counted = published(broker)
    drain(broker)
    return counted
