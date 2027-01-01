import json
import resource
import runpy
import sys
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any, cast

import httpx
import numpy as np
import numpy.typing as npt
import pytest
from omfiles import OmFileWriter

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store import child, named_run, objects
from pyracast.openmeteo.public_store.cells import NativeGrid, RegularGrid, Site
from pyracast.openmeteo.public_store.hours import hourly_light, hourly_state
from pyracast.openmeteo.public_store.named_run import read_named_runs
from pyracast.openmeteo.public_store.objects import Limits, SharedObjects, StoredArray, StoreObjects
from pyracast.openmeteo.public_store.sun import diffuse_from_global, direct_normal
from pyracast.openmeteo.series import HourWindow, Model, Point, decode_forecast
from tests.support.public_store import (
    RECORDED,
    PublicStore,
    reader_of,
    recorded_run,
    recorded_store,
    served,
    whole,
)

ICON_RUN = datetime(2026, 12, 23, tzinfo=UTC)
ICON_FOLDER = "data_run/dwd_icon_global_native/2026/12/23/0000Z"
TEMPERATURE = f"{ICON_FOLDER}/temperature_2m.om"
GRID_FILE = "data/dwd_icon_global_native/static/grid.bin"
POINT = Point(39, 35)
SMALL_GRID = RegularGrid(3, 3, np.float32(39), np.float32(0.25), np.float32(0.25))
SHARED_LIMITS = Limits(requests=10, bytes=64_000, part_bytes=16_384, seconds=30)


def _client(store: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(store))


def test_two_points_share_a_block_and_a_crossing_read_gets_its_exact_range() -> None:
    body = bytes(range(251)) * 100
    store = PublicStore({"field.om": whole(body)})

    with _client(store) as client:
        shared = SharedObjects(client, SHARED_LIMITS)
        assert shared.size("field.om") == len(body)
        assert shared.part("field.om", 40, 5) == body[40:45]
        assert shared.part("field.om", 100, 7) == body[100:107]
        assert shared.part("field.om", 8190, 5) == body[8190:8195]

    assert [request.headers["Range"] for request in store.requests] == [
        "bytes=-2048",
        "bytes=0-8191",
        "bytes=8190-8194",
    ]


@pytest.mark.parametrize("fail", [False, True])
def test_concurrent_readers_share_one_range_and_its_outcome(
    monkeypatch: pytest.MonkeyPatch, fail: bool
) -> None:
    reached_store, joined, release = Event(), Event(), Event()
    store = PublicStore({"field.om": whole(b"values")})

    class JoiningFuture(Future[object]):
        def result(self, timeout: float | None = None) -> object:
            joined.set()
            return super().result(timeout)

    def response(request: httpx.Request) -> httpx.Response:
        reached_store.set()
        assert release.wait(5)
        answer = store(request)
        return httpx.Response(503) if fail else answer

    monkeypatch.setattr(objects, "Future", JoiningFuture)
    with _client(response) as client, ThreadPoolExecutor(2) as pool:
        shared = SharedObjects(client, SHARED_LIMITS)
        first = pool.submit(shared.part, "field.om", 0, 6)
        try:
            assert reached_store.wait(5)
            second = pool.submit(shared.part, "field.om", 0, 6)
            assert joined.wait(5)
        finally:
            release.set()
        if fail:
            with pytest.raises(OpenMeteoError) as left:
                first.result(5)
            with pytest.raises(OpenMeteoError) as right:
                second.result(5)
            assert left.value is right.value
            assert (left.value.code, left.value.status_code) == ("provider_request_failed", 503)
        else:
            assert first.result(5) == b"values"
            assert second.result(5) == b"values"

    assert len(store.requests) == 1


def _heights(folder: Path, values: npt.NDArray[np.float64]) -> PublicStore:
    path = folder / "heights.om"
    writer = OmFileWriter(str(path))
    writer.close(writer.write_array(values.astype(np.float32), chunks=values.shape, scale_factor=1))
    return PublicStore({"heights.om": whole(path.read_bytes())})


