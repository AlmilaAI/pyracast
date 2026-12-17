import csv
import hashlib
import json
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO, StringIO
from multiprocessing import get_context
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import django
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import get_commands
from django.db import connection
from django.test import Client
from django.utils import timezone
from openpyxl import Workbook

from pyracast.accounts.models import OutboundMail
from pyracast.api.permissions import ADMIN, PLANT, ROUTE_POLICIES, Access, Policy, Throttle
from pyracast.plants import production_changes
from pyracast.plants.models import Plant, PlantEvent, ProductionImport, ProductionObservation
from pyracast.plants.production import production_history
from tests.support.domain import NOW, System
from tests.support.plant_operations import make_plant
from tests.support.production_changes import edit, provider, write
from tests.support.provisional_measurements import DAY, acquisition

pytestmark = pytest.mark.django_db(transaction=True)
LOCAL = ZoneInfo("Europe/Istanbul")
STAMP = datetime(2026, 11, 1, 12, tzinfo=LOCAL)
HEADER = "Start,End,MW\n"


def history(rows: list[tuple[datetime, int]], minutes: int = 60) -> bytes:
    return (
        HEADER
        + "".join(
            f"{start.isoformat()},{(start + timedelta(minutes=minutes)).isoformat()},{power}\n"
            for start, power in rows
        )
    ).encode()


class Screen:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, label: str = "") -> None:
        self.system, self.plant = make_plant(monkeypatch, label=label)
        self.client = Client()
        self.client.force_login(self.system.member)
        self.root = imports_url(self.system, self.plant)
        self.job = ""

    def upload(self, data: bytes, name: str = "power.csv", status: int = 201) -> dict[str, Any]:
        response = self.client.post(self.root, {"file": SimpleUploadedFile(name, data)})
        assert response.status_code == status
        body: dict[str, Any] = response.json()
        if status == 201:
            self.job = f"{self.root}{body['id']}/"
        return body

    def deliver(self) -> Any:
        from pyracast.plants import production_import_runtime as runtime
        from pyracast.plants.models import ProductionImportJob

        job_id = int(self.job.split("/")[-2])
        runtime.deliver_production_import(
            job_id, admit_background=lambda *_: True, mark_served=lambda *_: None
        )
        return ProductionImportJob.objects.get(pk=job_id)

    def post(self, action: str, version: int = 1, **answers: Any) -> None:
        result = self.client.post(
            self.job + action + "/",
            {"review_version": version, **answers},
            content_type="application/json",
        )
        assert result.status_code == 200, result.content

    def finish(self, version: int = 1) -> Any:
        self.post("confirm", version)
        job = self.deliver()
        while job.status == "queued":
            job = self.deliver()
        assert job.status == "succeeded"
        assert job.file_bytes is None
        return job


def imports_url(system: System, plant: Plant) -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}"
        f"/plants/{plant.pk}/production/imports/"
    )


def year_file(size: int, excel: bool) -> bytes:
    start = datetime(2025, 11, 1)
    columns = ("Time", "Production kW", "Temperature")
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(columns)
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(columns)
    for index in range(size):
        stamp = start + timedelta(minutes=index * 15)
        power = 4000 if stamp.hour == 12 else 80000 if stamp.hour == 13 else 0
        if excel:
            if index == 35040:
                sheet = book.create_sheet()
                sheet.append(columns)
            sheet.append((stamp, power, 20))
        else:
            writer.writerow((stamp, power, 20))
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue() if excel else output.getvalue().encode()


@pytest.mark.subprocess
@pytest.mark.parametrize(("size", "excel"), [(35040, False), (67200, True)])
def test_full_history_is_one_import(
    monkeypatch: pytest.MonkeyPatch,
    size: int,
    excel: bool,
) -> None:
    data = year_file(size, excel)
    monkeypatch.setenv("PGDATABASE", connection.settings_dict["NAME"])
    with ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn"), initializer=django.setup
    ) as worker:
        rss = worker.submit(
            import_history, data, "history.xlsx" if excel else "history.csv", size
        ).result()
    assert rss < 768
    batch = ProductionImport.objects.get()
    assert (batch.unit, batch.interval_minutes) == ("kW", 15)
    assert batch.observations.count() == size
    assert batch.observations.filter(energy_mwh=1).count() == size // 24
    assert PlantEvent.objects.get(action="production_imported").details["written"] == size
    assert not OutboundMail.objects.exists()


