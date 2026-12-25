from collections.abc import Iterator, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from pyracast import outbound
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store import objects
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.weather_centres import reads
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reading import icon, roads
from pyracast.weather_centres.reading.child import ReadRun, most_seconds, read_apart
from pyracast.weather_centres.reading.content import Content, LateRunError
from pyracast.weather_centres.runs import Road, Run, Source
from pyracast.weather_centres.values import packed, unpacked
from tests.support import weather_centres as recorded
from tests.support.public_store import whole
from tests.support.weather_centres import ICON, ICON_FILES, ICON_POINTS, CentreStores

UNREADABLE = "invalid_provider_schema"
FAILED = "provider_request_failed"
BY = datetime(2027, 1, 1, tzinfo=UTC)
RUNS = [
    (Run(Source.ICON, datetime.fromisoformat(held["run"]).replace(tzinfo=UTC)), held)
    for held in ICON["runs"]
]
MORNING_RUN = RUNS[0][0]


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[CentreStores]:
    stores = CentreStores()
    with recorded.opened(stores, monkeypatch):
        yield stores


def _read(
    run: Run = MORNING_RUN,
    points: Sequence[tuple[float, float]] = ICON_POINTS,
    *,
    by: datetime = BY,
    seconds: float = 20,
) -> Content:
    return roads.read_run(run, Road.DWD, points, by=by, seconds=seconds)[0]


def _failure() -> str:
    with pytest.raises(OpenMeteoError) as caught:
        _read()
    return caught.value.code


def _row(run: Run, content: Content) -> CentreRun:
    return CentreRun(
        source=run.source,
        starts_at=run.starts_at,
        day=run.day,
        content=packed(content.values, content.per_unit),
        layout={
            **content.layout,
            "shape": list(content.values.shape),
            "per_unit": content.per_unit,
        },
    )


@pytest.mark.parametrize(("run", "held"), RUNS)
def test_hours_with_sun_equal_the_finished_run_of_the_hosted_service(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch, run: Run, held: dict[str, Any]
) -> None:
    monkeypatch.setattr(icon, "STAMPS", held["stamps"])
    row = _row(run, _read(run))

    for index, finished in enumerate(held["answers"]):
        answer: Any = reads._answer(row, index, held["stamps"])
        for name in ("latitude", "longitude", "elevation", "utc_offset_seconds"):
            assert answer[name] == finished[name]
        lit = [at for at, light in enumerate(finished["hourly"]["shortwave_radiation"]) if light]
        assert lit
        assert set(lit) <= set(row.layout["stamps"])
        assert answer["hourly"]["time"] == finished["hourly"]["time"]
        for name, values in answer["hourly"].items():
            assert [values[at] for at in lit] == [finished["hourly"][name][at] for at in lit]
        for name, unit in answer["hourly_units"].items():
            assert unit == finished["hourly_units"][name]


def test_process_of_its_own_gives_the_same_values(stores: CentreStores) -> None:
    expected = _read()

    answer = read_apart(
        MORNING_RUN, Road.DWD, ICON_POINTS, by=BY, seconds=most_seconds(Source.ICON), wait=False
    )

    assert isinstance(answer, ReadRun)
    held = unpacked(answer.content, answer.layout["shape"], answer.layout["per_unit"])
    assert held.tolist() == np.round(expected.values, 1).tolist()
    assert answer.layout["stamps"] == expected.layout["stamps"]


def test_run_is_published_with_its_newest_file(stores: CentreStores) -> None:
    published = datetime(2026, 12, 24, 9, tzinfo=UTC)
    stores.publish(published)

    assert _read().published_at == published
    with pytest.raises(LateRunError):
        _read(by=published - timedelta(minutes=1))


def test_run_that_is_not_there_costs_one_request(stores: CentreStores) -> None:
    for key in [key for key in stores.objects if key.startswith(ICON_FILES)]:
        del stores.objects[key]

    assert _failure() == NOT_READY
    assert len(stores.requests) == 1


@pytest.mark.parametrize("lost", ["ASWDIR_S", "V_10M"])
def test_half_a_run_is_not_ready(stores: CentreStores, lost: str) -> None:
    first = MORNING_RUN.starts_at.strftime(f"{lost}/r/%Y-%m-%dT%H:%M/s/PT005H00M.grib2")
    stores.lose(first)

    assert _failure() == NOT_READY


def _at(stores: CentreStores, field: str, step: int) -> str:
    (key,) = stores.named(
        f"{field}/r/{MORNING_RUN.starts_at:%Y-%m-%dT%H:%M}/s/PT{step:03}H00M.grib2"
    )
    return key


