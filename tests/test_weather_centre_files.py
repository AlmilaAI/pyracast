import json
import logging
import math
import resource
import runpy
import sys
import traceback
from base64 import b64decode
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import StringIO
from threading import Barrier, Event
from time import monotonic, sleep
from typing import Any, cast
from urllib.parse import quote

import httpx
import numpy as np
import numpy.typing as npt
import pytest

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.cells import Site
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.openmeteo.public_store.objects import Limits, StoredArray, StoreObjects, store_client
from pyracast.weather_centres.reading import (
    child,
    cloud_layers,
    ensemble,
    met_office,
    order,
    roads,
)
from pyracast.weather_centres.reading.child import ReadRun, read_apart
from pyracast.weather_centres.reading.content import Content, axis
from pyracast.weather_centres.reading.light import RefusedLightError, screen
from pyracast.weather_centres.runs import (
    ROADS,
    Road,
    Run,
    Source,
    cloud_run,
    ensemble_run,
    evening_run,
    last_look,
    morning_run,
)
from pyracast.weather_centres.values import MISSING_LIGHT, ValuesError, digest, packed, unpacked
from tests.support import weather_centres as recorded
from tests.support.public_store import damaged, part_of, whole
from tests.support.weather_centres import (
    CLOUD_POINTS,
    CLOUD_RUN,
    EARLIER_CLOCK_RUN,
    ENSEMBLE_RUN,
    ICON,
    ICON_POINTS,
    MET_OFFICE_RUN,
    CentreStores,
)

ICON_RUN = Run(Source.ICON, datetime.fromisoformat(ICON["runs"][0]["run"]).replace(tzinfo=UTC))
UNREADABLE = "invalid_provider_schema"
FAILED = "provider_request_failed"
LAST_MET_OFFICE = "PT0029H00M-radiation_flux_in_shortwave_direct_downward_at_surface.nc"


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[CentreStores]:
    stores = CentreStores()
    with recorded.opened(stores, monkeypatch):
        yield stores


def _read(
    run: Run, road: Road | None = None, points: Sequence[tuple[float, float]] = ()
) -> Content:
    return roads.read_run(run, road or ROADS[run.source][0], points, seconds=20)[0]


def _failure(run: Run, road: Road | None = None) -> str:
    with pytest.raises(OpenMeteoError) as caught:
        _read(run, road, CLOUD_POINTS)
    return caught.value.code


def test_runs_belong_to_the_day_after_their_morning() -> None:
    day = datetime(2026, 12, 25, tzinfo=UTC).date()

    runs = [ensemble_run(day), evening_run(day), morning_run(day), cloud_run(day)]

    assert [run.day for run in runs] == [day] * 4
    assert [f"{run.starts_at:%d %H}" for run in runs] == ["23 18", "23 18", "24 00", "23 12"]
    assert [Run.of_job(run.job) for run in runs] == runs
    assert max(run.job for run in runs) < 2**31


@pytest.mark.parametrize("road", ROADS[Source.ENSEMBLE])
def test_ensemble_gives_the_light_of_each_member(stores: CentreStores, road: Road) -> None:
    content = _read(ENSEMBLE_RUN, road)

    # An independent reading of the same files, at 38.75 N 30 E and 37.25 N 36.75 E.
    assert content.values.shape == (2, 2, 25, 77)
    assert content.values[:, :, 13, 16] == pytest.approx(
        np.array([[230.625, 218.5], [376.25, 364.0]]), abs=0.13
    )
    assert content.values[:, :, 19, 43] == pytest.approx(
        np.array([[388.25, 388.25], [461.25, 473.25]]), abs=0.13
    )
    assert content.layout["block_ends_utc"] == [9, 12]
    assert content.published_at is not None
    assert content.published_at < last_look(ENSEMBLE_RUN.day)


@pytest.mark.parametrize("road", ROADS[Source.MET_OFFICE])
def test_met_office_gives_total_and_direct_light(stores: CentreStores, road: Road) -> None:
    content = _read(MET_OFFICE_RUN, road)

    # An independent reading of the same files, the mean of 25 cells around 38.37 N 43.22 E.
    assert content.values.shape == (2, 1, 69, 141)
    assert content.values[:, 0, 25:30, 123:128].mean(axis=(1, 2)) == pytest.approx(
        [62.125, 31.4325], abs=1e-4
    )
    assert content.layout["light_is"] == "at_the_stamp"


def test_met_office_files_of_the_earlier_clock_say_so(stores: CentreStores) -> None:
    layout = _read(EARLIER_CLOCK_RUN).layout

    assert (layout["light_is"], layout["model_version"]) == (
        "mean_of_the_hour_from_the_stamp",
        "13.1",
    )


