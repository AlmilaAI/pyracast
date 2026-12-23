from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connections

from pyracast.accounts.authorization import Member
from pyracast.plants import production_import_runtime as runtime
from pyracast.plants.capacity import capacity_rows, current_capacity
from pyracast.plants.models import ProductionImport, ProductionImportJob, ProductionObservation
from pyracast.plants.operations import revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_import_jobs import upload
from tests.support.domain import declared_start
from tests.support.production_changes import edit, write
from tests.support.production_files import Screen

pytestmark = pytest.mark.django_db(transaction=True)
HOUR = timedelta(hours=1)
NOON = datetime(2026, 11, 1, 12, tzinfo=ZoneInfo("Europe/Istanbul"))


def energy_file(
    rows: Sequence[tuple[datetime, object]], unit: str = "MWh", step: timedelta = HOUR
) -> bytes:
    lines = [f"Start,End,Energy ({unit})"]
    lines += [f"{start.isoformat()},{(start + step).isoformat()},{value}" for start, value in rows]
    return "\n".join(lines).encode()


THREE = energy_file([(NOON + i * HOUR, value) for i, value in enumerate((40, 42, 41))])


def save(screen: Screen, data: bytes) -> dict[str, Any]:
    screen.upload(data)
    job = screen.deliver()
    assert job.status == "review", job.review
    screen.finish()
    review: dict[str, Any] = job.review
    return review


def shown(screen: Screen) -> dict[datetime, float]:
    screen.plant.refresh_from_db()
    configuration = screen.plant.current_configuration
    assert configuration is not None
    rows = ProductionObservation.objects.filter(
        plant=screen.plant,
        measurement_basis=configuration.measurement_basis,
        is_current=True,
        is_reverted=False,
        quality="valid",
    ).order_by("starts_at")
    return {row.starts_at: float(row.energy_mwh) for row in rows}


def revise(screen: Screen, **values: Any) -> None:
    system, plant = screen.system, screen.plant
    parameters = PlantParameters(name=plant.name, production_start=declared_start(plant))
    revise_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        plant.pk,
        replace(parameters, **values),
    )


def correct_capacity(screen: Screen, **values: Any) -> None:
    capacity = current_capacity(screen.plant.pk)
    (row,) = capacity_rows(capacity)
    response = screen.client.post(
        screen.root.replace("production/imports/", "capacity/"),
        {
            "operation": "correct",
            "entry": row.entry,
            "revision": capacity.revision,
            "first_day": row.first_day.isoformat(),
            "dc_capacity_mw": row.dc_capacity_mw,
            "export_limit_mw": row.export_limit_mw,
            "inverter_station_count": row.inverter_station_count,
            **values,
        },
        content_type="application/json",
    )
    assert response.status_code == 200, response.content


def test_the_right_file_repairs_what_a_wrong_file_overwrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    save(screen, THREE)
    save(screen, energy_file([(NOON + i * HOUR, value) for i, value in enumerate((7, 9, 8))]))
    assert list(shown(screen).values()) == [7, 9, 8]
    save(screen, THREE)
    assert list(shown(screen).values()) == [40, 42, 41]


def test_a_file_sent_again_without_a_change_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    save(screen, THREE)
    saved = list(ProductionObservation.objects.order_by("pk").values())
    review = save(screen, THREE)
    assert (review["unchanged"], review["writable"]) == (3, 0)
    assert list(ProductionObservation.objects.order_by("pk").values()) == saved
    assert ProductionImport.objects.count() == 1


def test_the_same_file_sent_twice_at_once_opens_one_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    save(screen, THREE)
    barrier = Barrier(2)

    def send() -> tuple[int, bool]:
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            job, created = upload(
                Member(screen.system.member),
                screen.system.tenant.pk,
                screen.system.region.pk,
                screen.plant.pk,
                SimpleUploadedFile("power.csv", THREE),
            )
            return job.pk, created
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = [sent.result() for sent in [pool.submit(send) for _ in range(2)]]
    assert len({job_id for job_id, _ in answers}) == 1
    assert sorted(created for _, created in answers) == [False, True]
    assert ProductionImportJob.objects.count() == 2


def test_a_file_is_read_again_after_the_meter_point_was_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    save(screen, THREE)
    revise(screen, measurement_basis="ac_generation")
    assert shown(screen) == {}
    save(screen, THREE)
    assert list(shown(screen).values()) == [40, 42, 41]


def test_a_file_is_read_again_after_the_start_day_was_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    before = datetime(2025, 10, 22, 12, tzinfo=NOON.tzinfo)
    data = energy_file([(before, 40), (before + timedelta(days=1), 40)])
    assert save(screen, data)["refused_by_reason"] == {"uncovered_capacity_date": 1}
    revise(screen, production_start=date(2025, 10, 22))
    correct_capacity(screen, first_day="2025-10-22")
    save(screen, data)
    assert before in shown(screen)


def test_a_file_is_read_again_after_the_power_was_corrected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    data = energy_file([(NOON, 100), (NOON + HOUR, 118), (NOON + 2 * HOUR, 100)])
    save(screen, data)
    assert NOON + HOUR not in shown(screen)
    correct_capacity(screen, export_limit_mw=120)
    save(screen, data)
    assert shown(screen)[NOON + HOUR] == 118