def _read(
    store: Callable[[httpx.Request], httpx.Response],
    *,
    model: Model = Model.ICON_GLOBAL,
    point: Point = POINT,
    run: datetime = ICON_RUN,
    hours: int = 73,
) -> dict[str, object]:
    with httpx.Client(
        base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(store)
    ) as client:
        answer = read_named_runs(client, model, (point,), run, hours)[0]
    if isinstance(answer, OpenMeteoError):
        raise answer
    return answer


def _refusal(
    store: Callable[[httpx.Request], httpx.Response], *, run: datetime = ICON_RUN, hours: int = 73
) -> OpenMeteoError:
    with pytest.raises(OpenMeteoError) as caught:
        _read(store, run=run, hours=hours)
    return caught.value


@pytest.mark.parametrize(
    "answer",
    RECORDED["answers"],
    ids=lambda answer: f"{answer['model']}-{answer['latitude']}",
)
def test_store_gives_the_answer_that_the_service_gave(answer: dict[str, Any]) -> None:
    run = recorded_run(answer)
    payload = _read(
        recorded_store(),
        model=Model(answer["model"]),
        point=Point(answer["latitude"], answer["longitude"]),
        run=run,
    )

    assert payload == answer["payload"]
    window = HourWindow(run, run + timedelta(hours=72))
    assert decode_forecast(payload, window, run, "") == decode_forecast(
        answer["payload"], window, run, ""
    )


@pytest.mark.parametrize("absent", ["meta.json", "cloud_cover_high.om"])
def test_incomplete_run_is_not_ready_yet(absent: str) -> None:
    store = recorded_store()
    del store.objects[f"{ICON_FOLDER}/{absent}"]

    refusal = _refusal(store)

    assert (refusal.code, refusal.retryable) == ("provider_run_not_ready", True)


def test_hours_past_the_hourly_steps_are_not_ready() -> None:
    assert _refusal(recorded_store(), hours=90).code == "provider_run_not_ready"


def test_files_of_another_run_are_refused() -> None:
    store = recorded_store()
    folder = "data_run/dwd_icon_global_native/2026/12/23/0600Z"
    for path in list(store.objects):
        store.objects[path.replace(ICON_FOLDER, folder)] = store.objects[path]
    run = ICON_RUN + timedelta(hours=6)

    assert _refusal(store, run=run).code == "invalid_provider_schema"
    store.objects[f"{folder}/meta.json"] = whole(
        json.dumps({"reference_time": "2026-12-23T06:00:00Z"}).encode()
    )
    assert _refusal(store, run=run).code == "invalid_provider_schema"


def test_file_replaced_between_two_reads_is_asked_again_later() -> None:
    store = recorded_store()

    def replacing(request: httpx.Request) -> httpx.Response:
        response = store(request)
        if request.url.path == f"/{TEMPERATURE}":
            store.objects[TEMPERATURE] = replace(store.objects[TEMPERATURE], etag='"newer"')
        return response

    refusal = _refusal(replacing)

    assert (refusal.code, refusal.retryable, refusal.status_code) == (
        "provider_request_failed",
        True,
        412,
    )


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda size: size - 24, id="trailer"),
        pytest.param(lambda size: size - 208 + 144, id="dimensions"),
    ],
)
def test_damaged_file_is_refused(damage: Callable[[int], int]) -> None:
    store = recorded_store()
    held = store.objects[TEMPERATURE]
    store.objects[TEMPERATURE] = replace(
        held, pieces=(*held.pieces, (0, b"OM\x03"), (damage(held.size), b"\xff" * 4))
    )

    assert _refusal(store).code == "invalid_provider_schema"


def test_other_grid_file_is_refused() -> None:
    other, empty = recorded_store(), recorded_store()
    held = other.objects[GRID_FILE]
    other.objects[GRID_FILE] = replace(held, pieces=(*held.pieces, (8, b"\x02")))
    empty.objects[GRID_FILE] = replace(
        held,
        pieces=tuple(
            (at, bytes(len(piece)) if len(piece) == 16 and at > 40_000_000 else piece)
            for at, piece in held.pieces
        ),
    )

    assert _refusal(other).code == "invalid_provider_schema"
    assert _refusal(empty).code == "invalid_provider_schema"


