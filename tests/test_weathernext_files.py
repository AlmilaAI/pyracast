"""WeatherNext from the open copy of Google's files: the values of the paid service, or none."""

from collections.abc import Callable
from compression import zstd
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import httpx
import numpy as np
import pytest

from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.weather_centres.reading import order, roads, weathernext_files
from pyracast.weather_centres.reading.content import Content
from pyracast.weather_centres.reading.weathernext_files import BAD_INIT_TIME
from pyracast.weather_centres.runs import (
    WEATHERNEXT_LIVE_FROM,
    Road,
    bid_run,
    last_look,
    last_use,
    weathernext_arrival,
    weathernext_runs,
)
from pyracast.weather_centres.values import MISSING_LIGHT
from tests.support.public_store import StoredObject, whole
from tests.support.weathernext import LIGHT
from tests.support.weathernext_files import (
    NOTE,
    Cell,
    WeatherNextFiles,
    globe,
    init_time_note,
    root_note,
    serve,
)

RUN = bid_run(date(2026, 12, 26))
# Halfway between two cells, with the cell whose light the paid service gave on 25 December 2026.
TIES: dict[tuple[float, float], Cell] = {
    (38.27, 37.05): (1283, 371),
    (40.65, 28.95): (1306, 290),
    (37.55, 32.15): (1276, 322),
}
PLAIN = {(39.4, 33.8): (1294, 338)}
CELL = PLAIN[39.4, 33.8]
FAILED, UNREADABLE = "provider_request_failed", "invalid_provider_schema"


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(weathernext_files, "_now", lambda _: last_use(RUN) - timedelta(hours=1))


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> WeatherNextFiles:
    # Several parts of an object, as of the real ones.
    monkeypatch.setattr(weathernext_files, "PART_BYTES", 300)
    return serve(monkeypatch, WeatherNextFiles(RUN, {CELL: LIGHT}))


def _read(*points: tuple[float, float]) -> Content:
    content, _bytes = roads.read_run(RUN, Road.GOOGLE, points or tuple(PLAIN), seconds=60)
    return content


def _failure() -> str:
    with pytest.raises(OpenMeteoError) as caught:
        _read()
    return caught.value.code


def test_publication_is_the_latest_file_generation(files: WeatherNextFiles) -> None:
    newest = last_use(RUN) - timedelta(hours=2, microseconds=876)
    files.generations = dict.fromkeys(files.objects, int(newest.timestamp() * 1_000_000) - 999)
    files.generations[files.hour(13)] += 999
    meta = next(path for path in files.objects if path.endswith("/zarr.json"))
    files.generations[meta] = int(last_use(RUN).timestamp() * 1_000_000) + 1
    assert _read().published_at == newest


def test_a_late_box_is_refused_after_one_header_and_no_bulk_data(
    files: WeatherNextFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weathernext_files, "_now", lambda _: datetime(2026, 12, 27, tzinfo=UTC))
    files.generations[files.hour(1)] = int(
        datetime(2026, 12, 26, 1, tzinfo=UTC).timestamp() * 1_000_000
    )
    with pytest.raises(OpenMeteoError, match="weathernext_written_late"):
        roads.read_run(RUN, Road.GOOGLE, [], seconds=60)
    assert [(req.url.path.lstrip("/"), req.headers["Range"]) for req in files.requests] == [
        (files.hour(1), "bytes=0-63"),
    ]


@pytest.mark.parametrize(
    ("written", "kept"),
    [
        (datetime(2026, 8, 27, 9, 19, tzinfo=UTC), True),
        (datetime(2026, 8, 27, 23, 59, 59, tzinfo=UTC), True),
        (datetime(2026, 8, 28, 0, 0, 1, tzinfo=UTC), False),
    ],
)
def test_only_what_was_written_with_the_archive_is_read_after_its_day_began(
    monkeypatch: pytest.MonkeyPatch, written: datetime, kept: bool
) -> None:
    monkeypatch.setattr(weathernext_files, "PART_BYTES", 300)
    run = weathernext_runs(date(2026, 8, 28))[0]
    files = serve(monkeypatch, WeatherNextFiles(run, {CELL: LIGHT}))
    files.generations = dict.fromkeys(files.objects, int(written.timestamp() * 1_000_000))
    if kept:
        content, _bytes = roads.read_run(run, Road.GOOGLE, tuple(PLAIN), seconds=60)
        assert content.published_at == written
        assert content.values.tolist() == [list(LIGHT)]
    else:
        with pytest.raises(OpenMeteoError, match="weathernext_written_late"):
            roads.read_run(run, Road.GOOGLE, tuple(PLAIN), seconds=60)


