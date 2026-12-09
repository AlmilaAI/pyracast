import threading
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import dramatiq
from dramatiq import Broker, Worker
from dramatiq.broker import MessageProxy

from pyracast.background.deadlines import ACTORS, DRAIN, WORKER_LIVENESS_SLACK
from pyracast.background.liveness import mark_busy, mark_idle


def liveness_bound(actor: str) -> timedelta:
    bound = ACTORS.get(actor)
    return (DRAIN if bound is None else bound.longest_run) + WORKER_LIVENESS_SLACK


class ThreadLiveness(dramatiq.Middleware):
    def __init__(
        self,
        directory: Path,
        *,
        bound: Callable[[str], timedelta] = liveness_bound,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.directory = directory
        self.bound = bound
        self.clock = clock

    def before_worker_boot(self, broker: Broker, worker: Worker) -> None:
        # Worker.start starts its threads before after_worker_boot, so a queued message would
        # otherwise run before the directory exists.
        self.directory.mkdir(parents=True, exist_ok=True)

    def before_process_message(self, broker: Broker, message: MessageProxy) -> None:
        deadline = self.clock() + self.bound(message.actor_name).total_seconds()
        mark_busy(self.directory, threading.get_ident(), message.actor_name, deadline)

    def after_process_message(
        self,
        broker: Broker,
        message: MessageProxy,
        *,
        result: Any | None = None,
        exception: BaseException | None = None,
    ) -> None:
        mark_idle(self.directory, threading.get_ident())

    def after_skip_message(self, broker: Broker, message: MessageProxy) -> None:
        mark_idle(self.directory, threading.get_ident())


def watch_threads(broker: Broker, directory: Path) -> None:
    # First, so its record brackets every other middleware's hooks, a skip included.
    broker.add_middleware(ThreadLiveness(directory), before=type(broker.middleware[0]))