@pytest.mark.parametrize("place", ["", "bytes 1-2047/188846504", "bytes 0-17839/7"])
def test_answer_for_other_bytes_is_refused(place: str) -> None:
    store = recorded_store()

    def displaced(request: httpx.Request) -> httpx.Response:
        response = store(request)
        if request.url.path == f"/{GRID_FILE}":
            response.headers["Content-Range"] = place
        return response

    assert _refusal(displaced).code == "invalid_provider_schema"


@pytest.mark.parametrize("tags", [["", ""], ['W/"a"', 'W/"a"'], ['"a"', '"b"'], ['"a"', ""]])
def test_parts_without_one_strong_version_are_refused(tags: list[str]) -> None:
    store = recorded_store()
    left = iter(tags)

    def versioned(request: httpx.Request) -> httpx.Response:
        request.headers.pop("If-Match", None)
        response = store(request)
        if request.url.path == f"/{TEMPERATURE}":
            response.headers["ETag"] = next(left, tags[-1])
        return response

    assert _refusal(versioned).code == "invalid_provider_schema"


@pytest.mark.parametrize(
    "path", [TEMPERATURE, "data/dwd_icon_global_native/static/HSURF.om"], ids=["run", "heights"]
)
def test_file_of_another_grid_is_refused(path: str) -> None:
    store = recorded_store()
    other = "2026/12/23/0000Z/temperature_2m.om" if path == TEMPERATURE else "static/HSURF.om"
    store.objects[path] = next(
        held for name, held in store.objects.items() if "ncep_gfs013" in name and other in name
    )

    assert _refusal(store).code == "invalid_provider_schema"


@pytest.mark.parametrize(
    ("name", "value"),
    [("direct_radiation", -9999), ("diffuse_radiation", 9999), ("cloud_cover", -9999)],
)
def test_values_that_no_weather_has_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: int
) -> None:
    class Damaged(StoredArray):
        def __init__(self, store: StoreObjects, path: str, grid: tuple[int, int]) -> None:
            super().__init__(store, path, grid)
            self._damaged = path.endswith(f"/{name}.om")

        def read(self, *index: int | slice) -> npt.NDArray[np.float32]:
            values = super().read(*index).copy()
            if self._damaged:
                values[12] = value
            return values

    monkeypatch.setattr(named_run, "StoredArray", Damaged)

    assert _refusal(recorded_store()).code == "invalid_provider_schema"


@pytest.mark.parametrize("body", [b"[]", b"{", b'{"reference_time": "2026-12-22T00:00:00Z"}'])
def test_unknown_run_description_is_refused(body: bytes) -> None:
    store = recorded_store()
    store.objects[f"{ICON_FOLDER}/meta.json"] = whole(body)

    assert _refusal(store).code == "invalid_provider_schema"


@pytest.mark.parametrize("status", [200, 302, 403, 500, 503])
def test_refusing_store_is_retried(status: int) -> None:
    refusal = _refusal(
        lambda _: httpx.Response(status, headers={"Location": "https://example.org"})
    )

    assert (refusal.code, refusal.retryable, refusal.status_code) == (
        "provider_request_failed",
        True,
        status,
    )