def test_an_archived_run_counts_from_the_time_that_a_live_one_takes() -> None:
    run = weathernext_runs(date(2026, 8, 28))[0]
    usual = datetime(2026, 8, 27, 2, tzinfo=UTC)
    assert weathernext_arrival(run, datetime(2026, 8, 27, 20, 16, tzinfo=UTC)) == usual
    assert usual < last_look(run.day)
    early = usual - timedelta(minutes=1)
    assert weathernext_arrival(run, early) == early
    for live in (WEATHERNEXT_LIVE_FROM, WEATHERNEXT_LIVE_FROM + timedelta(days=90)):
        assert weathernext_arrival(run, live) == live


def test_every_point_has_the_cell_and_whole_watts_of_the_paid_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cells = {**TIES, **PLAIN}
    light = {
        cell: tuple(value + 10 * number + 0.5 if value > 2 else 0.4 for value in LIGHT)
        for number, cell in enumerate(cells.values())
    }
    files = serve(monkeypatch, WeatherNextFiles(RUN, light))

    content = _read(*cells)

    # A half is rounded up.
    assert content.values.tolist() == [
        [value + 10 * number + 1 if value > 2 else 0 for value in LIGHT]
        for number in range(len(cells))
    ]
    assert content.per_unit == 1
    # The store does not say when it wrote, so the run counts from the end of its reading.
    assert content.published_at is not None
    assert content.published_at == last_use(RUN) - timedelta(hours=1)
    assert content.layout == {
        "points": [list(point) for point in cells],
        "hours_end_utc": list(range(1, 25)),
    }
    # The run's hours 25 to 48 are the next day's.
    assert "20261225_00hr_01_preds" in files.hour(1)
    assert files.hour(1).endswith("/c/24/0/0")
    assert files.hour(24).endswith("/c/47/0/0")


