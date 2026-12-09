import importlib
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import dramatiq
import pytest
from django.db import connection

from pyracast.accounts.authorization import Member
from pyracast.accounts.invitations import invite_workspace_member
from pyracast.accounts.models import OutboundMail
from pyracast.background.broker import make_broker
from tests.smtp_server import Script, loopback_smtp
from tests.support.domain import make_system
from tests.support.stuck_worker import block_actor_name, mail_actor_name

ROOT = Path(__file__).resolve().parents[1]
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
        reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
    ),
]
# What `compose restart --timeout` leaves a process before it kills it, shortened for the test.
STOP_WAIT_SECONDS = 2


def eventually(condition: Callable[[], bool], what: str, seconds: float = 30) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.1)


@contextmanager
def worker(
    mode: str, queue: str, directory: Path, deliveries: Path, smtp_port: int
) -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(  # noqa: S603 -- This interpreter on the repository's own script.
        [
            sys.executable,
            "-m",
            "tests.support.stuck_worker",
            mode,
            queue,
            str(directory),
            str(deliveries),
        ],
        cwd=ROOT,
        env={
            **os.environ,
            "DJANGO_SETTINGS_MODULE": "tests.settings",
            "STUCK_WORKER_DATABASE": str(connection.settings_dict["NAME"]),
            "STUCK_WORKER_SMTP_PORT": str(smtp_port),
        },
    )
    try:
        yield process
    finally:
        stop_as_compose_restart_does(process)


def stop_as_compose_restart_does(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=STOP_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def test_a_stuck_worker_is_stopped_and_the_mail_queued_behind_it_is_sent_once(
    tmp_path: Path,
) -> None:
    liveness = importlib.import_module("pyracast.background.liveness")

    def checked(directory: Path) -> int:
        return int(liveness.main([str(directory)]))

    system = make_system()
    invite_workspace_member(Member(system.member), system.tenant.pk, "guest@example.com")
    mail = OutboundMail.objects.get()
    queue = f"test_stuck_{uuid.uuid4().hex}"
    deliveries = tmp_path / "deliveries"
    broker = make_broker()
    try:
        block = dramatiq.actor(
            broker=broker, actor_name=block_actor_name(queue), queue_name=queue, max_retries=0
        )(lambda: None)
        send = dramatiq.actor(
            broker=broker, actor_name=mail_actor_name(queue), queue_name=queue, max_retries=0
        )(lambda _mail_id: None)
        block.send()
        send.send(mail.pk)
    finally:
        broker.close()
    script = Script()

    with loopback_smtp(script) as port:
        stuck = tmp_path / "stuck"
        with worker("hang", queue, stuck, deliveries, port) as first:
            eventually(lambda: bool(list(stuck.glob("*.json"))), "the block never started")
            eventually(lambda: checked(stuck) == 1, "the stuck worker never failed its check")
            stop_as_compose_restart_does(first)

        fresh = tmp_path / "fresh"
        with worker("return", queue, fresh, deliveries, port):
            eventually(
                lambda: OutboundMail.objects.get(pk=mail.pk).status == "sent",
                "the mail was not sent after the restart",
            )
            eventually(
                lambda: deliveries.read_text().splitlines() == ["hang", "return"],
                "the blocked message was not delivered again",
            )
            assert checked(fresh) == 0

    assert len(script.transactions) == 1
    assert OutboundMail.objects.get(pk=mail.pk).attempts == 1