def test_lost_connection_is_retried() -> None:
    def lost(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/{TEMPERATURE}":
            raise httpx.ReadTimeout("slow", request=request)
        return recorded_store()(request)

    refusal = _refusal(lost)

    assert (refusal.code, refusal.retryable) == ("provider_request_failed", True)


@pytest.mark.parametrize(
    ("limit", "value"), [("MAX_REQUESTS", 8), ("MAX_BYTES", 10_000), ("HTTP_BODY_SECONDS", -1)]
)
def test_reading_stops_at_its_limits(
    monkeypatch: pytest.MonkeyPatch, limit: str, value: int
) -> None:
    monkeypatch.setattr(objects, limit, value)

    refusal = _refusal(recorded_store())

    assert (refusal.code, refusal.retryable) == ("provider_request_failed", True)


@pytest.mark.parametrize(
    ("heights", "row", "column", "height"),
    [
        pytest.param([[0, 0, 0], [0, 250, 0], [0, 0, 0]], 1, 1, 250, id="near-enough"),
        pytest.param([[-999] * 3, [-999, -999, 320], [-999] * 3], 1, 2, 320, id="land-beside-sea"),
        pytest.param([[-999] * 3] * 3, 1, 1, 0, id="sea-only"),
        pytest.param([[9999] * 3] * 3, 1, 1, np.nan, id="land-without-height"),
        pytest.param([[2500] * 3] * 3, 1, 1, 2500, id="nothing-near-the-height"),
    ],
)
def test_cell_is_land_near_the_height_of_the_site(
    tmp_path: Path, heights: list[list[int]], row: int, column: int, height: float
) -> None:
    store = _heights(tmp_path, np.array(heights))
    site = Site(np.float32(39.25), np.float32(-179.75), np.float32(300))

    with httpx.Client(
        base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(store)
    ) as client:
        cell = SMALL_GRID.cell(StoreObjects(client), "heights.om", site)

    assert (cell.row, cell.column) == (row, column)
    assert float(cell.latitude) == 39 + row * 0.25
    assert float(cell.longitude) == -180 + column * 0.25
    assert cell.height_m == pytest.approx(height, nan_ok=True)


def test_nearest_triangle_is_kept_when_no_neighbour_has_the_height() -> None:
    grid = NativeGrid(GRID_FILE, 2_949_120, 1111)
    site = Site(np.float32(36.8), np.float32(30.4), np.float32(6000))

    with httpx.Client(
        base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(recorded_store())
    ) as client:
        cell = grid.cell(StoreObjects(client), "data/dwd_icon_global_native/static/HSURF.om", site)

    distance = np.hypot(float(cell.latitude) - 36.8, (float(cell.longitude) - 30.4) * 0.8)
    assert distance < 0.07


def test_point_without_a_cell_is_refused(tmp_path: Path) -> None:
    store = _heights(tmp_path, np.full((3, 3), np.nan))
    site = Site(np.float32(39.25), np.float32(-179.75), np.float32(300))

    with (
        httpx.Client(
            base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(store)
        ) as client,
        pytest.raises(OpenMeteoError, match="invalid_provider_schema"),
    ):
        SMALL_GRID.cell(StoreObjects(client), "heights.om", site)


def test_oversized_pieces_are_refused(tmp_path: Path) -> None:
    store = _heights(tmp_path, np.zeros((400, 400)))

    with httpx.Client(
        base_url=objects.STORE_ADDRESS, transport=httpx.MockTransport(store)
    ) as client:
        with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
            StoredArray(StoreObjects(client), "heights.om", (400, 400))
        asked = len(store.requests)
        with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
            StoreObjects(client).part("heights.om", 0, objects.MAX_PART_BYTES + 1)
    assert len(store.requests) == asked


def test_missing_step_leaves_the_hours_around_it_missing() -> None:
    steps = np.array([4, 7, np.nan, 13, 16, 19], dtype=np.float32)

    hours = hourly_state(steps, 3 * 3600, 13, 20)

    assert np.flatnonzero(np.isnan(hours)).tolist() == [4, 5, 6, 7, 8]
    assert hours[[0, 3, 9, 12]].tolist() == [4, 7, 13, 16]


def test_hourly_light_keeps_missing_steps_dark_nights_and_the_energy_of_a_step() -> None:
    run = int(datetime(2026, 6, 21, tzinfo=UTC).timestamp())
    steps = np.array([np.nan, 0, 150, 620, 800, 500, 90, 0, 0, np.nan, 90], dtype=np.float32)

    light = hourly_light(steps, 3 * 3600, 28, run, np.float32(39), np.float32(35))

    # The first stamp has no hour before it; step 9 covers the hours 25 to 27.
    assert np.flatnonzero(np.isnan(light)).tolist() == [0, 25, 26, 27]
    assert light[[1, 2, 19, 20, 21, 22]].tolist() == [0] * 6
    assert light[10:13].mean() == pytest.approx(800, rel=0.02)


def test_step_below_zero_gives_no_light_and_leaves_the_next_step() -> None:
    # Recorded steps and the service's answer at a public plant, run of 8 December 18:00 UTC.
    run = int(datetime(2026, 12, 8, 18, tzinfo=UTC).timestamp())
    steps = np.array([np.nan, 0, 0, 358, 88, 0, -3, 279, 61, 0, 0], dtype=np.float32)

    light = hourly_light(steps, 6 * 3600, 49, run, np.float32(37.25), np.float32(27.75))

    assert light[34:46].tolist() == [0, 0, 0, 26, 138, 277, 349, 350, 312, 237, 131, 21]


@pytest.mark.parametrize(
    ("day", "latitude", "expected"),
    [
        # The sun stands 22.4 degrees high at midnight: 100 W/m² across the sun's direction.
        pytest.param(datetime(2026, 6, 21, 22, tzinfo=UTC), 89, 100 / 0.381, id="midnight-sun"),
        pytest.param(datetime(2026, 12, 21, 10, tzinfo=UTC), 80, 0, id="polar-night"),
        pytest.param(datetime(2026, 12, 21, 22, tzinfo=UTC), 39, 0, id="night"),
    ],
)
def test_direct_normal_light_follows_the_height_of_the_sun(
    day: datetime, latitude: float, expected: float
) -> None:
    times = np.array([int(day.timestamp())])

    normal = direct_normal(
        np.array([100], dtype=np.float32), times, np.float32(latitude), np.float32(35)
    )

    assert normal[0] == pytest.approx(expected, rel=0.03)


def test_light_with_almost_no_sun_is_all_diffuse() -> None:
    times = np.array([int(datetime(2026, 12, 21, 22, tzinfo=UTC).timestamp())])
    light = np.array([3], dtype=np.float32)

    assert diffuse_from_global(light, times, np.float32(39), np.float32(35)).tolist() == [3]


@pytest.fixture
def reader(
    pyracast_logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., dict[str, object]]:
    def read(
        store: Callable[[httpx.Request], httpx.Response],
        run: datetime = ICON_RUN,
        seconds: float = child.CHILD_SECONDS,
    ) -> dict[str, object]:
        with served(store) as address:
            monkeypatch.setattr(child, "PROGRAM", reader_of(address))
            return child.read_run_apart(Model.ICON_GLOBAL, POINT, run, 73, seconds)

    return read


def _failure(reader: Callable[..., object], *order: object) -> tuple[str, bool]:
    with pytest.raises(OpenMeteoError) as caught:
        reader(*order)
    assert caught.value.status_code is None
    return caught.value.code, caught.value.retryable


def test_process_of_its_own_gives_the_same_answer(
    reader: Callable[..., dict[str, object]],
) -> None:
    answer = next(row for row in RECORDED["answers"] if row["model"] == Model.ICON_GLOBAL)

    assert reader(recorded_store()) == answer["payload"]


def test_one_reader_shares_the_run_and_keeps_other_points_when_terrain_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = recorded_store()
    recorded = [answer for answer in RECORDED["answers"] if answer["model"] == Model.ICON_GLOBAL]
    points = [Point(answer["latitude"], answer["longitude"]) for answer in recorded]
    missing = Point(4, 35)

    with served(store) as address:
        monkeypatch.setattr(child, "PROGRAM", reader_of(address))
        answers = child.read_runs_apart(
            Model.ICON_GLOBAL, (points[0], missing, points[1]), ICON_RUN, 73, child.CHILD_SECONDS
        )

    assert answers == [
        recorded[0]["payload"],
        {"failure": child.NOT_READY},
        recorded[1]["payload"],
    ]
    assert sum(request.url.path.endswith("/meta.json") for request in store.requests) == 1
    assert (
        sum(
            request.url.path == f"/{TEMPERATURE}" and request.headers["Range"] == "bytes=-2048"
            for request in store.requests
        )
        == 1
    )


@pytest.mark.parametrize(
    ("missing", "code"), [(False, "invalid_provider_schema"), (True, child.NOT_READY)]
)
def test_unreadable_terrain_leaves_the_other_points_answer(missing: bool, code: str) -> None:
    store = recorded_store()
    recorded = [answer for answer in RECORDED["answers"] if answer["model"] == Model.ICON_GLOBAL]
    points = [Point(answer["latitude"], answer["longitude"]) for answer in recorded]
    terrain = "data/copernicus_dem90/static/lat_36.om"
    if missing:
        del store.objects[terrain]

    def corrupt(request: httpx.Request) -> httpx.Response:
        answer = store(request)
        if not missing and request.url.path == f"/{terrain}":
            del answer.headers["ETag"]
        return answer

    with _client(corrupt) as client:
        good, bad = read_named_runs(client, Model.ICON_GLOBAL, points, ICON_RUN, 73)

    assert good == recorded[0]["payload"]
    assert isinstance(bad, OpenMeteoError)
    assert bad.code == code


def test_part_that_stalls_once_costs_no_point_of_a_batch_its_answer() -> None:
    store = recorded_store()
    recorded = [answer for answer in RECORDED["answers"] if answer["model"] == Model.ICON_GLOBAL]
    points = [Point(answer["latitude"], answer["longitude"]) for answer in recorded]
    stalled: set[str] = set()

    def stall_first(request: httpx.Request) -> httpx.Response:
        if request.url.path not in stalled:
            stalled.add(request.url.path)
            raise httpx.ReadTimeout("stalled", request=request)
        return store(request)

    with _client(stall_first) as client:
        answers = read_named_runs(client, Model.ICON_GLOBAL, points, ICON_RUN, 73)

    assert answers == [answer["payload"] for answer in recorded]


def test_one_reader_gives_each_of_many_runs_its_own_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = recorded_store()
    recorded = [
        answer
        for answer in RECORDED["answers"]
        if (answer["latitude"], answer["longitude"]) == (POINT.latitude, POINT.longitude)
    ]
    runs = [(Model(answer["model"]), recorded_run(answer)) for answer in recorded]
    absent = (Model.ICON_GLOBAL, ICON_RUN + timedelta(days=1))
    assert len({model for model, _ in runs}) > 1

    with served(store) as address:
        monkeypatch.setattr(child, "PROGRAM", reader_of(address))
        answers = child.read_many_runs_apart(
            POINT, [*runs[:1], absent, *runs[1:]], 73, child.CHILD_SECONDS
        )

    payloads = [answer["payload"] for answer in recorded]
    assert answers == [payloads[0], {"failure": child.NOT_READY}, *payloads[1:]]
    terrain = [
        request.headers["Range"]
        for request in store.requests
        if request.url.path == "/data/copernicus_dem90/static/lat_39.om"
    ]
    assert len(terrain) == len(set(terrain))


@pytest.mark.parametrize(
    "recorded",
    [answer for answer in RECORDED["answers"] if answer["model"].startswith("ecmwf")],
    ids=lambda answer: f"{answer['model']}-{answer['latitude']}",
)
def test_a_run_held_elsewhere_gives_the_answer_of_the_store(
    monkeypatch: pytest.MonkeyPatch, recorded: dict[str, Any]
) -> None:
    model, run = Model(recorded["model"]), recorded_run(recorded)
    point, payload = Point(recorded["latitude"], recorded["longitude"]), recorded["payload"]
    row, column = round((payload["latitude"] + 90) * 4), round((payload["longitude"] + 180) * 4)
    first = round((point.latitude + 90) * 4) - 1, round((point.longitude + 180) * 4) - 1
    store = recorded_store()
    steps = {}
    winds = ("wind_u_component_10m", "wind_v_component_10m")
    with _client(store) as client:
        reading = StoreObjects(client)
        for name in ("shortwave_radiation", "temperature_2m", *winds):
            path = f"data_run/{model.value}/{run:%Y/%m/%d/%H%M}Z/{name}.om"
            count, length = (27, 3) if model == Model.ECMWF_IFS025 else (15, 6)
            array = StoredArray(reading, path, (721, 1440))
            # Light has no value at the run itself, for which its file has no place.
            at = ((array.times() - int(run.timestamp())) // (length * 3600)).tolist()
            values = dict(zip(at, array.read(row, column, slice(0, None)).tolist(), strict=True))
            around = np.full((3, 3, count), 7.0)
            around[row - first[0], column - first[1]] = [
                values.get(step, np.nan) for step in range(count)
            ]
            steps[name] = around.tolist()
    store.requests.clear()

    with served(store) as address:
        monkeypatch.setattr(child, "PROGRAM", reader_of(address))
        held = {(model, run): child.HeldSteps(*first, steps, "files.example")}
        (answered,) = child.read_many_runs_apart(point, [(model, run)], 73, 30, held)

    clouds = {name for name in payload["hourly"] if name.startswith("cloud_cover")}
    assert answered == payload | {
        "hourly": payload["hourly"] | {name: [None] * 73 for name in clouds}
    }
    assert not [request for request in store.requests if "data_run" in request.url.path]
    order = named_run.RunOrder(model, (point,), run, 73, named_run.HeldCells(*first, steps))
    with _client(store) as client:
        assert named_run.read_orders(client, [order]) == [[answered]]


@pytest.mark.parametrize(
    ("row", "column", "count"), [(515, 860, 27), (517, 860, 27), (516, 861, 27), (516, 860, 26)]
)
def test_held_steps_that_lack_the_cell_or_an_hour_give_no_weather(
    row: int, column: int, count: int
) -> None:
    # The point's cell is row 516, column 860.
    steps = {"shortwave_radiation": np.zeros((1, 1, count)).tolist()}
    order = named_run.RunOrder(
        Model.ECMWF_IFS025,
        (POINT,),
        datetime(2026, 12, 22, 18, tzinfo=UTC),
        73,
        named_run.HeldCells(row, column, steps),
    )
    with _client(recorded_store()) as client:
        (answers,) = named_run.read_orders(client, [order])
    assert isinstance(answers, list)
    (answer,) = answers
    assert isinstance(answer, OpenMeteoError)
    assert (answer.code, answer.retryable) == (child.HELD_UNUSABLE, True)


def test_a_store_without_the_ground_is_no_fault_of_held_steps() -> None:
    store = recorded_store()
    store.objects.clear()
    steps = {"shortwave_radiation": np.zeros((1, 1, 27)).tolist()}
    order = named_run.RunOrder(
        Model.ECMWF_IFS025,
        (POINT,),
        datetime(2026, 12, 22, 18, tzinfo=UTC),
        73,
        named_run.HeldCells(516, 860, steps),
    )
    with _client(store) as client:
        ((answer,),) = cast("list[list[OpenMeteoError]]", named_run.read_orders(client, [order]))
    assert answer.code == child.NOT_READY


def test_sixteen_runs_share_a_small_pool() -> None:
    store, release = recorded_store(), Event()
    before, most = threading.active_count(), 0

    def hold(request: httpx.Request) -> httpx.Response:
        nonlocal most
        if not request.url.path.endswith("/meta.json"):
            most = max(most, threading.active_count() - before)
            if most >= child.RUNS_SIDE_BY_SIDE + named_run.MANY_RUNS_STREAMS:
                release.set()
            release.wait(2)
        return store(request)

    order = named_run.RunOrder(Model.ICON_GLOBAL, (POINT,), ICON_RUN, 73)
    with _client(hold) as client:
        answers = named_run.read_orders(client, [order] * child.RUNS_SIDE_BY_SIDE)

    recorded = next(row for row in RECORDED["answers"] if row["model"] == Model.ICON_GLOBAL)
    assert answers == [[recorded["payload"]]] * child.RUNS_SIDE_BY_SIDE
    assert most == child.RUNS_SIDE_BY_SIDE + named_run.MANY_RUNS_STREAMS == 40


def test_damaged_file_ends_only_the_process_that_reads_it(
    reader: Callable[..., dict[str, object]], pyracast_logs: pytest.LogCaptureFixture
) -> None:
    store = recorded_store()
    # Found by trial: the decoder does not check this byte and ends the whole process.
    store.damage(f"{ICON_FOLDER}/cloud_cover.om", 54701806, 76)

    assert _failure(reader, store) == ("provider_request_failed", True)
    assert "weather_store_reader_lost reason=CalledProcessError" in pyracast_logs.text


def test_missing_and_half_written_runs_are_no_absence(
    reader: Callable[..., dict[str, object]],
) -> None:
    half = recorded_store()
    del half.objects[f"{ICON_FOLDER}/meta.json"]

    assert _failure(reader, half) == (child.NOT_READY, True)
    assert _failure(reader, recorded_store(), ICON_RUN + timedelta(days=1)) == (
        child.NOT_READY,
        True,
    )


def test_store_that_answers_too_slowly_is_left(
    reader: Callable[..., dict[str, object]], pyracast_logs: pytest.LogCaptureFixture
) -> None:
    enough = Event()

    def hold(_: httpx.Request) -> httpx.Response:
        enough.wait(30)
        return httpx.Response(503)

    def read() -> dict[str, object]:
        try:
            return reader(hold, ICON_RUN, 1)
        finally:
            enough.set()

    started = monotonic()
    assert _failure(read) == ("provider_request_failed", True)
    assert monotonic() - started < 10
    assert "weather_store_reader_lost reason=TimeoutExpired" in pyracast_logs.text


def test_store_that_is_down_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    with served(recorded_store()) as address:
        monkeypatch.setattr(child, "PROGRAM", reader_of(address))

    assert _failure(lambda: child.read_run_apart(Model.ICON_GLOBAL, POINT, ICON_RUN, 73)) == (
        "provider_request_failed",
        True,
    )


@pytest.mark.parametrize("case", ["held", "missing", "rate_limited"])
def test_reader_limits_itself_before_the_first_byte(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limits: dict[int, tuple[int, int]] = {}
    stacks: list[int] = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limit: limits.update({kind: limit}))
    monkeypatch.setattr(threading, "stack_size", stacks.append)
    store = recorded_store()
    if case == "missing":
        del store.objects[f"{ICON_FOLDER}/meta.json"]

    def answer(request: httpx.Request) -> httpx.Response:
        assert len(limits) == 3
        if case == "rate_limited":
            return httpx.Response(429, headers={"Retry-After": "120"})
        return store(request)

    with served(answer) as address:
        monkeypatch.setattr(objects, "STORE_ADDRESS", address)
        run = {
            "model": "icon_global",
            "points": [[39, 35]],
            "run": ICON_RUN.isoformat(),
            "hours": 73,
        }
        monkeypatch.setattr(sys, "stdin", StringIO(json.dumps({"runs": [run]})))
        runpy.run_module(child.__package__, run_name="__main__")

    result = json.loads(capsys.readouterr().out)
    expected = {
        "held": {"points": [RECORDED["answers"][0]["payload"]]},
        "missing": {"failure": child.NOT_READY},
        "rate_limited": {
            "failure": "provider_request_failed",
            "status_code": 429,
            "retry_after_seconds": 120,
        },
    }[case]
    assert result == {"runs": [expected]}
    assert limits[resource.RLIMIT_AS][0] <= 512 * 1024 * 1024
    assert limits[resource.RLIMIT_CORE] == (0, 0)
    assert stacks == [512 * 1024]