def test_the_archive_box_preserves_hourly_watts_for_later_point_cuts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corners_and_middle = ((1258, 256), (1290, 350), (1323, 450))

    def profile(offset: int) -> list[int]:
        return [value // 2 + (offset if 9 <= i <= 11 else 0) for i, value in enumerate(LIGHT)]

    files = serve(
        monkeypatch,
        WeatherNextFiles(
            RUN,
            {
                cell: tuple(profile(offset))
                for cell, offset in zip((*corners_and_middle, CELL), (0, 10, 20, 30), strict=True)
            },
        ),
    )
    published = last_use(RUN) - timedelta(hours=2)
    files.generations = dict.fromkeys(files.objects, int(published.timestamp() * 1_000_000))

    content, _ = roads.read_run(RUN, Road.GOOGLE, [], seconds=60)

    assert content.layout["hours_end_utc"] == list(range(1, 25))
    assert content.published_at == published
    assert content.per_unit == 1
    assert content.values.shape == (24, 66, 195)
    for row, column, offset in ((0, 0, 0), (32, 94, 10), (65, 194, 20), (36, 82, 30)):
        assert content.values[:, row, column].tolist() == profile(offset)
    assert (content.values[:, 0, 1] == MISSING_LIGHT).all()


def test_an_hour_is_read_in_parts_of_one_version_no_further_than_the_point(
    files: WeatherNextFiles,
) -> None:
    noon = files.hour(9)
    joules = np.zeros((1801, 3600), "<f4")
    joules[CELL] = LIGHT[8] * 3600
    joules[1500:] = np.random.default_rng(1).random((301, 3600))
    files.replace(noon, zstd.compress(joules.tobytes()))

    assert _read().values[0].tolist() == list(LIGHT)

    first, *parts = [request for request in files.requests if request.url.path == f"/{noon}"]
    assert "If-Match" not in first.headers
    assert parts[0].headers["Range"].startswith("bytes=64-")
    assert {request.headers["If-Match"] for request in parts} == {'"written-anew"'}
    assert 1 < len(parts) < files.objects[noon].size / 100_000


@pytest.mark.parametrize("end", [1, 12, 24])
def test_a_run_that_lacks_an_hour_is_not_there_yet_and_no_hour_is_read(
    files: WeatherNextFiles, end: int
) -> None:
    del files.objects[files.hour(end)]

    assert _failure() == NOT_READY
    hours = {f"/{files.hour(number)}" for number in range(1, 25)}
    asked = [request for request in files.requests if request.url.path in hours]
    assert len(asked) == end
    assert not any("If-Match" in request.headers for request in asked)


def test_a_run_that_has_not_begun_is_not_there_yet(files: WeatherNextFiles) -> None:
    files.objects.clear()

    assert _failure() == NOT_READY
    assert len(files.requests) == 1


def test_an_hour_replaced_between_two_reads_is_refused(files: WeatherNextFiles) -> None:
    noon, asked = files.hour(9), []

    def replaced(path: str) -> None:
        if path == noon:
            asked.append(path)
            if len(asked) == 3:
                files.replace(noon, globe({CELL: 500.0}))

    files.before_answer = replaced

    assert _failure() == FAILED
    assert len(asked) == 3
    assert files.probes == 24
    assert files.failed_ranges == [(noon, 412)]
    assert files.bulk_bytes[noon, '"recorded"'] == weathernext_files.PART_BYTES


@pytest.mark.parametrize(
    "change",
    [
        {"shape": [360, 3601, 7200]},
        {"data_type": "float64"},
        {"codecs": NOTE["codecs"][:1]},
        {"dimension_names": ["lead_time", "lon_0p1", "lat_0p1"]},
        {"attributes": NOTE["attributes"] | {"units": "W m**-2"}},
        {"attributes": NOTE["attributes"] | {"grid_degrees": 0.05}},
        {"attributes": None},
        {"fill_value": -999.0},
        {"attributes": NOTE["attributes"] | {"_FillValue": -999.0}},
        {"attributes": NOTE["attributes"] | {"missing_value": -999.0}},
        {"attributes": NOTE["attributes"] | {"scale_factor": 2.0}},
        {"attributes": NOTE["attributes"] | {"add_offset": 10.0}},
    ],
)
def test_a_changed_note_is_refused_after_the_first_header(
    files: WeatherNextFiles, change: dict[str, object]
) -> None:
    files.write_note(NOTE | change)

    assert _failure() == UNREADABLE
    assert len(files.requests) == 2


def test_hours_counted_from_another_start_are_refused(files: WeatherNextFiles) -> None:
    files.replace(files.leads, zstd.compress(np.arange(360, dtype="<i8").tobytes()))

    assert _failure() == UNREADABLE


def _start_of(held: StoredObject, count: int) -> bytes:
    return held.read(0, count)


BODIES: dict[str, Callable[[StoredObject], bytes]] = {
    "another shape": lambda _: zstd.compress(bytes(4 * 1801 * 1800)),
    "cut short": lambda held: _start_of(held, held.size // 2),
    "damaged": lambda held: _start_of(held, 64) + b"\xff" * (held.size - 64),
    "no archive": lambda _: b"<html>" * 100,
    "no number": lambda _: globe({CELL: float("nan")}),
    "more than the sun gives": lambda _: globe({CELL: 1501.0}),
    "below nothing": lambda _: globe({CELL: -2.0}),
    "dark at noon": lambda _: globe({}),
}


@pytest.mark.parametrize("body", BODIES)
def test_one_hour_that_cannot_be_light_refuses_the_run(files: WeatherNextFiles, body: str) -> None:
    noon = files.hour(9)
    files.replace(noon, BODIES[body](files.objects[noon]))

    assert _failure() == UNREADABLE


def test_light_in_the_night_tells_of_another_place_or_hour(files: WeatherNextFiles) -> None:
    files.replace(files.hour(20), globe({CELL: 1.4}))
    assert _read().values[0, 19] == 1

    files.replace(files.hour(20), globe({CELL: 40.0}))
    assert _failure() == UNREADABLE


def test_an_archived_box_without_generation_stops_before_other_files(
    files: WeatherNextFiles, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(weathernext_files, "_now", lambda _: last_use(RUN) + timedelta(hours=1))
    with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
        roads.read_run(RUN, Road.GOOGLE, [], seconds=60)
    assert len(files.requests) == 1


@pytest.mark.parametrize("generation", [1, 1797990000000, 1900000000000000])
def test_implausible_generations_are_refused(files: WeatherNextFiles, generation: int) -> None:
    files.generations[files.hour(1)] = generation
    with pytest.raises(OpenMeteoError, match="invalid_provider_schema"):
        _read()


def _hour_requests(files: WeatherNextFiles) -> list[httpx.Request]:
    hours = {f"/{files.hour(number)}" for number in range(1, 25)}
    return [request for request in files.requests if request.url.path in hours]


@pytest.mark.parametrize(
    ("units", "value"),
    [
        ("days since 2026-12-24 00:00:00", 0),
        ("days since 2026-12-25 00:00:00", -1),
        ("hours since 2026-12-25 00:00:00", -24),
        (
            "seconds since 1970-01-01T00:00:00Z",
            int((RUN.starts_at - timedelta(days=1)).timestamp()),
        ),
    ],
)
def test_a_run_whose_embedded_init_time_is_yesterday_is_refused_before_bulk_data(
    files: WeatherNextFiles, units: str, value: int
) -> None:
    files.write_init_time(init_time_note(units), value)

    with pytest.raises(OpenMeteoError) as caught:
        _read()
    assert (caught.value.code, caught.value.retryable) == (BAD_INIT_TIME, True)
    asked = _hour_requests(files)
    assert len(asked) == 1
    assert not any("If-Match" in req.headers for req in asked)


@pytest.mark.parametrize(
    ("units", "value"),
    [
        ("days since 2026-12-25 00:00:00", 0),
        ("days since 2026-12-25", 0),
        ("hours since 1970-01-01 00:00:00", int(RUN.starts_at.timestamp()) // 3600),
        ("seconds since 1970-01-01T00:00:00Z", int(RUN.starts_at.timestamp())),
        ("nanoseconds since 2026-12-25 00:00:00+00:00", 0),
        ("microseconds since 2026-12-25 00:00:00.000001", -1),
    ],
)
def test_a_genuine_init_time_is_accepted_across_cf_time_units(
    files: WeatherNextFiles, units: str, value: int
) -> None:
    note = init_time_note(units)
    assert note["fill_value"] == 0
    assert "_FillValue" not in note["attributes"]
    files.write_init_time(note, value)

    assert _read().values[0].tolist() == list(LIGHT)


def _spoil_init_time(files: WeatherNextFiles, case: str) -> None:
    valid = init_time_note(f"days since {RUN.starts_at:%Y-%m-%d %H:%M:%S}")
    match case:
        case "missing_root":
            del files.objects[files.root_zarr]
        case "bad_root_json":
            files.objects[files.root_zarr] = whole(b"{not-json")
        case "root_not_dict":
            files.write_root_note([])
        case "missing_consolidated":
            files.write_root_note({"zarr_format": 3})
        case "missing_metadata":
            files.write_root_note({"consolidated_metadata": {}})
        case "missing_init_node":
            files.write_root_note({"consolidated_metadata": {"metadata": {}}})
        case "missing_attributes":
            files.write_root_note(root_note(valid | {"attributes": None}))
        case "wrong_shape":
            files.write_root_note(root_note(valid | {"shape": [1]}))
        case "wrong_dtype":
            files.write_root_note(root_note(valid | {"data_type": "float64"}))
        case "wrong_standard_name":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"standard_name": "time"}})
            )
        case "wrong_calendar":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"calendar": "360_day"}})
            )
        case "unhashable_calendar":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"calendar": []}})
            )
        case "dict_calendar":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"calendar": {}}})
            )
        case "cf_fill_value":
            note = init_time_note("days since 2026-12-25")
            files.write_init_time(
                note | {"attributes": note["attributes"] | {"_FillValue": 0}},
                0,
            )
        case "cf_fill_value_base64":
            files.write_root_note(
                root_note(
                    valid | {"attributes": valid["attributes"] | {"_FillValue": "AAAAAAAAAAA="}}
                )
            )
        case "scale_factor":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"scale_factor": 2}})
            )
        case "sub_microsecond_origin":
            files.write_init_time(init_time_note("days since 2026-12-25 00:00:00.000000500"), 0)
        case "microsecond_origin_mismatch":
            files.write_init_time(init_time_note("days since 2026-12-25 00:00:00.000001"), 0)
        case "non_string_units":
            files.write_root_note(
                root_note(valid | {"attributes": valid["attributes"] | {"units": 42}})
            )
        case "bad_units":
            files.write_root_note(
                root_note(
                    valid
                    | {"attributes": valid["attributes"] | {"units": "fortnights since 2026-12-25"}}
                )
            )
        case "invalid_date":
            files.write_root_note(
                root_note(
                    valid | {"attributes": valid["attributes"] | {"units": "days since 2026-02-30"}}
                )
            )
        case "non_utc_offset":
            files.write_root_note(
                root_note(
                    valid
                    | {
                        "attributes": valid["attributes"]
                        | {"units": "days since 2026-12-25 00:00:00+03:00"}
                    }
                )
            )
        case "missing_scalar":
            del files.objects[files.init_time]
        case "oversized_scalar":
            files.objects[files.init_time] = whole(b"x" * 100)
        case "corrupt_zstd":
            files.objects[files.init_time] = whole(b"not-zstd")
        case "wrong_decompressed_size":
            files.objects[files.init_time] = whole(zstd.compress(bytes(4)))
        case "truncated_zstd":
            files.objects[files.init_time] = whole(zstd.compress(bytes(8))[:-2])
        case "trailing_bytes":
            files.objects[files.init_time] = whole(zstd.compress(bytes(8)) + b"x")
        case "sub_microsecond":
            files.write_init_time(init_time_note("nanoseconds since 2026-12-25 00:00:00"), 500)
        case "overflow":
            files.write_init_time(init_time_note("days since 2026-12-25 00:00:00"), 10**12)


