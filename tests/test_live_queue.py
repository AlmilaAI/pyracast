import os
import time
import uuid
from datetime import date, timedelta
from threading import Thread
from types import SimpleNamespace

import dramatiq
import pytest
from django.utils import timezone
from dramatiq import Worker

from pyracast.background.broker import make_broker
from pyracast.forecasts import runtime
from pyracast.forecasts.models import (
    CollectionJob,
    ForecastResult,
    ForecastSnapshot,
    RequestAttempt,
)
from pyracast.incidents.detection_state import (
    DetectionDataStatus,
    OutageDetectionScan,
    OutageReferenceDecision,
    OutageReferenceSource,
)
from pyracast.incidents.models import OutageCandidate
from pyracast.method_forecasts.models import OutageShadowSample
from pyracast.method_forecasts.outage_runtime import dispatch_outage_detection
from pyracast.method_forecasts.outage_shadow_runtime import dispatch_outage_shadow
from pyracast.orchestration.kinds import COLLECTION, OUTAGE_DETECTION, OUTAGE_SHADOW
from tests.support.domain import NOW, make_system
from tests.support.outage_scan import decision_evidence
from tests.support.plant_operations import make_plant


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
@pytest.mark.django_db(transaction=True)
def test_rabbitmq_delivery_publishes_forecast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: NOW))
    make_system(approved=True)
    job = CollectionJob.objects.get()
    broker = make_broker()
    original = COLLECTION.make_actor(broker)
    queue = f"test_forecast_{uuid.uuid4().hex}"
    actor = dramatiq.actor(broker=broker, actor_name=queue, queue_name=queue, max_retries=0)(
        original.fn
    )
    worker = Worker(broker, queues={queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        actor.send(job.pk)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job.refresh_from_db()
            if job.status == "succeeded":
                break
            time.sleep(0.1)
        assert job.status == "succeeded"
        assert ForecastResult.objects.filter(snapshot__job=job).count() == 1
    finally:
        worker.stop()
        broker.close()


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
@pytest.mark.django_db(transaction=True)
def test_rabbitmq_actuals_redelivery_archives_once_with_one_provider_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime, "datetime", SimpleNamespace(now=lambda _: NOW))
    system = make_system(approved=True)
    job = CollectionJob.objects.create(
        binding=system.binding,
        endpoint="estimated_actuals",
        scheduled_for=NOW,
        target_date=NOW.date() - timedelta(days=1),
        available_at=NOW,
    )
    requests = RequestAttempt.objects.count()
    broker = make_broker()
    original = COLLECTION.make_actor(broker)
    queue = f"test_actuals_{uuid.uuid4().hex}"
    actor = dramatiq.actor(broker=broker, actor_name=queue, queue_name=queue, max_retries=0)(
        original.fn
    )
    worker = Worker(broker, queues={queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        actor.send(job.pk)
        actor.send(job.pk)
        broker.join(actor.queue_name, timeout=10000)
        joined = Thread(target=worker.join, daemon=True)
        joined.start()
        joined.join(timeout=10)
        assert not joined.is_alive(), "RabbitMQ actuals worker did not finish within ten seconds."
    finally:
        worker.stop(timeout=10000)
        broker.close()
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.attempts == 1
    snapshot = ForecastSnapshot.objects.get(job=job)
    assert snapshot.source_kind == "estimated_actuals"
    assert snapshot.available_at is not None
    assert snapshot.coverage_start is not None
    assert snapshot.coverage_end is not None
    assert len(snapshot.normalized_intervals) == 336
    assert snapshot.raw_payload["synthetic"] is True
    assert not ForecastResult.objects.filter(snapshot__job=job).exists()
    attempt = RequestAttempt.objects.get(job=job)
    assert attempt.purpose == "estimated_actuals"
    assert attempt.outcome == "succeeded"
    assert RequestAttempt.objects.count() == requests + 1


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
@pytest.mark.django_db(transaction=True)
def test_rabbitmq_delivers_both_outage_jobs_and_redelivery_is_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, plant = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    assert plant.current_configuration_id is not None
    configuration = plant.current_configuration
    assert configuration is not None
    OutageReferenceDecision.objects.create(
        configuration=configuration,
        source=OutageReferenceSource.SOLCAST,
        evidence=decision_evidence(configuration),
    )
    scan = OutageDetectionScan.objects.create(
        plant=plant, configuration_id=plant.current_configuration_id, next_scan_at=NOW
    )
    sample = OutageShadowSample.objects.create(
        plant=plant, target_date=NOW.date() - timedelta(days=2), next_attempt_at=NOW
    )
    broker = make_broker()
    queue = f"test_outages_{uuid.uuid4().hex}"
    actors = {
        kind.actor: dramatiq.actor(
            broker=broker,
            actor_name=f"{queue}_{kind.actor}",
            queue_name=queue,
            max_retries=0,
        )(kind.make_actor(broker).fn)
        for kind in (OUTAGE_DETECTION, OUTAGE_SHADOW)
    }
    detector = actors[OUTAGE_DETECTION.actor]
    shadow = actors[OUTAGE_SHADOW.actor]
    worker = Worker(broker, queues={queue}, worker_threads=1, worker_timeout=100)
    worker.start()
    try:
        assert dispatch_outage_detection(detector, now=NOW) == 1
        assert dispatch_outage_shadow(shadow, now=NOW) == 1
        detector.send(scan.pk)
        shadow.send(sample.pk)
        broker.join(queue, timeout=10000)
        joined = Thread(target=worker.join, daemon=True)
        joined.start()
        joined.join(timeout=10)
        assert not joined.is_alive(), "RabbitMQ outage worker did not finish within ten seconds."
    finally:
        worker.stop(timeout=10000)
        broker.close()

    scan.refresh_from_db()
    sample.refresh_from_db()
    assert scan.evaluated_at == NOW
    assert scan.claimed_until is None
    assert scan.processed_through == date(2025, 10, 23) + timedelta(days=10)
    assert scan.data_status == DetectionDataStatus.PENDING
    assert not OutageCandidate.objects.filter(plant=plant).exists()
    assert sample.evaluated_at == NOW
    assert sample.attempts == 1
    assert sample.result is not None
    assert sample.result["summary"]["status"] == "no_paired_hours"
