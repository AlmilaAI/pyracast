"""One run for the record, removed before the pull request is ready."""

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import dramatiq
import pytest
from django.conf import LazySettings
from dramatiq import Worker

from deploy.pinned_image import pinned_image
from pyracast.background.broker import make_broker

SCALE = float(os.environ.get("PYRACAST_PROOF_SCALE", "1"))


def docker(*arguments: str) -> str:
    executable = shutil.which("docker")
    assert executable is not None
    return subprocess.run(  # noqa: S603
        [executable, *arguments], check=True, capture_output=True, text=True, timeout=180
    ).stdout.strip()


def eventually(condition: Callable[[], bool], what: str, seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.5)


@pytest.mark.timeout(900)
def test_hosted_proof(settings: LazySettings, caplog: pytest.LogCaptureFixture) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    image = pinned_image(Path("deploy/rabbitmq/Dockerfile"), "rabbitmq").reference
    container = docker("run", "-d", "--hostname", "proof", "-p", f"127.0.0.1:{port}:5672", image)

    def ctl(*arguments: str) -> str:
        return docker("exec", "--user", "rabbitmq", container, "rabbitmqctl", "-q", *arguments)

    def running() -> bool:
        try:
            docker(
                "exec", "--user", "rabbitmq", container, "rabbitmq-diagnostics", "check_running"
            )
        except subprocess.CalledProcessError:
            return False
        return True

    def connections() -> int:
        return len(ctl("list_connections", "pid", "--no-table-headers").split())

    def dropped() -> int:
        return docker("logs", container).count("missed heartbeats")

    def left() -> int:
        rows = ctl(
            "list_queues", "messages_ready", "messages_unacknowledged", "--no-table-headers"
        )
        return sum(int(value) for value in rows.split())

    try:
        eventually(running, "The broker did not start.", 120)
        settings.PYRACAST_RABBITMQ_URL = f"amqp://guest:guest@127.0.0.1:{port}/%2F"
        runs: list[int] = []
        working = threading.Event()

        def work(number: int) -> None:
            runs.append(number)
            if number == 3:
                working.set()
                time.sleep(15)

        broker = make_broker()
        actor = dramatiq.actor(broker=broker, actor_name="proof", queue_name="proof")(work)

        def publish(number: int) -> None:
            publisher = make_broker()
            try:
                publisher.enqueue(actor.message(number))
            finally:
                publisher.close()

        def taken(number: int) -> None:
            publish(number)
            eventually(lambda: number in runs, f"Message {number} was not taken.")

        worker = Worker(broker, queues={"proof"}, worker_threads=1)
        worker.start()
        try:
            # Two minutes idle at the production heartbeat: only the two consumers' connections.
            time.sleep(120 * SCALE)
            if SCALE == 1:
                assert (connections(), dropped()) == (2, 0)
            taken(1)

            docker("restart", container)
            eventually(running, "The broker did not come back.", 120)
            eventually(lambda: connections() >= 2, "The consumers did not reconnect.")
            taken(2)

            publish(3)
            assert working.wait(60), "The long message was not taken."
            ctl("close_all_connections", "proof")
            eventually(lambda: runs.count(3) == 2, "The unfinished message was not redelivered.")
            eventually(lambda: left() == 0, "A message stayed in the queue.")
            taken(4)
            assert sorted(runs) == [1, 2, 3, 3, 4]

            before = dropped()
            time.sleep(120 * SCALE)
            if SCALE == 1:
                assert (connections(), dropped() - before) == (2, 0)
            taken(5)
            caplog.clear()
        finally:
            worker.stop(timeout=10000)
            broker.close()
        assert [
            record.getMessage()
            for record in caplog.records
            if record.name.startswith("pika.") and record.levelno >= logging.ERROR
        ] == []
    finally:
        docker("rm", "-f", container)