@pytest.mark.parametrize(
    ("starts_at", "light_is"),
    [
        (datetime(2026, 1, 21, 6, tzinfo=UTC), "mean_of_the_hour_from_the_stamp"),
        (datetime(2026, 1, 21, 12, tzinfo=UTC), "at_the_stamp"),
    ],
)
def test_clock_of_the_met_office_changed_with_one_run(
    starts_at: datetime, light_is: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded.hold_few_hours(monkeypatch)
    box = np.zeros((69, 141), dtype=np.float32)
    monkeypatch.setattr(met_office, "_field", lambda *_: (box, "13"))
    objects = type("Objects", (), {"newest_change": None})()

    content = met_office.read_met_office(objects, Run(Source.MET_OFFICE, starts_at), "folder")

    assert content.layout["light_is"] == light_is


def test_cloud_layers_equal_the_answers_of_the_service(stores: CentreStores) -> None:
    content = _read(CLOUD_RUN, points=CLOUD_POINTS)

    # Recorded from the service for the same run and points.
    assert content.layout["cells"] == [[38.7698, 29.9591, 1321.0], [37.2232, 36.596, 1020.0]]
    assert np.rint(content.values[0, 1, 7:17]).tolist() == [1, 32, 34, 4, 27, 41, 41, 26, 2, 0]
    assert np.rint(content.values[1, 2, 6:10]).tolist() == [3, 20, 20, 2]


@pytest.mark.parametrize("run", [ENSEMBLE_RUN, MET_OFFICE_RUN, CLOUD_RUN])
def test_run_that_is_not_there_yet_is_not_ready(stores: CentreStores, run: Run) -> None:
    stores.lose("48h-enfo-ef.index")
    later = Run(run.source, run.starts_at + timedelta(days=1))

    assert _failure(later) == NOT_READY


def _index_without_a_member(stores: CentreStores) -> None:
    stores.rewrite("39h-enfo-ef.index", b'"number": "2"', b'"number": "3"')


def _index_that_is_no_index(stores: CentreStores) -> None:
    stores.change("39h-enfo-ef.index", **_whole(b'{"param": "ssrd"\n'))


def _short_index(stores: CentreStores) -> None:
    stores.change("39h-enfo-ef.index", size=5_000_000)


def _short_messages(stores: CentreStores) -> None:
    stores.change("39h-enfo-ef.grib2", size=5_000)


def _messages_of_another_step(stores: CentreStores) -> None:
    for road in (
        "ai4edataeuwest.blob.core.windows.net",
        "storage.googleapis.com",
        "ecmwf-forecasts",
    ):
        first, second = (
            next(key for key in stores.named(f"{step}h-enfo-ef.{ending}") if road in key)
            for step, ending in ((36, "index"), (39, "index"))
        )
        stores.objects[second] = stores.objects[first]
        stores.objects[second.replace(".index", ".grib2")] = stores.objects[
            first.replace(".index", ".grib2")
        ]


def _message_without_its_end(stores: CentreStores) -> None:
    stores.rewrite("39h-enfo-ef.grib2", b"7777", b"0000")


def _message_with_another_packing(stores: CentreStores) -> None:
    # Section 5 names the packing: 42 is the one the files use.
    stores.rewrite("39h-enfo-ef.grib2", b"\x00\x0f\xd7\xa0\x00\x2a", b"\x00\x0f\xd7\xa0\x7f\x2a")


def _whole(body: bytes) -> dict[str, object]:
    held = whole(body)
    return {"size": held.size, "pieces": held.pieces}


@pytest.mark.parametrize(
    "spoil",
    [
        _index_without_a_member,
        _index_that_is_no_index,
        _short_index,
        _short_messages,
        _messages_of_another_step,
        _message_without_its_end,
        _message_with_another_packing,
    ],
)
def test_spoilt_ensemble_gives_no_values(
    stores: CentreStores, spoil: Callable[[CentreStores], None]
) -> None:
    before = dict(stores.objects)
    spoil(stores)
    assert stores.objects != before

    assert _failure(ENSEMBLE_RUN) == UNREADABLE


def _file_of_another_hour(stores: CentreStores) -> None:
    earlier = next(stores.objects[key] for key in stores.named(".nc") if "20260120T1800Z" in key)
    for key in stores.named(LAST_MET_OFFICE):
        stores.objects[key] = earlier


def _file_of_another_field(stores: CentreStores) -> None:
    for key in stores.named(LAST_MET_OFFICE):
        stores.objects[key.replace("_direct_", "_total_")] = stores.objects[key]


def _damaged_file(stores: CentreStores) -> None:
    stores.change(LAST_MET_OFFICE, **_whole(bytes(20_000)))


def _short_file(stores: CentreStores) -> None:
    stores.change(LAST_MET_OFFICE, size=20_000)


def _damaged_values(stores: CentreStores) -> None:
    for key in stores.named(LAST_MET_OFFICE):
        at, piece = max(stores.objects[key].pieces, key=lambda held: len(held[1]))
        for offset in range(100, 140):
            stores.objects[key] = damaged(stores.objects[key], at + len(piece) // 4 + offset, 255)


@pytest.mark.parametrize(
    "spoil",
    [_file_of_another_hour, _file_of_another_field, _damaged_file, _short_file, _damaged_values],
)
def test_spoilt_met_office_file_gives_no_values(
    stores: CentreStores, spoil: Callable[[CentreStores], None]
) -> None:
    spoil(stores)

    assert _failure(MET_OFFICE_RUN) == UNREADABLE


def test_met_office_file_on_another_grid_gives_no_values(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(met_office, "_FIRST_LATITUDE", -89.9)

    assert _failure(MET_OFFICE_RUN) == UNREADABLE


@pytest.mark.parametrize(
    ("ending", "old", "new"),
    [("meta.json", b"2026-12-19T12:00", b"2026-12-19T06:00"), ("cloud_cover_low.om", b"", b"")],
)
def test_clouds_of_another_run_give_no_values(
    stores: CentreStores, ending: str, old: bytes, new: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    if old:
        stores.rewrite(ending, old, new)
    else:
        monkeypatch.setattr(StoredArray, "reference_time", lambda _: 0)

    assert _failure(CLOUD_RUN) == UNREADABLE


def test_clouds_beyond_the_whole_sky_give_no_values(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = StoredArray.read
    monkeypatch.setattr(StoredArray, "read", lambda *order: read(*order) + np.float32(200))

    assert _failure(CLOUD_RUN) == UNREADABLE


def test_public_clouds_keep_good_points_beside_out_of_range_points(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = StoredArray.read

    def offset(array: StoredArray, *args: Any) -> Any:
        values = read(array, *args)
        if args[1] == cell:
            return values + 200
        return values

    original = _read(CLOUD_RUN, points=CLOUD_POINTS)
    cell: int | None = None
    lookup = cloud_layers._cell

    def remember(*args: Any) -> Any:
        nonlocal cell
        selected = lookup(*args)
        if args[1].latitude == CLOUD_POINTS[0][0]:
            cell = selected[0]
        return selected

    monkeypatch.setattr(cloud_layers, "_cell", remember)
    monkeypatch.setattr(StoredArray, "read", offset)
    held = _read(CLOUD_RUN, points=CLOUD_POINTS)
    assert held.layout["points"] == list(cast(Sequence[object], original.layout["points"]))[1:]
    np.testing.assert_array_equal(held.values, original.values[1:])


def test_run_with_impossible_light_gives_no_values(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("pyracast.weather_centres.reading.light.MOST_LIGHT", 0)
    assert _failure(ENSEMBLE_RUN) == UNREADABLE


def _one_cell(monkeypatch: pytest.MonkeyPatch, light: float) -> None:
    read = met_office._field

    def with_the_cell(*asked: Any) -> tuple[npt.NDArray[np.float32], str]:
        box, version = read(*asked)
        box[0, 0] = light
        return box, version

    monkeypatch.setattr(met_office, "_field", with_the_cell)


def test_light_just_below_zero_is_kept_as_none(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = _read(MET_OFFICE_RUN).values.copy()
    expected[:, :, 0, 0] = 0
    _one_cell(monkeypatch, -1)

    answer = order.answered(_order(MET_OFFICE_RUN, wait=False))

    held = unpacked(b64decode(str(answer["content"])), expected.shape, 16)
    assert held.tolist() == expected.tolist()


@pytest.mark.parametrize("light", [-1.1, -9999, np.nan])
def test_impossible_light_in_one_cell_leaves_the_other_cells(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch, light: float
) -> None:
    _one_cell(monkeypatch, light)

    held = _read(MET_OFFICE_RUN)
    assert held.layout["refused_light"] == (1, "light_range")
    assert (held.values[:, :, 0, 0] == MISSING_LIGHT).all()
    assert (held.values[:, :, 1:, :] != MISSING_LIGHT).all()


@pytest.mark.parametrize("whole", [False, True])
def test_the_public_child_reports_one_refusal_without_coordinates(
    stores: CentreStores,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
    whole: bool,
) -> None:
    monkeypatch.setattr(child, "answer_apart", lambda _, request, __: order.answered(dict(request)))
    if whole:
        monkeypatch.setattr("pyracast.weather_centres.reading.light.MOST_LIGHT", 0)
        with pytest.raises(OpenMeteoError, match=UNREADABLE):
            read_apart(ENSEMBLE_RUN, Road.GOOGLE, [], seconds=25)
        assert "points=1925 reason=light_range" in pyracast_logs.text
    else:
        _one_cell(monkeypatch, -2)
        answer = read_apart(MET_OFFICE_RUN, Road.AWS, [], seconds=25)
        assert "refused_light" not in answer.layout
        assert "points=1 reason=light_range" in pyracast_logs.text
    assert pyracast_logs.text.count("weather_refused") == 1
    assert "38.75" not in pyracast_logs.text


def test_a_rounded_ensemble_member_does_not_make_a_rainy_block_a_gap() -> None:
    run = ensemble_run(datetime(2026, 1, 15, tzinfo=UTC).date())
    light = np.full((3, 50, 1, 1), 12.0)
    light[1, 0] = 0
    content = Content(
        light,
        {
            "block_ends_utc": [9, 12, 15],
            "latitudes": axis(38.5, -0.25, 1),
            "longitudes": axis(35.0, 0.25, 1),
        },
        run.starts_at,
    )
    np.testing.assert_array_equal(screen(run, content).values, light)

    gap = light.copy()
    gap[1] = 0
    with pytest.raises(RefusedLightError) as caught:
        screen(run, replace(content, values=gap))
    assert caught.value.summary == (1, "daylight_zero")

    bright = light.copy()
    bright[1, 0] = 1500
    with pytest.raises(RefusedLightError) as caught:
        screen(run, replace(content, values=bright))
    assert caught.value.summary == (1, "above_atmosphere")


def test_fall_of_an_ensemble_sum_by_one_packing_step_is_no_light(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    def dark(_body: bytes, run: Run, step: int, _member: int) -> npt.NDArray[np.float64]:
        return np.full((25, 77), 5e6 - 2**17 * (step == run.hours_to(12)))

    monkeypatch.setattr(ensemble, "_light", dark)

    address = roads.ADDRESSES[Source.ENSEMBLE, Road.GOOGLE]
    with store_client(address, None) as client:
        raw = ensemble.read_ensemble(StoreObjects(client), ENSEMBLE_RUN)
    assert not raw.values.any()
    assert _failure(ENSEMBLE_RUN) == UNREADABLE


@pytest.mark.parametrize("ending", ["", "total_downward_at_surface.nc"])
def test_run_with_a_file_of_unknown_age_gives_no_values(stores: CentreStores, ending: str) -> None:
    stores.change(ending, changed="")

    assert _failure(MET_OFFICE_RUN) == UNREADABLE


@pytest.mark.parametrize(("start", "end"), [(0, 99), (16, 16_399), (0, 16_384)])
def test_other_first_bytes_than_asked_for_are_refused(start: int, end: int) -> None:
    def displaced(request: httpx.Request) -> httpx.Response:
        request.headers["Range"] = f"bytes={start}-{end}"
        return part_of(whole(bytes(20_000)), request)

    with (
        httpx.Client(
            transport=httpx.MockTransport(displaced), base_url="https://store.test"
        ) as client,
        pytest.raises(OpenMeteoError, match=UNREADABLE),
    ):
        StoreObjects(client).opened("light.nc", 16_384)


def test_object_smaller_than_its_first_part_is_opened() -> None:
    with httpx.Client(
        transport=httpx.MockTransport(lambda request: part_of(whole(bytes(200)), request)),
        base_url="https://store.test",
    ) as client:
        assert StoreObjects(client).opened("light.nc", 16_384) == (200, bytes(200))


def test_file_that_changes_between_parts_asked_for_side_by_side_gives_no_values() -> None:
    both_asked = Barrier(2)

    def replaced(request: httpx.Request) -> httpx.Response:
        place = both_asked.wait(10)
        return part_of(replace(whole(bytes(200)), etag=f'"{place}"'), request)

    with httpx.Client(
        transport=httpx.MockTransport(replaced), base_url="https://store.test"
    ) as client:
        objects = StoreObjects(client)
        with ThreadPoolExecutor(2) as pool:
            parts = [pool.submit(objects.part, "messages", at, 100) for at in (0, 100)]

    errors = [part.exception() for part in parts]
    assert sorted(str(error) for error in errors) == ["None", UNREADABLE]


@pytest.mark.parametrize("run", [ENSEMBLE_RUN, MET_OFFICE_RUN])
def test_run_that_came_after_the_last_look_says_when(stores: CentreStores, run: Run) -> None:
    published = last_look(run.day) + timedelta(minutes=10)
    stores.publish(published)

    assert _read(run).published_at == published


def test_unfinished_run_of_the_met_office_costs_one_question(stores: CentreStores) -> None:
    (last,) = (key for key in stores.named(LAST_MET_OFFICE) if "amazonaws" in key)
    stores.lose(LAST_MET_OFFICE)

    assert _failure(MET_OFFICE_RUN) == NOT_READY

    assert [request.url.path for request in stores.requests] == [f"/{last}"]


def test_busy_store_is_asked_again_and_a_refusal_ends_the_road(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(roads, "_BUSY_PAUSE_SECONDS", 0)
    stores.busy = 5
    assert _read(ENSEMBLE_RUN).values.shape == (2, 2, 25, 77)

    stores.down = {
        "ai4edataeuwest.blob.core.windows.net",
        "storage.googleapis.com",
        "planetarycomputer.microsoft.com",
    }
    assert _failure(ENSEMBLE_RUN, Road.AZURE) == FAILED
    assert _failure(ENSEMBLE_RUN, Road.GOOGLE) == FAILED
    assert _failure(MET_OFFICE_RUN, Road.AZURE) == FAILED


def test_road_that_ends_in_the_middle_of_a_file_is_no_damaged_file(stores: CentreStores) -> None:
    stores.most_requests = 3

    assert _failure(MET_OFFICE_RUN) == FAILED


@pytest.mark.parametrize(
    ("run", "points"), [(CLOUD_RUN, CLOUD_POINTS), (ICON_RUN, ICON_POINTS)], ids=["clouds", "icon"]
)
def test_more_points_in_the_same_places_send_no_more_requests(
    stores: CentreStores, run: Run, points: Sequence[tuple[float, float]]
) -> None:
    alone = _read(run, points=points).values.tolist()
    asked = len(stores.requests)

    together = _read(run, points=[*points] * 5).values.tolist()

    assert together == alone * 5
    assert len(stores.requests) == 2 * asked


@pytest.mark.parametrize(
    ("heights", "expected"),
    [([1000.0] * 9, 0), ([1500.0, 1050.0, *[-999.0] * 7], 1), ([9000.0] * 9, 0)],
    ids=["near-enough", "nearer-height", "no-cell-near-the-height"],
)
def test_cloud_cell_is_the_nearest_unless_another_fits_the_height(
    heights: list[float], expected: int
) -> None:
    site = Site(np.float32(38.81), np.float32(29.94), np.float32(1000))
    near = sorted(cloud_layers._around(site), key=lambda cell: cell[3])
    by_number = {cell[0]: height for cell, height in zip(near, heights, strict=True)}

    class Heights:
        def read(self, _: slice, cells: slice) -> npt.NDArray[np.float64]:
            return np.array([by_number[cells.start]])

    assert cloud_layers._cell(cast(StoredArray, Heights()), site) == (
        *near[expected][:3],
        heights[expected],
    )


def _apart(run: Run, *, seconds: float = 30) -> ReadRun:
    return read_apart(run, ROADS[run.source][0], [], seconds=seconds)


def test_process_of_its_own_gives_the_same_values(stores: CentreStores) -> None:
    expected = _read(MET_OFFICE_RUN)

    answer = _apart(MET_OFFICE_RUN)

    held = unpacked(answer.content, answer.layout["shape"], answer.layout["per_unit"])
    assert held.tolist() == expected.values.tolist()
    assert answer.published_at == expected.published_at
    assert answer.downloaded_bytes > 100_000


def test_store_that_hangs_is_left_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    enough = Event()

    class Hanging(CentreStores):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            enough.wait(30)
            return httpx.Response(503)

    started = monotonic()
    with recorded.opened(Hanging(), monkeypatch):
        try:
            with pytest.raises(OpenMeteoError, match=FAILED):
                _apart(MET_OFFICE_RUN, seconds=6)
        finally:
            enough.set()

    assert monotonic() - started < 15


def _order(run: Run, *, wait: bool, seconds: float = 20) -> dict[str, object]:
    return {
        "job": run.job,
        "road": ROADS[run.source][0].value,
        "points": [],
        "seconds": seconds,
        "wait": wait,
    }


def test_awaited_run_is_read_as_soon_as_it_is_there(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = dict(stores.objects)
    stores.lose(LAST_MET_OFFICE)
    pauses: list[float] = []

    def arrive(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 2:
            stores.objects = held

    monkeypatch.setattr(order, "sleep", arrive)

    assert "content" in order.answered(_order(MET_OFFICE_RUN, wait=True))
    assert len(pauses) == 2


def test_run_that_does_not_come_is_given_up(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    stores.lose(LAST_MET_OFFICE)
    monkeypatch.setattr(order, "sleep", pytest.fail)

    assert order.answered(_order(MET_OFFICE_RUN, wait=False)) == {"failure": NOT_READY}
    assert order.answered(_order(MET_OFFICE_RUN, wait=True, seconds=2)) == {"failure": NOT_READY}


def test_reader_steps_back_and_limits_itself_before_the_first_byte(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limits: dict[int, tuple[int, int]] = {}
    niceness: list[int] = []
    monkeypatch.setattr(resource, "setrlimit", lambda kind, limit: limits.update({kind: limit}))
    monkeypatch.setattr("os.nice", niceness.append)
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(_order(MET_OFFICE_RUN, wait=False))))

    runpy.run_module(child.__package__, run_name="__main__")

    assert "content" in json.loads(capsys.readouterr().out)
    assert niceness == [19]
    assert set(limits) == {resource.RLIMIT_AS, resource.RLIMIT_CPU, resource.RLIMIT_CORE}


def test_values_come_back_as_they_were_packed() -> None:
    values = np.array([[0, 0.0625], [812.5, 4095.9375]])

    content = packed(values, 16)

    assert unpacked(content, (2, 2), 16).tolist() == values.tolist()
    assert digest(content) != digest(packed(values + 1, 1))
    for wrong in (np.array([-1.0]), np.array([4096.0]), np.array([np.nan])):
        with pytest.raises(ValuesError):
            packed(wrong, 16)
    for spoilt, shape in ((content, (3, 2)), (content[:-6], (2, 2)), (b"no values", (1,))):
        with pytest.raises(ValuesError):
            unpacked(spoilt, shape, 16)


def _token_requests(stores: CentreStores) -> list[httpx.Request]:
    return [
        request
        for request in stores.requests
        if request.url.path.startswith("/planetarycomputer.microsoft.com/")
    ]


def _blob_requests(stores: CentreStores, host: str) -> list[httpx.Request]:
    return [request for request in stores.requests if request.url.path.startswith(f"/{host}/")]


def test_ensemble_gives_one_digest_across_all_three_roads(stores: CentreStores) -> None:
    digests = {
        road: digest(packed(_read(ENSEMBLE_RUN, road).values, 16))
        for road in ROADS[Source.ENSEMBLE]
    }

    assert list(digests) == [Road.AZURE, Road.GOOGLE, Road.AWS]
    assert len(set(digests.values())) == 1


def test_azure_token_is_fetched_when_needed_cached_and_renewed_before_expiry(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 19, 0, tzinfo=UTC)
    monkeypatch.setattr(roads, "_now", lambda: now)

    _read(ENSEMBLE_RUN, Road.GOOGLE)
    _read(ENSEMBLE_RUN, Road.AWS)
    assert _token_requests(stores) == []

    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 1
    assert _token_requests(stores)[0].url.path.endswith("/ai4edataeuwest/ecmwf")

    # Met Office uses its own container token and never reuses the ensemble token.
    _read(MET_OFFICE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 2
    assert _token_requests(stores)[1].url.path.endswith("/ukmoeuwest/deterministic")

    # Within its lifetime, the cached ensemble token is reused without another token request.
    now += timedelta(minutes=30)
    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 2

    # Entering the renewal margin renews the token before it expires.
    now += timedelta(minutes=25)
    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 3

    # A cached token revoked early is renewed once and succeeds.
    stores.revoke_tokens("ai4edataeuwest.blob.core.windows.net")
    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 4


def test_short_lived_azure_token_is_reused_and_renewed_before_expiry(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 19, 0, tzinfo=UTC)
    monkeypatch.setattr(roads, "_now", lambda: now)
    stores.token_lifetime = timedelta(minutes=2)

    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 1

    now += timedelta(seconds=30)
    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 1

    now += timedelta(seconds=35)
    _read(ENSEMBLE_RUN, Road.AZURE)
    assert len(_token_requests(stores)) == 2


def test_freshly_fetched_token_refused_by_azure_ends_the_road_at_once(
    stores: CentreStores,
) -> None:
    def already_revoked(host: str) -> httpx.Response:
        response = stores._issue_token(host)
        stores.revoke_tokens(host)
        return response

    stores.token_answer = already_revoked

    assert _failure(ENSEMBLE_RUN, Road.AZURE) == FAILED
    assert len(_token_requests(stores)) == 1
    assert len(_blob_requests(stores, "ai4edataeuwest.blob.core.windows.net")) == 1


@pytest.mark.parametrize(
    "case",
    [
        "status_503",
        "redirect",
        "not_json",
        "not_dict",
        "missing_token",
        "fragment",
        "control_char",
        "missing_sig",
        "missing_expiry",
        "naive_expiry",
        "bad_expiry",
        "bad_se",
        "ended_expiry",
        "ended_se",
        "too_large",
    ],
)
def test_bad_or_ended_azure_token_answers_fail_without_calling_the_blob_store(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    now = datetime(2026, 12, 27, 19, 0, tzinfo=UTC)
    monkeypatch.setattr(roads, "_now", lambda: now)
    future = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def respond(_host: str) -> httpx.Response:
        match case:
            case "status_503":
                return httpx.Response(503)
            case "redirect":
                return httpx.Response(302, headers={"Location": "https://evil.example/token"})
            case "not_json":
                return httpx.Response(200, content=b"<html>")
            case "not_dict":
                return httpx.Response(200, json=["not-a-dict"])
            case "missing_token":
                return httpx.Response(200, json={"msft:expiry": future})
            case "fragment":
                return httpx.Response(200, json={"token": "sig=ok#frag", "msft:expiry": future})
            case "control_char":
                return httpx.Response(200, json={"token": "sig=ok\r\n", "msft:expiry": future})
            case "missing_sig":
                return httpx.Response(200, json={"token": "sv=2021-06-08", "msft:expiry": future})
            case "missing_expiry":
                return httpx.Response(200, json={"token": "sv=2021-06-08&sig=ok"})
            case "naive_expiry":
                return httpx.Response(
                    200,
                    json={"token": "sv=2021-06-08&sig=ok", "msft:expiry": "2026-12-27T20:00:00"},
                )
            case "bad_expiry":
                return httpx.Response(
                    200, json={"token": "sv=2021-06-08&sig=ok", "msft:expiry": "tomorrow"}
                )
            case "bad_se":
                return httpx.Response(
                    200, json={"token": "se=tomorrow&sig=ok", "msft:expiry": future}
                )
            case "ended_expiry":
                return httpx.Response(200, json={"token": "sig=ok", "msft:expiry": past})
            case "ended_se":
                return httpx.Response(
                    200,
                    json={
                        "token": f"se={quote(past, safe='')}&sig=ok",
                        "msft:expiry": future,
                    },
                )
            case "too_large":
                return httpx.Response(200, content=b"{" + b" " * (20 * 1024) + b"}")
            case _:
                raise AssertionError(case)

    stores.token_answer = respond

    with pytest.raises(OpenMeteoError) as caught:
        roads.read_run(ENSEMBLE_RUN, Road.AZURE, [], seconds=20)
    assert caught.value.code == FAILED
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert len(_token_requests(stores)) == 1
    assert _blob_requests(stores, "ai4edataeuwest.blob.core.windows.net") == []


def test_exhausted_budget_fetches_no_azure_token(stores: CentreStores) -> None:
    with pytest.raises(OpenMeteoError, match=FAILED) as caught:
        roads.read_run(ENSEMBLE_RUN, Road.AZURE, [], seconds=0)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    with pytest.raises(OpenMeteoError, match=FAILED) as direct:
        roads._fetch_token(roads.TOKEN_ADDRESSES[Source.ENSEMBLE, Road.AZURE], 0)
    assert direct.value.__cause__ is None
    assert direct.value.__context__ is None
    assert _token_requests(stores) == []


def test_refused_403_does_not_evict_a_newer_token_from_cache(
    stores: CentreStores,
) -> None:
    address = roads.TOKEN_ADDRESSES[Source.ENSEMBLE, Road.AZURE]
    auth = roads._SasTokenAuth(address, monotonic() + 20)
    request = httpx.Request("GET", f"{roads.ADDRESSES[Source.ENSEMBLE, Road.AZURE]}/index")
    flow = auth.sync_auth_flow(request)
    next(flow)
    first = roads._tokens[address]
    # Another thread replaces the cached token before this 403 completes.
    newer = replace(first, expires_at=first.expires_at + timedelta(minutes=10))
    roads._tokens[address] = newer
    assert auth.renew_after_forbidden() is False
    assert roads._tokens[address] is newer


def test_slow_token_headers_count_against_the_token_budget(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    def slow_token(host: str) -> httpx.Response:
        sleep(0.15)
        return stores._issue_token(host)

    stores.token_answer = slow_token
    monkeypatch.setattr(roads, "_TOKEN_SECONDS", 0.1)

    with pytest.raises(OpenMeteoError, match=FAILED):
        roads._fetch_token(roads.TOKEN_ADDRESSES[Source.ENSEMBLE, Road.AZURE], 20)


def test_cached_token_403_respects_request_limit_and_does_not_drain_body(
    stores: CentreStores,
) -> None:
    # Prime the cache with one valid token, then revoke it on the server.
    _read(ENSEMBLE_RUN, Road.AZURE)
    stores.revoke_tokens("ai4edataeuwest.blob.core.windows.net")
    token_address = roads.TOKEN_ADDRESSES[Source.ENSEMBLE, Road.AZURE]
    drained = 0
    gets = 0

    class TrackedRefusal(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            nonlocal drained
            drained += 5120
            yield b"x" * 5120

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal gets
        gets += 1
        if gets == 1:
            return httpx.Response(403, stream=TrackedRefusal())
        return part_of(whole(b"ok"), request)

    # With a 1-GET limit, the cached-token 403 must not spend a second GET or drain the 403 body.
    auth = roads._SasTokenAuth(token_address, monotonic() + 20)
    with (
        httpx.Client(
            base_url="https://ai4edataeuwest.blob.core.windows.net/ecmwf",
            auth=auth,
            transport=httpx.MockTransport(handle),
        ) as client,
        pytest.raises(OpenMeteoError, match=FAILED),
    ):
        StoreObjects(
            client,
            Limits(
                requests=1,
                bytes=1024,
                part_bytes=1024,
                seconds=20,
                renew_auth=auth.renew_after_forbidden,
            ),
        ).whole("item", 1024)
    assert (gets, drained) == (1, 0)

    # With a 2-GET limit, renewal goes through the counted path and still drains 0 refusal bytes.
    _read(ENSEMBLE_RUN, Road.AZURE)
    stores.revoke_tokens("ai4edataeuwest.blob.core.windows.net")
    gets = 0
    auth2 = roads._SasTokenAuth(token_address, monotonic() + 20)
    with httpx.Client(
        base_url="https://ai4edataeuwest.blob.core.windows.net/ecmwf",
        auth=auth2,
        transport=httpx.MockTransport(handle),
    ) as client:
        body = StoreObjects(
            client,
            Limits(
                requests=2,
                bytes=1024,
                part_bytes=1024,
                seconds=20,
                renew_auth=auth2.renew_after_forbidden,
            ),
        ).whole("item", 1024)
    assert (body, gets, drained) == (b"ok", 2, 0)


def test_persistent_azure_503_stops_at_its_part_limit(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(roads, "_BUSY_PAUSE_SECONDS", 0.01)
    monkeypatch.setattr(roads, "_ENSEMBLE_AZURE_PART_SECONDS", 0.05)
    stores.status_by_host["ai4edataeuwest.blob.core.windows.net"] = 503

    started = monotonic()
    assert _failure(ENSEMBLE_RUN, Road.AZURE) == FAILED
    assert monotonic() - started < 2.0


def test_met_office_azure_keeps_its_unbounded_part_retry_budget(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert roads._limits_for(MET_OFFICE_RUN, Road.AZURE, 20).part_seconds == math.inf
    monkeypatch.setattr(roads, "_BUSY_PAUSE_SECONDS", 0.02)
    monkeypatch.setattr(roads, "_ENSEMBLE_AZURE_PART_SECONDS", 0.01)
    stores.busy = 3

    assert _read(MET_OFFICE_RUN, Road.AZURE).values.shape == (2, 1, 69, 141)


def test_rejected_token_never_appears_in_traceback_locals(
    stores: CentreStores, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 19, 0, tzinfo=UTC)
    monkeypatch.setattr(roads, "_now", lambda: now)
    past = (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    marker = "expired-signature-xyz"
    stores.token_answer = lambda _host: httpx.Response(
        200,
        json={"token": f"sv=2021-06-08&sig={marker}", "msft:expiry": past},
    )

    with pytest.raises(OpenMeteoError, match=FAILED) as caught:
        roads.read_run(ENSEMBLE_RUN, Road.AZURE, [], seconds=20)
    frames = traceback.TracebackException.from_exception(caught.value, capture_locals=True).stack[
        1:
    ]
    assert frames
    rendered = "\n".join(repr(frame.locals) for frame in frames)
    assert marker not in rendered
    assert "sv=2021-06-08" not in rendered


def test_azure_token_never_reaches_logs_errors_or_traces(
    stores: CentreStores,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("pyracast", "httpx", "httpcore", *roads._WIRE_LOGGERS):
        caplog.set_level(logging.DEBUG, logger=name)

    _read(ENSEMBLE_RUN, Road.AZURE)
    cached = next(iter(roads._tokens.values()))
    secrets = tuple(cached.secrets)
    assert secrets
    assert all(secret not in repr(cached) for secret in secrets)

    # Simulate an httpcore header trace echoing the raw signature.
    sig = cached.params["sig"]
    logging.getLogger("httpcore.http11").debug("header=%r", [(b"x-echo", sig.encode())])

    # Transport error carrying the signed request URL must detach __cause__ and __context__.
    def failing_client(
        address: str = "", auth: httpx.Auth | None = None, **kw: Any
    ) -> httpx.Client:
        def boom(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout(f"timeout for {request.url}", request=request)

        return httpx.Client(base_url=address, auth=auth, transport=httpx.MockTransport(boom))

    monkeypatch.setattr(roads, "store_client", failing_client)
    with pytest.raises(OpenMeteoError) as caught:
        roads.read_run(ENSEMBLE_RUN, Road.AZURE, [], seconds=20)

    error = caught.value
    assert error.code == FAILED
    assert error.__cause__ is None
    assert error.__context__ is None
    rendered_error = "".join(traceback.format_exception(error)) + repr(vars(error))
    for secret in secrets:
        assert secret not in rendered_error
        assert secret not in caplog.text
        for record in caplog.records:
            assert secret not in record.getMessage()
            assert secret not in repr(record.args)
    assert "sig=" not in caplog.text
    assert "?***" in caplog.text


def test_outgoing_weather_centre_addresses_stay_strict(
    stores: CentreStores,
) -> None:
    # A redirect on the blob endpoint is never followed.
    stores.status_by_host["ai4edataeuwest.blob.core.windows.net"] = 302
    assert _failure(ENSEMBLE_RUN, Road.AZURE) == FAILED
    assert len(_blob_requests(stores, "ai4edataeuwest.blob.core.windows.net")) == 1


def test_production_weather_centre_addresses_are_pinned_https_hosts() -> None:
    expected_hosts = {
        (Source.ENSEMBLE, Road.AZURE): "ai4edataeuwest.blob.core.windows.net",
        (Source.ENSEMBLE, Road.GOOGLE): "storage.googleapis.com",
        (Source.ENSEMBLE, Road.AWS): "ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
        (
            Source.MET_OFFICE,
            Road.AWS,
        ): "met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com",
        (Source.MET_OFFICE, Road.AZURE): "ukmoeuwest.blob.core.windows.net",
        (Source.CLOUD_LAYERS, Road.AWS): "openmeteo.s3.amazonaws.com",
        (Source.ICON, Road.DWD): "opendata.dwd.de",
        (Source.WEATHERNEXT, Road.GOOGLE): "wn.dynamical.org",
    }
    assert set(roads.ADDRESSES) == set(expected_hosts)
    for place, expected_host in expected_hosts.items():
        url = httpx.URL(roads.ADDRESSES[place])
        assert (url.scheme, url.host, url.query, url.fragment, url.userinfo) == (
            "https",
            expected_host,
            b"",
            "",
            b"",
        )
    assert set(roads.TOKEN_ADDRESSES) == {
        (Source.ENSEMBLE, Road.AZURE),
        (Source.MET_OFFICE, Road.AZURE),
    }
    for token_url in roads.TOKEN_ADDRESSES.values():
        url = httpx.URL(token_url)
        assert (url.scheme, url.host, url.query, url.fragment, url.userinfo) == (
            "https",
            "planetarycomputer.microsoft.com",
            b"",
            "",
            b"",
        )
