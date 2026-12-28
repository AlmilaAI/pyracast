import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from typing import cast

import dramatiq
import pytest
from django.conf import LazySettings
from dramatiq import Worker
from dramatiq.brokers.stub import StubBroker

from pyracast.background.broker import make_broker
from pyracast.epias import TIMEZONE, EpiasClient, EpiasError, EpiasPlant
from pyracast.metering import client
from pyracast.metering.jobs import pending_epias_ids
from pyracast.metering.market_priority import METER, due_requirements
from pyracast.metering.models import EpiasCollectionJob, EpiasSnapshot
from pyracast.orchestration.kinds import METERING
from tests.support.domain import NOW
from tests.support.meter_acquisition import install_store, ready_projection
from tests.support.meter_periods import OTHER_CODE, Meter, attach, second_plant
from tests.support.metering import (
    PROVIDER_PLANT,
    FixtureClient,
    connected,
    day_data,
    foreground_jobs_ready_at,
)

CREDENTIAL = "fixture-value"


def test_runtime_factory_requires_credentials_and_caches_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    client._cached_client.cache_clear()
    settings.PYRACAST_EPIAS_USERNAME = ""
    settings.PYRACAST_EPIAS_PASSWORD = ""
    with pytest.raises(EpiasError, match="epias_credentials_missing"):
        client.get_epias_client()
    settings.PYRACAST_EPIAS_USERNAME = "fixture-user"
    settings.PYRACAST_EPIAS_PASSWORD = CREDENTIAL
    calls = []

    def create(*args: object, **kwargs: object) -> EpiasClient:
        calls.append(kwargs)
        return cast(EpiasClient, FixtureClient())

    monkeypatch.setattr(client, "EpiasClient", create)
    barrier = Barrier(2)

    def get() -> EpiasClient:
        barrier.wait(timeout=10)
        return client.get_epias_client()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: get(), range(2)))
        assert results[0] is results[1]
        assert len(calls) == 1
    finally:
        client._cached_client.cache_clear()


@pytest.mark.django_db(transaction=True)
def test_epias_queue_redelivery_archives_once_per_job(monkeypatch: pytest.MonkeyPatch) -> None:
    system, _, linked = connected(monkeypatch)
    other = attach(
        monkeypatch,
        second_plant(system, monkeypatch),
        system.admin,
        NOW,
        Meter(8, code=OTHER_CODE),
    )
    yesterday = NOW.astimezone(TIMEZONE).date() - timedelta(days=1)
    ready_ids = list(
        EpiasCollectionJob.objects.filter(
            connection_id__in=(linked.pk, other.pk), target_date=yesterday
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    assert len(ready_ids) == 2
    store = install_store(monkeypatch)
    from tests.support.job_states import background_meter_competing

    for item in EpiasCollectionJob.objects.filter(pk__in=ready_ids):
        assert item.requirement is not None
        bg_competing, bg_next = background_meter_competing(NOW, after=[item.requirement])
        ready_projection(
            store,
            item,
            day_data(EpiasPlant(**item.provider_plant), item.target_date),
            NOW,
            competing=bg_competing,
            expect_next=bg_next,
        )
    deferred = EpiasCollectionJob.objects.exclude(pk__in=ready_ids)
    deferred.update(available_at=NOW + timedelta(days=1))
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", FixtureClient)
    broker = StubBroker()
    actor = METERING.make_actor(broker)
    assert sorted(pending_epias_ids(NOW)) == ready_ids
    for job_id in (*ready_ids, *ready_ids, ready_ids[0]):
        actor.send(job_id)
    worker = Worker(broker, worker_threads=2, worker_timeout=100)
    worker.start()
    try:
        broker.join(actor.queue_name, timeout=10000, fail_fast=True)
        assert pending_epias_ids(NOW) == []
        actor.send(ready_ids[1])
        broker.join(actor.queue_name, timeout=10000, fail_fast=True)
        worker.join()
    finally:
        worker.stop()
        broker.close()
    assert set(EpiasSnapshot.objects.values_list("job_id", flat=True)) == set(ready_ids)
    assert EpiasSnapshot.objects.count() == len(ready_ids)
    completed = EpiasCollectionJob.objects.filter(pk__in=ready_ids)
    assert set(completed.values_list("status", flat=True)) == {"succeeded"}
    assert set(completed.values_list("attempts", flat=True)) == {1}
    assert set(deferred.values_list("status", flat=True)) == {"pending"}
    assert set(deferred.values_list("attempts", flat=True)) == {0}


@pytest.mark.skipif(
    os.environ.get("PYRACAST_LIVE_QUEUE") != "1",
    reason="requires a configured RabbitMQ server and PYRACAST_LIVE_QUEUE=1",
)
@pytest.mark.django_db(transaction=True)
def test_rabbitmq_delivers_epias_job_without_live_provider_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, linked = connected(monkeypatch)
    monkeypatch.setattr("pyracast.metering.acquisition.get_epias_client", FixtureClient)
    job = foreground_jobs_ready_at(linked, NOW).first()
    assert job is not None
    assert job.requirement_id is not None
    siblings = list(
        due_requirements(NOW)
        .filter(background=False)
        .exclude(pk=job.requirement_id)
        .order_by("available_at", "pk")
    )
    ready_projection(
        install_store(monkeypatch),
        job,
        day_data(PROVIDER_PLANT, job.target_date),
        NOW,
        competing=[(METER, req.pk) for req in siblings],
        expect_next=(METER, siblings[0].pk),
    )
    broker = make_broker()
    original = METERING.make_actor(broker)
    queue = f"test_epias_{uuid.uuid4().hex}"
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
        assert job.attempts == 1
        assert EpiasSnapshot.objects.filter(job=job, complete=True).count() == 1
    finally:
        worker.stop()
        broker.close()
