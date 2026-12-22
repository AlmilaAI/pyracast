from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.plants import production_import_runtime as runtime
from pyracast.plants.models import (
    PlantSensorReading,
    ProductionImport,
    ProductionImportJob,
    ProductionObservation,
    SensorQuantity,
)
from pyracast.plants.sensor_storage import replace_readings, sensor_readings
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, write

pytestmark = pytest.mark.django_db(transaction=True)
NOON = datetime(2026, 11, 1, 9, tzinfo=UTC)
QUARTER = timedelta(minutes=15)


def file(
    *rows: tuple[int, float, float | str], light: str = "Isinim (W/m2)", minutes: int = 15
) -> bytes:
    lines = [f"Start,End,MW,{light},Panel temp"]
    for i, power, value in rows:
        start = datetime(2026, 11, 1, 12) + i * QUARTER
        lines.append(f"{start},{start + timedelta(minutes=minutes)},{power},{value},{20 + i}")
    return "\n".join(lines).encode()


FOUR = file((0, 10, 400), (1, 11, 410), (2, 12, 420), (3, 13, 430))


class Uploads:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, label: str = "") -> None:
        self.system, self.plant = make_plant(monkeypatch, label=label)
        self.client = Client()
        self.client.force_login(self.system.member)
        self.root = (
            f"/api/tenants/{self.system.tenant.pk}/regions/{self.system.region.pk}"
            f"/plants/{self.plant.pk}/production/imports/"
        )

    def upload(self, data: bytes, status: int = 201) -> dict[str, Any]:
        response = self.client.post(self.root, {"file": SimpleUploadedFile("meter.csv", data)})
        assert response.status_code == status, response.content
        body: dict[str, Any] = response.json()
        return body

    def deliver(self, job_id: int) -> ProductionImportJob:
        runtime.deliver_production_import(
            job_id, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        return ProductionImportJob.objects.get(pk=job_id)

    def review(self, data: bytes) -> ProductionImportJob:
        return self.deliver(self.upload(data)["id"])

    def confirm(self, job: ProductionImportJob, status: int = 200, **choice: bool) -> Any:
        response = self.client.post(
            f"{self.root}{job.pk}/confirm/",
            {"review_version": job.review_version, **choice},
            content_type="application/json",
        )
        assert response.status_code == status, response.content
        return self.deliver(job.pk)

    def light(self) -> list[tuple[int, float]]:
        return [
            ((r.starts_at - NOON) // QUARTER, r.value)
            for r in sensor_readings(
                self.plant.pk, SensorQuantity.LIGHT, NOON, NOON + timedelta(hours=2)
            )
        ]

    def production(self) -> list[tuple[Any, ...]]:
        return list(
            ProductionObservation.objects.order_by("pk").values_list(
                "pk", "starts_at", "energy_mwh", "quality", "is_current"
            )
        )


def test_sensor_readings_are_saved_with_the_production_of_their_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    job = uploads.review(FOUR)
    assert [s["quantity"] for s in job.review["sensors"]] == ["light", "panel_temperature"]
    assert not PlantSensorReading.objects.exists()
    job = uploads.confirm(job)
    assert (job.status, job.progress["written"], job.progress["sensor_readings"]) == (
        "succeeded",
        4,
        8,
    )
    assert uploads.light() == [(0, 400), (1, 410), (2, 420), (3, 430)]
    row = PlantSensorReading.objects.filter(quantity="panel_temperature").earliest("starts_at")
    assert (row.value, row.plane, row.interval_minutes) == (20, "", 15)
    assert str(row) == f"panel_temperature at plant {uploads.plant.pk} from {NOON.isoformat()}"
    assert set(PlantSensorReading.objects.values_list("production_import", flat=True)) == {
        job.production_import_id
    }
    assert uploads.upload(FOUR, 200)["duplicate_of_existing"] is True


def test_a_later_file_replaces_only_what_it_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads = Uploads(monkeypatch)
    uploads.confirm(uploads.review(FOUR))
    later = uploads.confirm(uploads.review(file((1, 11, ""), (2, 12, 500), (4, 9, 510))))
    assert uploads.light() == [(0, 400), (1, 410), (2, 500), (3, 430), (4, 510)]
    replaced = PlantSensorReading.objects.filter(quantity="light", production_import__jobs=later)
    assert replaced.count() == 2
    hourly = file((0, 11.5, 415), (4, 9, 300), minutes=60)
    uploads.confirm(uploads.review(hourly))
    assert uploads.light() == [(0, 415), (4, 300)]


def test_a_file_saved_before_sensors_were_read_fills_the_past_without_touching_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    first = uploads.confirm(uploads.review(FOUR))
    # The state a file uploaded before this feature left behind.
    PlantSensorReading.objects.all().delete()
    del first.review["sensors"]
    first.save(update_fields=["review"])
    write(
        uploads.system,
        uploads.plant,
        [
            edit(
                NOON,
                1,
                revision_id=ProductionObservation.objects.get(starts_at=NOON).pk,
                minutes=15,
            )
        ],
    )
    saved = uploads.production()
    job = uploads.review(FOUR)
    assert job.sensors_only
    assert job.review["refused"] == 0
    job = uploads.confirm(job)
    assert (job.status, job.progress["written"]) == ("succeeded", 0)
    assert uploads.production() == saved
    assert len(uploads.light()) == 4
    assert uploads.upload(FOUR, 200)["duplicate_of_existing"] is True


def test_a_saved_file_without_sensors_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads = Uploads(monkeypatch)
    plain = b"Start,End,MW\n2026-11-01 12:00,2026-11-01 13:00,10\n"
    first = uploads.confirm(uploads.review(plain))
    del first.review["sensors"]
    first.save(update_fields=["review"])
    again = uploads.review(plain)
    assert (again.status, again.review["refusal_code"]) == ("refused", "no_sensor_readings")


def test_a_fuller_file_can_add_its_sensors_and_keep_saved_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    uploads.confirm(uploads.review(b"Start,End,MW\n2026-11-01 12:00,2026-11-01 12:15,10\n"))
    saved = uploads.production()
    different = file((0, 20, 400), (1, 21, 410))
    job = uploads.review(different)
    assert job.review["displaced_imported"] == 1
    assert job.review["writable"] == 2
    job = uploads.confirm(job, sensors_only=True)
    assert (job.status, job.progress["written"]) == ("succeeded", 0)
    assert uploads.production() == saved
    assert uploads.light() == [(0, 400), (1, 410)]
    # Its sensors can be added again, and its production can still be uploaded.
    again = uploads.confirm(uploads.review(different), sensors_only=True)
    assert (again.status, uploads.light()) == ("succeeded", [(0, 400), (1, 410)])
    assert uploads.production() == saved
    job = uploads.confirm(uploads.review(different))
    assert job.progress["written"] == 2


def test_only_found_sensors_can_be_added_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads = Uploads(monkeypatch)
    job = uploads.review(b"Start,End,MW\n2026-11-01 12:00,2026-11-01 12:15,10\n")
    assert uploads.confirm(job, status=400, sensors_only=True).status == "review"


def test_an_interrupted_sensor_save_finishes_without_repeating_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    job = uploads.review(FOUR)
    calls = 0

    def interrupted(*args: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ConnectionError
        replace_readings(*args)

    with monkeypatch.context() as patch:
        patch.setattr("pyracast.plants.production_import_runtime.replace_readings", interrupted)
        with pytest.raises(ConnectionError):
            uploads.confirm(job)
    saved = uploads.production()
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(hours=1))
    job = uploads.deliver(job.pk)
    assert (job.status, job.progress["sensor_readings"]) == ("succeeded", 8)
    assert uploads.production() == saved
    assert PlantSensorReading.objects.count() == 8


def test_cancelling_before_the_sensor_save_keeps_the_saved_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    job = uploads.review(FOUR)

    def cancel(*_: Any) -> None:
        assert uploads.client.post(f"{uploads.root}{job.pk}/cancel/").status_code == 200

    monkeypatch.setattr("pyracast.plants.production_import_runtime.mark_light_jumps", cancel)
    assert uploads.confirm(job).status == "cancelled"
    assert len(uploads.production()) == 4
    assert not PlantSensorReading.objects.exists()


def test_the_light_choice_must_name_an_offered_column(monkeypatch: pytest.MonkeyPatch) -> None:
    uploads = Uploads(monkeypatch)
    data = FOUR.replace(b"Panel temp", b"Isinim 2")
    job = uploads.review(data.replace(b",20\n", b",200\n"))
    assert job.review["light_options"] == ["Isinim (W/m2)", "Isinim 2"]
    for answer, status in (("MW", 400), ("Isinim 2", 200)):
        response = uploads.client.post(
            f"{uploads.root}{job.pk}/answers/",
            {"review_version": 1, "light_column": answer},
            content_type="application/json",
        )
        assert response.status_code == status
    assert uploads.confirm(uploads.deliver(job.pk)).status == "succeeded"
    assert uploads.light() == [(0, 200), (1, 21), (2, 22), (3, 23)]


def test_a_member_without_the_right_cannot_add_sensor_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    job = uploads.review(FOUR)
    viewer = User.objects.create_user(username="viewer", email="viewer@example.com")
    Membership.objects.create(tenant=uploads.system.tenant, user=viewer, role=WorkspaceRole.VIEWER)
    uploads.client.force_login(viewer)
    uploads.upload(FOUR, 403)
    for action, choice in (
        ("answers", {"light_column": "Isinim (W/m2)"}),
        ("confirm", {"sensors_only": True}),
    ):
        response = uploads.client.post(
            f"{uploads.root}{job.pk}/{action}/",
            {"review_version": 1, **choice},
            content_type="application/json",
        )
        assert response.status_code == 403
    assert uploads.deliver(job.pk).status == "review"
    assert not PlantSensorReading.objects.exists()


def test_sensor_readings_stay_with_their_plant_and_its_administrator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads, other = Uploads(monkeypatch), Uploads(monkeypatch, "other")
    job = uploads.review(FOUR)
    refused = other.client.post(
        f"{other.root}{job.pk}/confirm/",
        {"review_version": 1, "sensors_only": True},
        content_type="application/json",
    )
    assert refused.status_code == 404
    uploads.confirm(job)
    assert len(uploads.light()) == 4
    assert other.light() == []
    foreign = ProductionImport.objects.get()
    with pytest.raises(IntegrityError), transaction.atomic():
        PlantSensorReading.objects.create(
            plant=other.plant,
            production_import=foreign,
            quantity="light",
            plane="panel",
            starts_at=NOON,
            interval_minutes=15,
            value=1,
        )


def test_a_production_spike_is_marked_without_losing_the_light_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = Uploads(monkeypatch)
    powers = (20, 21, 70, 22, 23)
    rows = [(i, power, 400 + 10 * i) for i, power in enumerate(powers)]
    job = uploads.confirm(uploads.review(file(*rows)))
    assert job.review["findings"]["spike"]["count"] == 1
    assert [quality for *_, quality, _ in uploads.production()] == [
        "valid",
        "valid",
        "invalid",
        "valid",
        "valid",
    ]
    assert uploads.light() == [(i, light) for i, _, light in rows]
    assert set(PlantSensorReading.objects.values_list("mark", flat=True)) == {""}