@pytest.mark.parametrize(
    ("field", "step", "of_field", "of_step"),
    [("T_2M", 5, "T_2M", 6), ("U_10M", 5, "V_10M", 5), ("ASWDIR_S", 5, "ASWDIFD_S", 5)],
)
def test_file_of_another_hour_or_field_is_refused(
    stores: CentreStores, field: str, step: int, of_field: str, of_step: int
) -> None:
    stores.objects[_at(stores, field, step)] = stores.objects[_at(stores, of_field, of_step)]

    assert _failure() == UNREADABLE


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (bytes.fromhex("07ea0c18060000"), bytes.fromhex("07ea0c18000000")),
        (bytes.fromhex("a27b8de618c4"), bytes.fromhex("a27b8de618c5")),
    ],
    ids=["run", "grid"],
)
def test_file_of_another_run_or_grid_is_refused(
    stores: CentreStores, old: bytes, new: bytes
) -> None:
    stores.rewrite("PT005H00M.grib2", old, new)

    assert _failure() == UNREADABLE


@pytest.mark.parametrize("damage", ["cut", "few_values", "no_values", "noise", "empty"])
def test_damaged_file_is_refused(stores: CentreStores, damage: str) -> None:
    key = _at(stores, "T_2M", 5)
    held = stores.objects[key]
    body = held.read(0, held.size)

    def shorter(size: int) -> bytes:
        return body[:8] + size.to_bytes(8) + body[16:size]

    spoilt = {
        "cut": body[: len(body) // 2],
        "few_values": shorter(len(body) // 8),
        "no_values": shorter(100),
        "noise": b"\1" * len(body),
        "empty": b"<html>",
    }[damage]
    stores.objects[key] = replace(whole(spoilt), changed=held.changed)

    assert _failure() == UNREADABLE


def test_value_that_is_no_number_is_refused(stores: CentreStores) -> None:
    # The lowest value of the field, to which all others are added.
    stores.rewrite(_at(stores, "T_2M", 5), bytes.fromhex("43580ef6"), bytes.fromhex("7fc00000"))

    assert _failure() == UNREADABLE


def test_value_out_of_its_range_is_refused(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(icon, "_ZERO_CELSIUS", np.float32(0))

    assert _failure() == UNREADABLE


def test_front_that_ends_too_early_is_read_further(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = _read().values.tolist()
    fields = {name: replace(field, front_bytes=0) for name, field in icon._FIELDS.items()}
    # Less than the values need, more than the headers.
    monkeypatch.setattr(icon, "_HEADER_BYTES", 700)
    monkeypatch.setattr(icon, "_FURTHER_BYTES", 2048)
    monkeypatch.setattr(icon, "_FIELDS", fields)
    before = len(stores.requests)

    assert _read().values.tolist() == expected
    assert len(stores.requests) > 2 * before


def test_part_of_a_slow_line_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    waited: list[int] = []
    asked: list[str] = []

    class Slow(CentreStores):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if "/T_2M/" in request.url.path and request.url.path.endswith("PT005H00M.grib2"):
                asked.append(request.headers["Range"])
                waited[:] = [8]
            return super().__call__(request)

    def clock() -> float:
        return monotonic() + sum(waited)

    monkeypatch.setattr(objects, "monotonic", clock)
    monkeypatch.setattr(outbound, "time", SimpleNamespace(monotonic=clock))
    with recorded.opened(Slow(), monkeypatch):
        content = _read(seconds=60)

    assert content.values.size
    assert len(asked) == 1


def test_connection_that_stands_still_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roads, "STALLED_AFTER_SECONDS", 1)
    enough, stalled = Event(), Event()

    class Stalling(CentreStores):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("PT005H00M.grib2") and not stalled.is_set():
                stalled.set()
                enough.wait(20)
            return super().__call__(request)

    started = monotonic()
    with recorded.opened(Stalling(), monkeypatch):
        try:
            content = _read()
        finally:
            enough.set()

    assert stalled.is_set()
    assert content.values.size
    assert monotonic() - started < 15


def test_place_whose_connection_breaks_is_asked_again(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = Event()

    class Breaking(CentreStores):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("HSURF.om") and not broken.is_set():
                broken.set()
                raise httpx.ReadError("The connection broke.")
            return super().__call__(request)

    with recorded.opened(Breaking(), monkeypatch):
        content = _read()

    assert broken.is_set()
    assert content.values.size


def test_service_that_stays_down_ends_at_the_limit(stores: CentreStores) -> None:
    stores.busy = 10_000
    started = monotonic()

    with pytest.raises(OpenMeteoError, match=FAILED):
        _read(seconds=2)

    assert monotonic() - started < 10


@pytest.mark.parametrize("trouble", ["busy", "unreachable"])
def test_service_that_is_down_is_left_long_before_the_limit(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    monkeypatch.setattr(roads, "PART_SECONDS", 1)
    if trouble == "busy":
        stores.busy = 10_000
    else:
        monkeypatch.setitem(roads.ADDRESSES, (Source.ICON, Road.DWD), "http://127.0.0.1:9")
    started = monotonic()

    with pytest.raises(OpenMeteoError, match=FAILED):
        _read(seconds=60)

    assert monotonic() - started < 20


def test_fifty_points_need_the_files_of_one(stores: CentreStores) -> None:
    by_place = _read(points=ICON_POINTS * 25)

    assert by_place.values.shape[0] == 50
    files = [request for request in stores.requests if ICON_FILES in request.url.path]
    # As many as for one point.
    assert len(files) < 60