@pytest.mark.parametrize(
    "case",
    [
        "missing_root",
        "bad_root_json",
        "root_not_dict",
        "missing_consolidated",
        "missing_metadata",
        "missing_init_node",
        "missing_attributes",
        "wrong_shape",
        "wrong_dtype",
        "wrong_standard_name",
        "wrong_calendar",
        "unhashable_calendar",
        "dict_calendar",
        "cf_fill_value",
        "cf_fill_value_base64",
        "scale_factor",
        "sub_microsecond_origin",
        "microsecond_origin_mismatch",
        "non_string_units",
        "bad_units",
        "invalid_date",
        "non_utc_offset",
        "missing_scalar",
        "oversized_scalar",
        "corrupt_zstd",
        "wrong_decompressed_size",
        "truncated_zstd",
        "trailing_bytes",
        "sub_microsecond",
        "overflow",
    ],
)
def test_unreadable_or_missing_init_time_is_refused_as_bad_init_time(
    files: WeatherNextFiles, case: str
) -> None:
    _spoil_init_time(files, case)

    with pytest.raises(OpenMeteoError) as caught:
        _read()
    assert (caught.value.code, caught.value.retryable) == (BAD_INIT_TIME, True)
    asked = _hour_requests(files)
    assert len(asked) == 1
    assert not any("If-Match" in req.headers for req in asked)


