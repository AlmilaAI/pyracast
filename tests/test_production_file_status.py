from datetime import timedelta
from io import BytesIO
from typing import Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from openpyxl import load_workbook

from pyracast.plants.comparison_workbook import XLSX_MIME
from pyracast.plants.models import PlantEvent, ProductionImportJob, ProductionObservation
from pyracast.plants.production_import_runtime import claim_import, deliver_production_import
from tests.support.domain import NOW
from tests.support.plant_operations import add_capacity_row, make_plant
from tests.support.weather_loads import TODAY, WeatherScenario
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
HISTORY = b"Start,End,MW\n2026-11-01 11:00,2026-11-01 12:00,10\n"
UNREADABLE = (
    b"Start,End,MW\n2026-11-01 11:00,2026-11-01 12:00,=1+1\n2026-11-01 12:00,2026-11-01 13:00,?\n"
)


def open_files(monkeypatch: pytest.MonkeyPatch) -> tuple[Client, str]:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    return (
        client,
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/production/imports/",
    )


def send(client: Client, root: str, data: bytes = HISTORY, status: int = 201) -> dict[str, Any]:
    response = client.post(root, {"file": SimpleUploadedFile("history.csv", data)})
    assert response.status_code == status, response.content
    body: dict[str, Any] = response.json()
    return body


def deliver(job_id: int) -> None:
    deliver_production_import(job_id, admit_background=lambda *_: True, mark_served=lambda *_: None)


def test_the_status_line_resumes_the_open_file_and_keeps_the_last_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root = open_files(monkeypatch)
    assert client.get(root).json() == {"active": None, "latest": None}
    assert send(client, root, b"x" * (7 * 1024 * 1024 + 1), 400)["code"] == "import_file_too_large"
    first = send(client, root)
    assert send(client, root, status=200) == first
    assert send(client, root, b"another file", 409)["code"] == "production_import_in_progress"
    assert client.get(root).json() == {"active": first, "latest": None}
    detail = f"{root}{first['id']}/"
    assert client.get(detail + "refused.xlsx", HTTP_ACCEPT=XLSX_MIME).status_code == 404
    deliver(first["id"])
    active = client.get(root).json()["active"]
    assert active["status"] == "review"
    assert "fingerprints" not in active["progress"]
    for version, status in ((2, 409), (1, 200), (1, 200)):
        response = client.post(
            detail + "confirm/", {"review_version": version}, content_type="application/json"
        )
        assert response.status_code == status
    deliver(first["id"])
    deliver(first["id"])
    deliver(-1)
    latest = client.get(detail).json()
    assert latest["status"] == "succeeded"
    assert client.get(root).json() == {"active": None, "latest": latest}
    assert ProductionObservation.objects.count() == 1
    assert PlantEvent.objects.filter(action="production_imported").count() == 1
    second = send(client, root, b"malformed")
    assert client.get(root).json() == {"active": second, "latest": latest}
    deliver(second["id"])
    assert client.get(root).json()["latest"]["status"] == "refused"
    assert ProductionImportJob.objects.filter(file_bytes__isnull=False).count() == 0