def import_history(data: bytes, name: str, size: int) -> float:
    monkeypatch = pytest.MonkeyPatch()
    screen = Screen(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(days=730))
    # Authentication markers and database expiry must follow the same plant clock.
    session_clock = SimpleNamespace(time=lambda: timezone.now().timestamp())
    monkeypatch.setattr("pyracast.accounts.sessions.time", session_clock)
    monkeypatch.setattr("pyracast.accounts.middleware.time", session_clock)
    screen.client.force_login(screen.system.member)
    started = perf_counter()
    screen.upload(data, name)
    job = screen.deliver()
    assert job.status == "review"
    assert not ProductionObservation.objects.exists()
    assert len(job.review["column_options"]) == 2
    screen.post("answers", column="Production kW", timestamp_edge="start", unit="kW")
    job = screen.deliver()
    assert job.review["writable"] == size
    assert job.file_unit == "kW"
    locks: list[float] = []

    def measure(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        result = execute(sql, params, many, context)
        if 'FROM "plants_plant"' in sql and "FOR UPDATE" in sql:
            acquired = perf_counter()
            connection.on_commit(lambda: locks.append(perf_counter() - acquired))
        return result

    with connection.execute_wrapper(measure):
        job = screen.finish(2)
    assert job.progress["written"] == size
    # Linux preserves getrusage peaks across exec. VmHWM belongs to this address space.
    peak = next(
        line
        for line in Path("/proc/self/status").read_text().splitlines()
        if line.startswith("VmHWM:")
    )
    rss = int(peak.split()[1]) / 1024
    print(size, "rows", perf_counter() - started, "seconds", max(locks), "max lock", rss, "MiB")
    assert len(locks) >= size // (7 * 96)
    assert max(locks) < 5
    return rss


def test_later_files_change_only_differences_and_finished_hash_is_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    hours = [STAMP + timedelta(hours=i) for i in range(5)]
    original = history(list(zip(hours, [10, 10, 9, 10, 10], strict=True)))
    screen.upload(original)
    screen.deliver()
    job = screen.finish()
    assert job.file_unit == job.production_import.unit == "MW"
    write(
        screen.system,
        screen.plant,
        [
            edit(
                hours[0], 12, revision_id=(ProductionObservation.objects.get(starts_at=hours[0]).pk)
            )
        ],
    )
    assert screen.upload(original, status=200)["duplicate_of_existing"] is True
    assert ProductionObservation.objects.get(starts_at=hours[0], is_current=True).energy_mwh == 12
    screen.upload(history(list(zip(hours[:4], [11, 12, 13, 10], strict=True))))
    review = screen.deliver().review
    assert (review["displaced_typed"], review["displaced_imported"]) == (1, 2)
    assert review["unchanged"] == 1
    assert screen.finish().progress["written"] == 3
    assert ProductionObservation.objects.count() == 9
    assert ProductionObservation.objects.get(starts_at=hours[-1]).energy_mwh == 10
    legacy = history([(STAMP, 14)])
    ProductionImport.objects.create(
        plant=screen.plant,
        import_key=uuid4(),
        file_sha256=hashlib.sha256(legacy).hexdigest(),
        unit="MWh",
        file_name="prior.csv",
        measurement_basis="net_export",
        imported_by=screen.system.member,
    )
    assert screen.upload(legacy, status=200)["duplicate_of_existing"] is True


def test_quarters_cannot_hide_partial_manual_or_meter_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    config = screen.plant.current_configuration
    assert config
    acquisition((config, provider(screen.system, screen.plant)))
    write(screen.system, screen.plant, [edit(STAMP, 10), edit(STAMP + timedelta(hours=1), 11)])
    rows = [(STAMP + i * timedelta(minutes=15), 20) for i in range(16) if i not in (3, 11)]
    screen.upload(history(rows, 15))
    review = screen.deliver().review
    assert review["refused_by_reason"] == {"partial_interval_overlap": 6}
    assert (review["displaced_typed"], review["displaced_meter"]) == (1, 1)
    assert screen.finish().progress["written"] == 8
    result = production_history(screen.plant, start_date=DAY, end_date=DAY)
    assert [r["effective"]["energy_mwh"] for r in result["intervals"][12:16]] == [10, 20, 26, 20]
    screen.upload(history([(STAMP + timedelta(hours=1), 30)]))
    assert screen.deliver().review["displaced_imported"] == 4
    assert screen.finish().progress["written"] == 1


def test_bilingual_exports_keep_status_and_never_replace_equal_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    qualities = ["valid", "outage", "curtailed", "invalid", "mixed"]
    write(
        screen.system,
        screen.plant,
        [edit(STAMP + timedelta(hours=i), 10, quality=q) for i, q in enumerate(qualities[:-1])],
    )
    for lang, unit, number in (("en", "mwh", 10), ("tr", "kwh", 10000)):
        messages = json.loads(Path(f"web/messages/{lang}/core.json").read_text())
        cols = messages["CsvFile"]["columns"]
        labels = messages["Enums"]["ObservationQuality"] | {
            "mixed": messages["CsvFile"]["words"]["mixed"]
        }
        buffer = StringIO()
        writer = csv.writer(buffer)
        writer.writerow([cols[k] for k in ("start", "end", "actual_" + unit, "status", "source")])
        for i, q in enumerate(qualities):
            stamp = STAMP + timedelta(hours=i)
            writer.writerow(
                [
                    stamp.isoformat(),
                    (stamp + timedelta(hours=1)).isoformat(),
                    number,
                    labels[q],
                    "'+meter",
                ]
            )
        screen.upload(buffer.getvalue().encode())
        review = screen.deliver().review
        assert review["refused_by_reason"] == {"mixed_status": 1}
        assert review["unchanged"] == 4
        assert screen.finish().progress["written"] == 0
    assert ProductionObservation.objects.count() == 4


def test_conflicts_and_formulas_are_downloadable_but_never_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    screen.upload(
        history(
            [
                (STAMP, 20),
                (STAMP, 21),
                (STAMP + timedelta(hours=1), 20),
                (STAMP + timedelta(hours=1), 20),
            ]
        )
        + b"2026-11-01 14:00,2026-11-01 15:00,=1+1\n"
    )
    review = screen.deliver().review
    assert review["refused_by_reason"] == {"conflicting_duplicate": 2, "formula_cell": 1}
    assert screen.finish().progress["written"] == 1
    response: Any = screen.client.get(screen.job + "refused.csv")
    assert response.status_code == 200
    assert "no-store" in response["Cache-Control"]
    assert b"'=1+1" in b"".join(response.streaming_content)
    screen.upload(history([(STAMP, 12)]).replace(b"MW", b"inverter_ac MW"))
    assert screen.deliver().review["refusal_code"] == "wrong_meter_basis"


def test_imports_are_scoped_to_the_admins_plant(monkeypatch: pytest.MonkeyPatch) -> None:
    screen = Screen(monkeypatch)
    other = Screen(monkeypatch, "other")
    for name in ("meter.xls", "meter.txt"):
        screen.upload(b"invalid", name, 400)
    job = screen.upload(history([(STAMP, 20)]))
    for path in ("", "refused.csv", "confirm/", "answers/", "cancel/"):
        url = other.root + str(job["id"]) + "/" + path
        response = (
            other.client.get(url)
            if path in ("", "refused.csv")
            else other.client.post(url, {"review_version": 1}, content_type="application/json")
        )
        assert response.status_code == 404
    assert other.client.get(screen.root).status_code in (403, 404)
    assert screen.client.get(screen.job).status_code == 200


def test_only_import_mutations_consume_the_write_budget() -> None:
    root = PLANT + "production/imports/"
    detail = root + "<int:job_id>/"
    write_policy = Policy(Access.ADMIN, Throttle.PRODUCTION_IMPORT)
    assert ROUTE_POLICIES.get(root) == {"GET": ADMIN, "POST": write_policy}
    for path in ("", "refused.csv"):
        assert ROUTE_POLICIES[detail + path] == {"GET": ADMIN}
    for path in ("answers/", "confirm/", "cancel/"):
        assert ROUTE_POLICIES[detail + path] == {"POST": write_policy}


def test_there_is_no_alternate_file_writer() -> None:
    assert PLANT + "production/preview/" not in ROUTE_POLICIES
    assert not hasattr(production_changes, "import_observations")
    assert "import_production" not in get_commands()


@pytest.mark.parametrize("ending", ["cancelled", "expired", "stopped"])
def test_an_interrupted_file_can_finish_without_repeating_days(
    monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from pyracast.plants.models import ProductionImportJob
    from pyracast.retention import RETENTION

    screen = Screen(monkeypatch)
    data = history([(STAMP - timedelta(days=i), 15) for i in range(10)])
    screen.upload(data)
    screen.deliver()
    screen.post("confirm")
    save = ProductionImportJob.save

    def stop() -> None:
        if ending == "cancelled":
            screen.post("cancel")
        elif ending == "expired":
            next(r for r in RETENTION if r.rows == "abandoned_production_imports").run(
                NOW + timedelta(days=2)
            )
        else:
            write(screen.system, screen.plant, [edit(STAMP, 20)])

    def interrupt(row: Any, *args: Any, **kwargs: Any) -> None:
        save(row, *args, **kwargs)
        if row.day_cursor and row.status == "writing":
            connection.on_commit(stop)

    with monkeypatch.context() as context:
        context.setattr(ProductionImportJob, "save", interrupt)
        partial = screen.deliver()
    assert partial.status == ending
    count = partial.progress["written"]
    assert 0 < count < 10
    assert partial.file_bytes is None
    assert PlantEvent.objects.get(action="production_imported").details["written"] == count
    screen.upload(data)
    assert screen.deliver().review["unchanged"] == count
    assert screen.finish().progress["written"] == 10 - count
    assert screen.upload(data, status=200)["duplicate_of_existing"] is True


def test_review_cannot_authorise_a_new_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    screen = Screen(monkeypatch)
    screen.upload(history([(STAMP, 10)]))
    job = screen.deliver()
    region = screen.system.region
    region.revision += 1
    region.save(update_fields=("revision",))
    result = screen.client.post(
        screen.job + "confirm/", {"review_version": 1}, content_type="application/json"
    )
    assert result.status_code == 409
    assert result.json()["code"] == "production_import_stale_review"
    job.refresh_from_db()
    assert job.status == "stopped"
    assert job.stop_reason == "configuration_changed"
    assert job.file_bytes is None


def test_incomplete_quarters_leave_earlier_entries_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.support.metering import connect

    screen = Screen(monkeypatch)
    write(screen.system, screen.plant, [edit(STAMP, 12), edit(STAMP + timedelta(hours=1), 13)])
    connect(screen.plant, screen.system.admin)
    screen.plant.refresh_from_db()
    screen.upload(
        history([(STAMP + i * timedelta(minutes=15), 20) for i in range(8) if i != 3], 15)
    )
    review = screen.deliver().review
    assert review["displaced_earlier_entered"] == 1
    assert review["refused_by_reason"] == {"partial_interval_overlap": 3}
    assert screen.finish().progress["written"] == 4
    rows = production_history(screen.plant, start_date=DAY, end_date=DAY)["intervals"]
    assert [row["effective"]["energy_mwh"] for row in rows[12:14]] == [12, 20]


def test_equal_energy_can_correct_a_status_without_a_status_column(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    times = [STAMP + timedelta(hours=i) for i in range(4)]
    write(
        screen.system,
        screen.plant,
        [
            edit(t, t.hour, quality=q)
            for t, q in zip(times, ("invalid", "outage", "curtailed", "valid"), strict=True)
        ],
    )
    screen.upload(history([(t, t.hour) for t in times]))
    review = screen.deliver().review
    assert (review["unchanged"], review["displaced_typed"]) == (1, 3)
    assert screen.finish().progress["written"] == 3
    assert ProductionObservation.objects.filter(is_current=True, quality="valid").count() == 4


@pytest.mark.parametrize(
    ("name", "saved"),
    [("m" * 300 + ".csv", "m" * 251 + ".csv"), ("me\0ter.csv", "meter.csv")],
)
def test_multipart_bounds_and_cleans_the_saved_filename(
    monkeypatch: pytest.MonkeyPatch, name: str, saved: str
) -> None:
    screen = Screen(monkeypatch)
    body = screen.upload(history([(STAMP, 10)]), name)
    assert body["file_name"] == saved


@pytest.mark.parametrize("minutes", [15, 30, 60])
def test_import_after_a_code_switch_does_not_displace_pre_meter_values(
    monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    from tests.support.meter_periods import OTHER_CODE, Meter, attach

    screen = Screen(monkeypatch)
    write(screen.system, screen.plant, [edit(STAMP, 1)])
    attach(monkeypatch, screen.plant, screen.system.admin, NOW)
    attach(monkeypatch, screen.plant, screen.system.admin, NOW, Meter(12, code=OTHER_CODE))
    screen.upload(
        history([(STAMP + timedelta(minutes=i), 20) for i in range(0, 120, minutes)], minutes)
    )
    review = screen.deliver().review
    assert review["displaced_earlier_entered"] == 0
    assert screen.finish().progress["written"] == 120 // minutes
