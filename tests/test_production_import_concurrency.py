from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, close_old_connections, connections, transaction
from django.test import Client
from django.utils import timezone

from pyracast.background.deadlines import LEASE
from pyracast.plants.models import PlantEvent, ProductionObservation
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)


def test_simultaneous_claims_and_recovery_after_a_committed_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import production_import_runtime as runtime
    from pyracast.plants.models import ProductionImportJob

    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    url = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    payload = "Start,End,MW\n" + "".join(
        f"2026-10-{day:02d} 12:00,2026-10-{day:02d} 13:00,20\n" for day in range(1, 16)
    )
    assert (
        client.post(url, {"file": SimpleUploadedFile("meter.csv", payload.encode())}).status_code
        == 201
    )
    job = ProductionImportJob.objects.get()
    with pytest.raises(IntegrityError), transaction.atomic():
        ProductionImportJob.objects.filter(pk=job.pk).update(status="writing")
    barrier = Barrier(2)

    def claim() -> bool:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            return runtime.claim_import(job.pk, lambda *_: True) is not None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(claim) for _ in range(2)]
        assert sorted(attempt.result() for attempt in attempts) == [False, True]
    now = NOW + 2 * LEASE
    monkeypatch.setattr(timezone, "now", lambda: now)

    def deliver() -> None:
        runtime.deliver_production_import(
            job.pk, admit_background=lambda *_: True, mark_served=lambda *_: None
        )

    deliver()
    assert (
        client.post(
            f"{url}{job.pk}/confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )

    class Interrupted(BaseException):
        pass

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise Interrupted

    save = ProductionImportJob.save

    def fail_after_commit(row: Any, *args: Any, **kwargs: Any) -> None:
        save(row, *args, **kwargs)
        if row.day_cursor and row.status == "writing":
            transaction.on_commit(interrupt)

    with monkeypatch.context() as crash:
        crash.setattr(ProductionImportJob, "save", fail_after_commit)
        with pytest.raises(Interrupted):
            deliver()
    job.refresh_from_db()
    assert 0 < job.progress["written"] == ProductionObservation.objects.count() < 15
    now += 2 * LEASE
    deliver()
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert job.progress["written"] == ProductionObservation.objects.count() == 15
    assert PlantEvent.objects.filter(action="production_imported").count() == 1