@pytest.mark.parametrize("mark", ["curtailed", "invalid"])
def test_a_longer_file_keeps_the_hours_a_person_marked(
    monkeypatch: pytest.MonkeyPatch, mark: str
) -> None:
    screen = Screen(monkeypatch)
    save(screen, THREE)
    imported = ProductionObservation.objects.get(starts_at=NOON)
    write(screen.system, screen.plant, [edit(NOON, 40, revision_id=imported.pk, quality=mark)])
    rows = [(NOON + i * HOUR, value) for i, value in enumerate((40, 42, 41, 39))]
    review = save(screen, energy_file(rows))
    assert (review["unchanged"], review["writable"]) == (3, 1)
    kept = ProductionObservation.objects.get(starts_at=NOON, is_current=True)
    assert (float(kept.energy_mwh), kept.quality) == (40, mark)
    stated = b"Start,End,Energy (MWh),Status\n%s,%s,40,Valid\n" % (
        NOON.isoformat().encode(),
        (NOON + HOUR).isoformat().encode(),
    )
    save(screen, stated)
    assert shown(screen)[NOON] == 40


def quarters(screen: Screen) -> list[float]:
    """Four quarters of each of three hours, in kWh, written to the watt-hour."""
    values = [9000.123 + 100 * i for i in range(12)]
    step = timedelta(minutes=15)
    save(screen, energy_file([(NOON + i * step, v) for i, v in enumerate(values)], "kWh", step))
    return values


def hourly(values: list[float], write_as: Callable[[float], object]) -> bytes:
    sums = [sum(values[i : i + 4]) for i in range(0, 12, 4)]
    return energy_file([(NOON + i * HOUR, write_as(v)) for i, v in enumerate(sums)], "kWh")


def test_rounded_hours_leave_the_quarters_they_sum(monkeypatch: pytest.MonkeyPatch) -> None:
    screen = Screen(monkeypatch)
    values = quarters(screen)
    review = save(screen, hourly(values, round))
    assert (review["unchanged"], review["writable"]) == (3, 0)
    assert len(shown(screen)) == 12


@pytest.mark.parametrize("decimals", [3, 4, 10])
def test_finely_written_hours_leave_the_quarters_they_sum(
    monkeypatch: pytest.MonkeyPatch, decimals: int
) -> None:
    screen = Screen(monkeypatch)
    midnight = NOON.replace(hour=0)
    step = timedelta(minutes=15)
    # Each quarter is saved to the watt-hour, 0.4 Wh below what the logger measured.
    daylight = range(8 * 4, 17 * 4)
    measured = [Decimal("5000.1234") + 10 * i if i in daylight else Decimal(0) for i in range(96)]
    save(
        screen, energy_file([(midnight + i * step, v) for i, v in enumerate(measured)], "kWh", step)
    )
    saved = shown(screen)
    hours = [sum(measured[i : i + 4], Decimal(0)) for i in range(0, 96, 4)]

    def send() -> tuple[int, int]:
        rows = [(midnight + i * HOUR, f"{v:.{decimals}f}") for i, v in enumerate(hours)]
        review = save(screen, energy_file(rows, "kWh"))
        return review["unchanged"], review["writable"]

    assert send() == (24, 0)
    assert shown(screen) == saved
    hours[12] += 1
    assert send() == (23, 1)
    assert shown(screen)[NOON] == pytest.approx(float(hours[12]) / 1000, abs=1e-6)
    assert len(shown(screen)) == 93


def test_an_hour_beyond_its_rounding_replaces_the_quarters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    values = quarters(screen)
    values[0] += 0.6
    review = save(screen, hourly(values, round))
    assert (review["unchanged"], review["writable"]) == (2, 1)
    assert shown(screen)[NOON] == 36.601


def test_a_whole_number_among_finer_ones_is_not_a_rounded_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    quarters(screen)
    rows = [(NOON, "36600"), (NOON + HOUR, "38200.492"), (NOON + 2 * HOUR, "39800.492")]
    review = save(screen, energy_file(rows, "kWh"))
    assert (review["unchanged"], review["writable"]) == (2, 1)
    assert shown(screen)[NOON] == 36.6


def test_the_whole_file_tells_how_finely_its_last_days_are_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = Screen(monkeypatch)
    step = timedelta(minutes=15)
    save(screen, energy_file([(NOON + i * step, 0.075) for i in range(4)], step=step))
    earlier = [(NOON - timedelta(days=age), 8.31) for age in (14, 7)]
    review = save(screen, energy_file([*earlier, (NOON, 0)]))
    assert (review["unchanged"], review["writable"]) == (0, 3)
    assert shown(screen)[NOON] == 0


@pytest.mark.parametrize(("reading_seconds", "runs"), [(1, 1), (61, 1), (149, 1), (200, 10)])
def test_a_slow_read_leaves_time_to_write(
    monkeypatch: pytest.MonkeyPatch, reading_seconds: int, runs: int
) -> None:
    """Ten weeks take one run unless the read has used up the time a run may take."""
    clock = 0.0
    monkeypatch.setattr(runtime, "monotonic", lambda: clock)
    analyse = runtime._analyse

    def slow(job: ProductionImportJob) -> Any:
        nonlocal clock
        clock += reading_seconds
        return analyse(job)

    monkeypatch.setattr(runtime, "_analyse", slow)
    screen = Screen(monkeypatch)
    first = NOON - timedelta(days=70)
    screen.upload(energy_file([(first + timedelta(days=i), 20 + i % 7) for i in range(70)]))
    assert screen.deliver().status == "review"
    screen.post("confirm")
    taken = 1
    while screen.deliver().status == "queued":
        taken += 1
    assert taken == runs
