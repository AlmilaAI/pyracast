import logging
import os
import threading
import time

import dramatiq
import pytest
from django.conf import LazySettings
from dramatiq import Worker
from dramatiq.common import dq_name, xq_name

from pyracast.background.broker import broker_url, make_broker

HEARTBEAT_SECONDS = 2
# RabbitMQ drops a silent connection after two missed heartbeats and checks once a heartbeat.
IDLE_SECONDS = 4 * HEARTBEAT_SECONDS


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
def test_an_idle_worker_holds_no_connection_the_broker_drops(
    settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    url = broker_url()
    separator = "&" if "?" in url else "?"
    settings.PYRACAST_RABBITMQ_URL = f"{url}{separator}heartbeat={HEARTBEAT_SECONDS}"
    queue = "test_idle"
    delivered = threading.Event()
    broker = make_broker()
    actor = dramatiq.actor(broker=broker, actor_name=queue, queue_name=queue, max_retries=0)(
        delivered.set
    )
    worker = Worker(broker, queues={queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        time.sleep(IDLE_SECONDS)
        # A message an earlier, failed run left behind proves nothing about this one.
        delivered.clear()
        actor.send()
        assert delivered.wait(10), "The idle worker did not take the message."
    finally:
        worker.stop(timeout=10000)
        for name in (queue, dq_name(queue), xq_name(queue)):
            broker.channel.queue_delete(name)
        broker.close()

    # A connection the broker dropped shows itself when the stopping process closes it.
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("pika.") and record.levelno >= logging.ERROR
    ] == []