def test_review_answers_must_match_the_columns_and_version(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    job = send(
        client, root, b"time,power,other\n2026-11-01 11:00,10000,30\n2026-11-01 12:00,20000,40"
    )
    deliver(job["id"])
    path = f"{root}{job['id']}/"
    for action, answer, code in (
        ("confirm", {}, 409),
        ("answers", {}, 400),
        ("answers", {"column": "unknown"}, 400),
        ("answers", {"column": "power", "unit": "kW", "timestamp_edge": "start"}, 200),
    ):
        response = client.post(
            path + action + "/", {"review_version": 1, **answer}, content_type="application/json"
        )
        assert response.status_code == code, response.content
    deliver(job["id"])
    assert client.get(path).json()["review"]["writable"] == 2
    ProductionImportJob.objects.update(expires_at=NOW)
    assert (
        client.post(
            path + "confirm/", {"review_version": 2}, content_type="application/json"
        ).status_code
        == 409
    )
    expired = client.get(path).json()
    assert expired["status"] == "expired"
    assert expired["stop_reason"] == "expired"
    assert not ProductionObservation.objects.exists()


def test_a_day_that_mixes_steps_is_named_to_the_customer(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    clocks = ("08:00", "09:00", "10:00", "11:00", "11:15", "11:30")
    rows = "\n".join(f"2026-11-01 {clock},10" for clock in clocks)
    deliver(send(client, root, f"Time,MW\n{rows}\n".encode())["id"])
    latest = client.get(root).json()["latest"]
    assert (latest["status"], latest["review"]) == (
        "refused",
        {
            "refusal_code": "unsupported_interval",
            "mixed_days": {"count": 1, "days": 1, "first_days": ["2026-11-01"]},
        },
    )


def test_all_refused_rows_still_have_a_download(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    job = send(client, root, UNREADABLE)
    deliver(job["id"])
    latest = client.get(root).json()["latest"]
    assert latest["stop_reason"] == "no_valid_rows"
    assert latest["has_refused_rows"] is True
    response: Any = client.get(f"{root}{job['id']}/refused.xlsx", HTTP_ACCEPT=XLSX_MIME)
    cell = load_workbook(BytesIO(response.content)).worksheets[0]["D2"]
    assert (cell.value, cell.data_type) == ("=1+1", "s")
    assert not ProductionObservation.objects.exists()


def test_single_time_column_without_numeric_samples_can_reach_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root = open_files(monkeypatch)
    job = send(client, root, b"Time,Production kW\n2026-11-01 11:00,=1+1\n2026-11-01 11:15,?\n")
    path = f"{root}{job['id']}/"
    deliver(job["id"])
    review = client.get(path).json()["review"]
    assert review["questions"] == ["timestamp_edge"]
    assert review["column_options"][0]["example_producing_row"] == {}
    response = client.post(
        path + "answers/",
        {"review_version": 1, "timestamp_edge": "end"},
        content_type="application/json",
    )
    assert response.status_code == 200
    deliver(job["id"])
    refused = client.get(path).json()
    assert refused["stop_reason"] == "no_valid_rows"
    assert refused["review"]["refused_by_reason"] == {"formula_cell": 1, "unreadable_value": 1}
    assert refused["has_refused_rows"] is True
    assert not ProductionObservation.objects.exists()


def test_capacity_changes_stop_a_waiting_file(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    root = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    job = send(client, root)
    row = ProductionImportJob.objects.get()
    assert (
        add_capacity_row(
            system, plant, first_day=NOW.date().isoformat(), export_limit_mw=100, dc_capacity_mw=131
        ).status_code
        == 200
    )
    deliver(job["id"])
    row.refresh_from_db()
    assert (row.status, row.stop_reason, row.file_bytes) == ("stopped", "capacity_changed", None)


def test_exhausted_reads_stop_and_release_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    job = send(client, root)
    assert claim_import(job["id"], lambda *_: False) is None
    assert claim_import(job["id"], lambda *_: True)
    ProductionImportJob.objects.update(lease_expires_at=NOW - timedelta(seconds=1), failures=4)
    deliver(job["id"])
    latest = client.get(root).json()["latest"]
    assert latest["stop_reason"] == "attempts_exhausted"
    assert not ProductionObservation.objects.exists()


def test_urgent_work_yields_the_worker_after_a_day_group_and_resumes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, root = open_files(monkeypatch)
    data = HISTORY + b"2026-11-08 11:00,2026-11-08 12:00,11\n"
    job = send(client, root, data)
    deliver(job["id"])
    path = f"{root}{job['id']}/"
    assert (
        client.post(
            path + "confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    admissions = iter((True, False))
    served = []
    deliver_production_import(
        job["id"],
        admit_background=lambda *_: next(admissions),
        mark_served=lambda plant_id, _: served.append(plant_id),
    )
    paused = ProductionImportJob.objects.get()
    assert str(paused) == f"Production import {paused.pk} for plant {paused.plant_id}"
    assert served == [paused.plant_id]
    assert paused.status == "queued"
    assert paused.lease_token is None
    assert paused.progress["days_done"] == 1
    assert not PlantEvent.objects.filter(action="production_imported").exists()
    deliver(paused.pk)
    assert client.get(path).json()["progress"]["written"] == 2
    assert ProductionObservation.objects.count() == 2
    assert ProductionObservation.objects.values("production_import_id").distinct().count() == 1
    assert client.post(path + "cancel/", {}, content_type="application/json").status_code == 409


@pytest.mark.parametrize("change", ["basis", "code_run"])
def test_a_different_meter_scope_stops_the_import_at_claim(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.models import MeasurementBasis
    from pyracast.plants.operations import revise_plant
    from pyracast.plants.parameters import PlantParameters
    from tests.support.domain import declared_start
    from tests.support.metering import connect

    system, plant = make_plant(monkeypatch)
    client = Client()
    client.force_login(system.member)
    root = (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/"
        f"plants/{plant.pk}/production/imports/"
    )
    job = send(client, root)
    if change == "basis":
        revise_plant(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            plant.pk,
            PlantParameters(
                production_start=declared_start(plant),
                name="Other meter",
                measurement_basis=MeasurementBasis.AC_GENERATION,
            ),
        )
    else:
        connect(plant, system.admin)
    deliver(job["id"])
    assert client.get(root).json()["latest"]["stop_reason"] == change + "_changed"
    assert not ProductionObservation.objects.exists()


def test_cancel_during_analysis_fences_publication_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import production_import_runtime as runtime
    from pyracast.plants.production_import_reader import Table, read_file

    client, root = open_files(monkeypatch)
    job = send(client, root)
    cancel = f"{root}{job['id']}/cancel/"

    def cancel_after_read(data: bytes, kind: str) -> Table:
        table = read_file(data, kind)
        assert client.post(cancel, {}, content_type="application/json").status_code == 200
        return table

    monkeypatch.setattr(runtime, "read_file", cancel_after_read)
    deliver(job["id"])
    assert client.post(cancel, {}, content_type="application/json").status_code == 200
    row = ProductionImportJob.objects.get()
    assert row.status == "cancelled"
    assert not row.review
    assert row.fenced_token
    assert row.file_bytes is None
    assert not ProductionObservation.objects.exists()


@pytest.mark.parametrize("replacement", [b"11", b"invalid"])
def test_a_changed_plan_cannot_write_values_absent_from_the_confirmation(
    monkeypatch: pytest.MonkeyPatch, replacement: bytes
) -> None:
    client, root = open_files(monkeypatch)
    job = send(client, root)
    deliver(job["id"])
    path = f"{root}{job['id']}/"
    assert (
        client.post(
            path + "confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    ProductionImportJob.objects.update(
        file_bytes=HISTORY.replace(b",10\n", b"," + replacement + b"\n")
    )
    deliver(job["id"])
    assert client.get(path).json()["status"] == "stopped"
    assert not ProductionObservation.objects.exists()


def test_cancel_between_claim_and_read_keeps_the_upload_erased(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from django.db import transaction

    client, root = open_files(monkeypatch)
    job = send(client, root)

    def admit(job_id: int, _now: datetime) -> bool:
        transaction.on_commit(
            lambda: client.post(f"{root}{job_id}/cancel/", {}, content_type="application/json")
        )
        return True

    deliver_production_import(job["id"], admit_background=admit, mark_served=lambda *_: None)
    cancelled = ProductionImportJob.objects.get()
    assert cancelled.status == "cancelled"
    assert cancelled.file_bytes is None
    assert cancelled.fenced_token
    assert not ProductionObservation.objects.exists()


def test_a_plant_waiting_for_configuration_cannot_accept_a_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants.models import Plant

    client, root = open_files(monkeypatch)
    Plant.objects.update(current_configuration=None)
    assert send(client, root, status=409)["code"] == "configuration_unavailable"
    assert not ProductionImportJob.objects.exists()


def test_a_saved_hour_inside_a_file_gap_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    outside = (
        b"Start,End,MW\n2026-11-01 10:00,2026-11-01 11:00,9\n2026-11-01 12:00,2026-11-01 13:00,11\n"
    )
    for data in (HISTORY, outside):
        job = send(client, root, data)
        deliver(job["id"])
        path = f"{root}{job['id']}/"
        assert (
            client.post(
                path + "confirm/", {"review_version": 1}, content_type="application/json"
            ).status_code
            == 200
        )
        deliver(job["id"])
        assert client.get(path).json()["status"] == "succeeded"
    assert list(
        ProductionObservation.objects.order_by("starts_at").values_list("energy_mwh", flat=True)
    ) == [9, 10, 11]


def test_a_reader_does_not_open_a_trashed_plants_file(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.regions.models import Region

    client, root = open_files(monkeypatch)
    job = send(client, root)
    Region.objects.filter(pk=ProductionImportJob.objects.get().plant.region_id).update(
        deleted_at=NOW
    )
    assert claim_import(job["id"], lambda *_: True) is None
    cancelled = ProductionImportJob.objects.get()
    assert (cancelled.status, cancelled.stop_reason) == ("cancelled", "trashed")
    assert cancelled.file_bytes is None


def test_a_refusal_file_over_the_storage_limit_rejects_the_whole_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hashlib import shake_256

    client, root = open_files(monkeypatch)
    data = HISTORY + b"".join(
        b"2026-11-01 12:00,2026-11-01 13:00,"
        + shake_256(str(i).encode()).hexdigest(248).encode()
        + b"\n"
        for i in range(9000)
    )
    job = send(client, root, data)
    deliver(job["id"])
    row = ProductionImportJob.objects.get()
    assert (row.status, row.review) == ("refused", {"refusal_code": "file_limits"})
    assert row.refused_csv_gz is None
    assert row.file_bytes is None
    assert not ProductionObservation.objects.exists()


def test_weather_planning_rechecks_for_confirmation_after_selecting_the_plant(
    weather: WeatherScenario,
) -> None:
    from pyracast.accounts.models import Membership

    day = TODAY - timedelta(days=10)
    plant = weather.plant()
    client = Client()
    tenant = plant.region.tenant_id
    client.force_login(Membership.objects.get(tenant_id=tenant).user)
    root = f"/api/tenants/{tenant}/regions/{plant.region_id}/plants/{plant.pk}/production/imports/"
    saved = send(client, root, f"Start,End,MW\n{day} 11:00,{day} 12:00,10\n".encode())
    deliver(saved["id"])
    assert (
        client.post(
            f"{root}{saved['id']}/confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    deliver(saved["id"])
    job = send(client, root, f"Start,End,MW\n{day} 12:00,{day} 13:00,20\n".encode())
    deliver(job["id"])
    candidate = weather.feeds(plant).first()
    assert candidate is not None
    assert candidate.opened_at == weather.clock.now
    path = f"{root}{job['id']}/"
    assert (
        client.post(
            path + "confirm/", {"review_version": 1}, content_type="application/json"
        ).status_code
        == 200
    )
    weather.reconcile()
    assert weather.feeds(plant).get() == candidate
    assert client.post(path + "cancel/", {}, content_type="application/json").status_code == 200
    weather.reconcile()
    assert weather.feeds(plant).get() == candidate
    assert not weather.requests


@pytest.mark.parametrize("partial", [False, True])
def test_a_delivery_that_loses_its_job_to_a_purge_is_harmless(
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    from pyracast import trash
    from pyracast.accounts.authorization import Member
    from pyracast.regions.models import Region

    client, root = open_files(monkeypatch)
    job = send(client, root)
    row = ProductionImportJob.objects.get()
    region = row.plant.region
    trash.trash_region(Member(row.actor), region.tenant_id, region.pk)
    if partial:
        monkeypatch.setattr(trash, "PURGE_STATEMENT_BUDGET", 1)
    lock = Region.objects.select_for_update

    def purge_before_lock() -> Any:
        monkeypatch.setattr(Region.objects, "select_for_update", lock)
        for _ in range(100):
            trash.purge_expired(NOW + trash.RETENTION)
            if not ProductionImportJob.objects.filter(pk=row.pk).exists():
                break
        else:
            pytest.fail("The purge never removed the import")
        assert Region.objects.filter(pk=region.pk).exists() == partial
        return lock()

    monkeypatch.setattr(Region.objects, "select_for_update", purge_before_lock)
    deliver(job["id"])
    assert not ProductionImportJob.objects.exists()


def test_retention_does_not_reclassify_a_cancelled_job_as_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.plants import production_import_jobs as jobs

    client, root = open_files(monkeypatch)
    job = send(client, root)
    expires = ProductionImportJob.objects.get().expires_at
    lock = jobs.lock_job

    def cancel_first(job_id: int) -> ProductionImportJob | None:
        assert job_id == job["id"]
        response = client.post(f"{root}{job_id}/cancel/", {}, content_type="application/json")
        assert response.status_code == 200
        return lock(job_id)

    monkeypatch.setattr(jobs, "lock_job", cancel_first)
    assert jobs.expire_abandoned_production_imports(expires, 1) == 0
    assert ProductionImportJob.objects.get().status == "cancelled"


@pytest.mark.parametrize("confirmed", [False, True])
def test_cancel_wins_over_a_late_read_failure(
    monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    from pyracast.plants import production_import_runtime as runtime
    from pyracast.plants.production_import_reader import Table, read_file

    client, root = open_files(monkeypatch)
    job = send(client, root)
    path = f"{root}{job['id']}/"
    if confirmed:
        deliver(job["id"])
        response = client.post(
            path + "confirm/", {"review_version": 1}, content_type="application/json"
        )
        assert response.status_code == 200

    def interrupted(data: bytes, kind: str) -> Table:
        response = client.post(path + "cancel/", {}, content_type="application/json")
        assert response.status_code == 200
        return read_file(data.replace(b",10\n", b",invalid\n") if confirmed else b"", kind)

    monkeypatch.setattr(runtime, "read_file", interrupted)
    deliver(job["id"])
    row = ProductionImportJob.objects.get()
    assert row.status == "cancelled"
    assert row.file_bytes is None
    assert row.fenced_token
    assert not ProductionObservation.objects.exists()


def test_refused_download_uses_the_readers_language(monkeypatch: pytest.MonkeyPatch) -> None:
    client, root = open_files(monkeypatch)
    job = send(client, root, UNREADABLE)
    deliver(job["id"])
    for language, header, formula, unreadable in (
        (
            "tr",
            ("Sayfa", "Sat\u0131r", "Zaman", "Ham değer", "Gerekçe"),
            "Formül hücresi",
            "Okunamayan değer",
        ),
        (
            "en",
            ("Sheet", "Row", "Time", "Raw value", "Reason"),
            "Formula cell",
            "Unreadable value",
        ),
    ):
        response: Any = client.get(f"{root}{job['id']}/refused.xlsx", HTTP_ACCEPT_LANGUAGE=language)
        assert response["Content-Type"] == XLSX_MIME
        sheet = load_workbook(BytesIO(response.content)).worksheets[0]
        assert list(sheet.iter_rows(values_only=True)) == [
            header,
            ("CSV", 2, "2026-11-01 11:00", "=1+1", formula),
            ("CSV", 3, "2026-11-01 12:00", "?", unreadable),
        ]


def test_refused_rows_download_is_fast_cached_and_throttled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import csv
    import gzip
    from datetime import datetime
    from io import StringIO
    from time import thread_time

    from pyracast.plants import production_import_api, refused_rows_workbook

    client, root = open_files(monkeypatch)
    start = datetime(2024, 1, 1)
    rows = "".join(
        f"{start + timedelta(minutes=15 * i)},{start + timedelta(minutes=15 * i + 15)},unreadable\n"
        for i in range(90_000)
    )
    good = "2026-10-01 12:00,2026-10-01 13:00,20\n"
    job = send(client, root, ("Start,End,MW\n" + good + rows).encode())
    deliver(job["id"])
    url = f"{root}{job['id']}/refused.xlsx"

    spent = thread_time()
    first: Any = client.get(url)
    spent = thread_time() - spent
    assert first.status_code == 200
    assert "no-store" in first["Cache-Control"]
    assert spent < 1.5

    # A repeat download for the same job and language serves the cached workbook without rebuilding.
    built: list[int] = []
    real_builder = refused_rows_workbook.refused_rows_workbook

    def counted(*args: Any, **kwargs: Any) -> bytes:
        built.append(1)
        return real_builder(*args, **kwargs)

    monkeypatch.setattr(production_import_api, "refused_rows_workbook", counted)
    second: Any = client.get(url)
    assert second.status_code == 200
    assert second.content == first.content
    assert built == []

    # Reaching the per-user download limit answers 429 without touching the upload budget.
    statuses = [client.get(url).status_code for _ in range(25)]
    assert 429 in statuses

    # Cache eviction and uncached oversized entries keep memory bounded.
    monkeypatch.setattr(production_import_api, "_refused_cache_bytes", 0)
    production_import_api._refused_cache.clear()
    with monkeypatch.context() as small:
        small.setattr(production_import_api, "_REFUSED_CACHE_LIMIT", 10)
        small.setattr(production_import_api, "refused_rows_workbook", lambda *_: b"1234")
        assert production_import_api._cached_refused_workbook(1, 1, b"a") == b"1234"
        assert production_import_api._cached_refused_workbook(1, 2, b"b") == b"1234"
        assert production_import_api._cached_refused_workbook(1, 3, b"c") == b"1234"
        assert len(production_import_api._refused_cache) == 2
        small.setattr(production_import_api, "refused_rows_workbook", lambda *_: b"12345678")
        assert production_import_api._cached_refused_workbook(1, 4, b"d") == b"12345678"
        assert len(production_import_api._refused_cache) == 2

    # Streaming workbook writer preserves empty, padded and XML-special values across flushes.
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(("Sheet 1", 2, "2026-11-01 11:00", "  padded & <tag>  ", "unreadable_value"))
    writer.writerow(("CSV", 3, "2026-11-01 12:00", "", "unreadable_value"))
    gz = gzip.compress(buf.getvalue().encode("utf-8"))
    with monkeypatch.context() as flush:
        flush.setattr(refused_rows_workbook, "_FLUSH_ROWS", 2)
        built_bytes = refused_rows_workbook.refused_rows_workbook(
            gz,
            ["Sheet", "Row", "Time", "Raw value", "Reason"],
            {"unreadable_value": "Unreadable value"},
        )
    sheet = load_workbook(BytesIO(built_bytes)).worksheets[0]
    assert list(sheet.iter_rows(values_only=True)) == [
        ("Sheet", "Row", "Time", "Raw value", "Reason"),
        ("Sheet 1", 2, "2026-11-01 11:00", "  padded & <tag>  ", "Unreadable value"),
        ("CSV", 3, "2026-11-01 12:00", None, "Unreadable value"),
    ]