@pytest.mark.parametrize("target", ["root", "scalar"])
def test_transient_store_error_on_init_time_keeps_request_failed(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    files = WeatherNextFiles(RUN, {CELL: LIGHT})
    blocked = files.root_zarr if target == "root" else files.init_time

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.removeprefix("/") == blocked:
            return httpx.Response(503)
        return files(request)

    monkeypatch.setattr(
        roads,
        "store_client",
        lambda address, _params: httpx.Client(
            base_url=address, transport=httpx.MockTransport(answer)
        ),
    )

    with pytest.raises(OpenMeteoError) as caught:
        _read()
    assert (caught.value.code, caught.value.retryable, caught.value.status_code) == (
        FAILED,
        True,
        503,
    )


@pytest.mark.parametrize(
    "case",
    ["cf_fill_value", "sub_microsecond_origin", "unhashable_calendar"],
)
def test_reader_boundary_refuses_missing_rounded_and_malformed_init_time_before_bulk_reads(
    files: WeatherNextFiles, case: str
) -> None:
    _spoil_init_time(files, case)

    answer = order.answered(
        {
            "job": RUN.job,
            "road": Road.GOOGLE.value,
            "points": [list(point) for point in PLAIN],
            "seconds": 60,
            "wait": False,
        }
    )

    assert answer == {"failure": BAD_INIT_TIME}
    asked = _hour_requests(files)
    assert len(asked) == 1
    assert not any("If-Match" in req.headers for req in asked)


@pytest.mark.parametrize(
    ("status", "pause"),
    [(500, False), (502, False), (503, False), (504, False), (429, True), (503, True)],
)
def test_brief_server_failure_retries_only_the_failed_range(
    files: WeatherNextFiles, monkeypatch: pytest.MonkeyPatch, status: int, pause: bool
) -> None:
    blocked = files.hour(20)
    attempts = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/{blocked}" and "If-Match" in request.headers:
            attempts.append((request.headers["Range"], request.headers["If-Match"]))
            if len(attempts) == 1:
                return httpx.Response(status, headers={"Retry-After": "180"} if pause else {})
        return files(request)

    monkeypatch.setattr(roads, "sleep", lambda _: None)
    monkeypatch.setattr(
        roads,
        "store_client",
        lambda address, _params: httpx.Client(
            base_url=address, transport=httpx.MockTransport(answer)
        ),
    )
    if pause:
        with pytest.raises(OpenMeteoError) as caught:
            _read()
        assert (caught.value.status_code, caught.value.retry_after_seconds) == (status, 180)
        assert len(attempts) == 1
        return
    assert _read().values[0].tolist() == list(LIGHT)
    assert attempts[0] == attempts[1]
    assert files.probes == 24
    assert len(files.bulk_bytes) == 24


def test_an_unterminated_object_tag_refuses_the_hour_before_bulk(files: WeatherNextFiles) -> None:
    path = files.hour(9)
    files.objects[path] = replace(files.objects[path], etag='"incomplete')
    assert _failure() == UNREADABLE
    assert not files.bulk_bytes


def test_a_renewal_cannot_cut_an_outside_point_from_the_opposite_edge(
    files: WeatherNextFiles,
) -> None:
    for end in range(1, 25):
        files.objects[f"{files._folder}/c/{end - 1}/0/0"] = files.objects[files.hour(end)]
    with pytest.raises(OpenMeteoError) as caught:
        roads.read_run(
            RUN, Road.GOOGLE, [(35.7, 35.0)], seconds=60, day=RUN.day - timedelta(days=1)
        )
    assert caught.value.code == UNREADABLE
    assert len(files.bulk_bytes) == 24


def test_a_box_with_dark_reference_cells_is_refused_even_with_a_lit_point(
    files: WeatherNextFiles,
) -> None:
    assert _read().values[0].tolist() == list(LIGHT)
    with pytest.raises(OpenMeteoError) as caught:
        roads.read_run(RUN, Road.GOOGLE, [], seconds=60)
    assert caught.value.code == UNREADABLE


def test_near_hours_can_be_kept_before_any_plant_asks(files: WeatherNextFiles) -> None:
    for end in range(1, 25):
        files.objects[f"{files._folder}/c/{end - 1}/0/0"] = files.objects[files.hour(end)]
    content, _ = roads.read_run(RUN, Road.GOOGLE, [], seconds=60, day=RUN.day - timedelta(days=1))
    assert content.renewal is not None
    assert len(content.renewal.versions) == 24
