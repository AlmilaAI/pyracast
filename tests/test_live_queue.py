import os
import time
import uuid

import dramatiq
import pytest
from django.utils import timezone
from dramatiq import Worker

from pyracast.background.broker import make_broker
from pyracast.orchestration.kinds import STOP_JUDGEMENT
from pyracast.plants.models import Plant
from tests.support.plant_operations import make_plant


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
@pytest.mark.django_db(transaction=True)
def test_rabbitmq_delivers_a_queued_job_to_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    _, plant = make_plant(monkeypatch)
    now = timezone.now()
    Plant.objects.filter(pk=plant.pk).update(stops_unjudged_since=now, stop_judgement_due_at=now)
    broker = make_broker()
    original = STOP_JUDGEMENT.make_actor(broker)
    queue = f"test_job_{uuid.uuid4().hex}"
    actor = dramatiq.actor(broker=broker, actor_name=queue, queue_name=queue, max_retries=0)(
        original.fn
    )
    worker = Worker(broker, queues={queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        actor.send(plant.pk)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            plant.refresh_from_db()
            if plant.stop_judgement_due_at != now:
                break
            time.sleep(0.1)
        assert plant.stop_judgement_due_at != now
    finally:
        worker.stop()
        broker.close()
