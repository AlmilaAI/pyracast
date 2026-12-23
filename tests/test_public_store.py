import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import numpy.typing as npt
import pytest
from omfiles import OmFileWriter

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store import objects
from pyracast.openmeteo.public_store.cells import NativeGrid, RegularGrid, Site
from pyracast.openmeteo.public_store.hours import hourly_light, hourly_state
from pyracast.openmeteo.public_store.named_run import read_named_run
from pyracast.openmeteo.public_store.objects import StoredArray, StoreObjects
from pyracast.openmeteo.public_store.sun import diffuse_from_global, direct_normal
from pyracast.openmeteo.series import HourWindow, Model, Point, decode_forecast
from tests.support.public_store import (
    RECORDED,
    PublicStore,
    recorded_run,
    recorded_store,
    whole,
)

ICON_RUN = datetime(2026, 12, 23, tzinfo=UTC)
ICON_FOLDER = "data_run/dwd_icon_global_native/2026/12/23/0000Z"
TEMPERATURE = f"{ICON_FOLDER}/temperature_2m.om"
GRID_FILE = "data/dwd_icon_global_native/static/grid.bin"
POINT = Point(39, 35)
SMALL_GRID = RegularGrid(3, 3, np.float32(39), np.float32(0.25), np.float32(0.25))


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
    with httpx.Client(transport=httpx.MockTransport(store)) as client:
        return read_named_run(client, model, point, run, hours)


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
def test_incomplete_run_is_not_published_yet(absent: str) -> None:
    store = recorded_store()
    del store.objects[f"{ICON_FOLDER}/{absent}"]

    refusal = _refusal(store)

    assert (refusal.code, refusal.retryable) == ("provider_run_unavailable", False)


def test_hours_past_the_hourly_steps_are_not_published() -> None:
    assert _refusal(recorded_store(), hours=90).code == "provider_run_unavailable"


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

    with httpx.Client(transport=httpx.MockTransport(store)) as client:
        cell = SMALL_GRID.cell(StoreObjects(client), "heights.om", site)

    assert (cell.row, cell.column) == (row, column)
    assert float(cell.latitude) == 39 + row * 0.25
    assert float(cell.longitude) == -180 + column * 0.25
    assert cell.height_m == pytest.approx(height, nan_ok=True)


def test_nearest_triangle_is_kept_when_no_neighbour_has_the_height() -> None:
    grid = NativeGrid(GRID_FILE, 2_949_120, 1111)
    site = Site(np.float32(36.8), np.float32(30.4), np.float32(6000))

    with httpx.Client(transport=httpx.MockTransport(recorded_store())) as client:
        cell = grid.cell(StoreObjects(client), "data/dwd_icon_global_native/static/HSURF.om", site)

    distance = np.hypot(float(cell.latitude) - 36.8, (float(cell.longitude) - 30.4) * 0.8)
    assert distance < 0.07


def test_point_without_a_cell_is_refused(tmp_path: Path) -> None:
    store = _heights(tmp_path, np.full((3, 3), np.nan))
    site = Site(np.float32(39.25), np.float32(-179.75), np.float32(300))

    with (
        httpx.Client(transport=httpx.MockTransport(store)) as client,
        pytest.raises(OpenMeteoError, match="invalid_provider_schema"),
    ):
        SMALL_GRID.cell(StoreObjects(client), "heights.om", site)


def test_oversized_pieces_are_refused(tmp_path: Path) -> None:
    store = _heights(tmp_path, np.zeros((400, 400)))

    with httpx.Client(transport=httpx.MockTransport(store)) as client:
        with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
            StoredArray(StoreObjects(client), "heights.om")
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
