from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from dramatiq import Worker

from pyracast.background.broker import make_broker
from pyracast.background.deadlines import DRAIN
from pyracast.background.draining import DRAINING
from pyracast.background.liveness_middleware import watch_threads
from pyracast.orchestration.kinds import (
    LINKS,
    QUEUES,
    WORKER_QUEUES,
    register_actors,
)
from pyracast.shutdown import shutdown_control

DRAIN_MILLISECONDS = round(DRAIN.total_seconds() * 1000)


class Command(BaseCommand):
    help = "Run threaded RabbitMQ forecast, production and notification workers."
    requires_system_checks = ()

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--threads", type=int, default=4)
        parser.add_argument("--queues", nargs="+", choices=QUEUES, default=WORKER_QUEUES)
        parser.add_argument("--stop-file", type=Path)
        parser.add_argument("--liveness-dir", type=Path)

    def handle(self, *args: Any, **options: Any) -> None:
        threads = options["threads"]
        if threads < 1:
            raise CommandError("--threads must be positive")
        with shutdown_control(options.get("stop_file")) as shutdown:
            if shutdown.requested:
                return
            queues = set(options["queues"])
            groups = []
            if LINKS.queue in queues:
                queues.remove(LINKS.queue)
                groups.append((1, {LINKS.queue}))
            if queues:
                groups.append((threads, queues))
            with ExitStack() as stack:
                stack.callback(DRAINING.clear)
                workers = []
                for count, selected in groups:
                    broker = make_broker()
                    stack.callback(broker.close)
                    if (liveness_dir := options.get("liveness_dir")) is not None:
                        watch_threads(broker, liveness_dir)
                    register_actors(broker)
                    # The Dramatiq CLI emits this; without it the TimeLimit middleware never runs.
                    broker.emit_after("process_boot")
                    workers.append(Worker(broker, worker_threads=count, queues=selected))
                try:
                    for worker in workers:
                        worker.start()
                    shutdown.wait()
                except KeyboardInterrupt:
                    pass
                finally:
                    DRAINING.set()
                    if len(workers) == 1:
                        workers[0].stop(timeout=DRAIN_MILLISECONDS)
                    else:
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            stops = [
                                pool.submit(worker.stop, timeout=DRAIN_MILLISECONDS)
                                for worker in workers
                            ]
                            for stop in stops:
                                stop.result()
