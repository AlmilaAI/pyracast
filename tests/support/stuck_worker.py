"""Runs a one-thread worker on one RabbitMQ queue against the test database, as `pyracast worker`
does, with every message in the busy records of a liveness directory and a one-second bound.

Arguments: mode (`hang` blocks the block actor for ever, `return` lets it return), the queue, the
liveness directory and a file each block delivery appends a line to.
"""

import os
import sys
import threading
from datetime import timedelta
from pathlib import Path

import django
import dramatiq
from django.conf import settings
from dramatiq import Worker

TEST_BOUND = timedelta(seconds=1)


def block_actor_name(queue: str) -> str:
    return f"block_{queue}"


def mail_actor_name(queue: str) -> str:
    return f"mail_{queue}"


def main(arguments: list[str]) -> None:
    mode, queue, directory, deliveries = arguments
    settings.DATABASES["default"]["NAME"] = os.environ["STUCK_WORKER_DATABASE"]
    settings.DEFAULT_FROM_EMAIL = "Pyracast <noreply@example.com>"
    settings.MAILERS = {
        "default": {
            "BACKEND": "pyracast.mail.smtp.EmailBackend",
            "OPTIONS": {
                "host": "127.0.0.1",
                "port": int(os.environ["STUCK_WORKER_SMTP_PORT"]),
                "use_tls": False,
                "timeout": 5,
            },
        }
    }
    django.setup()
    from pyracast.background.broker import make_broker
    from pyracast.background.liveness_middleware import ThreadLiveness
    from pyracast.orchestration.kinds import OUTBOUND_MAIL
    from pyracast.shutdown import shutdown_control

    def block() -> None:
        with Path(deliveries).open("a") as delivered:
            delivered.write(f"{mode}\n")
        if mode == "hang":
            threading.Event().wait()

    broker = make_broker()
    broker.add_middleware(
        ThreadLiveness(Path(directory), bound=lambda _actor: TEST_BOUND),
        before=type(broker.middleware[0]),
    )
    dramatiq.actor(
        broker=broker, actor_name=block_actor_name(queue), queue_name=queue, max_retries=0
    )(block)
    mail = OUTBOUND_MAIL.make_actor(broker).fn
    dramatiq.actor(
        broker=broker, actor_name=mail_actor_name(queue), queue_name=queue, max_retries=0
    )(mail)
    broker.emit_after("process_boot")
    worker = Worker(broker, worker_threads=1, queues={queue})
    with shutdown_control() as shutdown:
        worker.start()
        try:
            shutdown.wait()
        finally:
            worker.stop(timeout=600_000)
            broker.close()


if __name__ == "__main__":
    main(sys.argv[1:])
