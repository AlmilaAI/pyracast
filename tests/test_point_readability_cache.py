import gc
import operator
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from django.db import connection, connections, transaction
from django.db.models import QuerySet

from pyracast.accounts.authorization import Member
from pyracast.forecast_method.contract import FloatArray, Site
from pyracast.hosted_weather.points import rounded_point
from pyracast.method_forecasts import centre_weather, issue, kept_light
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.centre_weather import RecordedRuns, _at_the_plant, read_source
from pyracast.method_forecasts.inputs import Prepared, WeatherSite
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.series import Point
from pyracast.plants.models import (
    MethodIssueOrigin,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import submit_region
from pyracast.regions.review import set_review_status
from pyracast.shared_correction.centre_light import MetOfficeLight
from pyracast.stored_data import DamagedStoredDataError
from pyracast.weather_centres import reads
from pyracast.weather_centres.damaged_runs import empty_damaged_run
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    ROADS,
    Run,
    Source,
    cloud_run,
    ensemble_run,
    morning_run,
    weathernext_runs,
)
from pyracast.weather_centres.values import ValuesError, digest, packed, unpacked
from tests.support.centre_weather import stored_run
from tests.support.concurrency import committed_elsewhere, paused_in
from tests.support.domain import make_system
from tests.support.shared_correction import invented_plant

DAY = date(2026, 12, 1)
TOMORROW = DAY + timedelta(days=1)
YESTERDAY = DAY - timedelta(days=1)
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
WEST = Site(39.0, 35.249, 500)
EAST = Site(39.0, 35.251, 500)
NORTH = Site(39.5, 35.5, 500)
SOUTH_SITE = Site(38.5, 35.0, 500)
POINT_WEST = rounded_point(WEST.latitude, WEST.longitude)
POINT_NORTH = rounded_point(NORTH.latitude, NORTH.longitude)
POINT_SOUTH = rounded_point(SOUTH_SITE.latitude, SOUTH_SITE.longitude)


@pytest.fixture(autouse=True)
def clean_process_caches() -> Iterator[None]:
    reads._clear_point_cache()
    with kept_light._lock:
        kept_light._runs.clear()
        kept_light._bytes = 0
    yield
    reads._clear_point_cache()
    with kept_light._lock:
        kept_light._runs.clear()
        kept_light._bytes = 0


def _versioned_point_run(
    *,
    pk: int = 1,
    source: Source = Source.WEATHERNEXT,
    run_day: date = DAY,
    points: list[Any] | Any = None,
    values: FloatArray | None = None,
    per_unit: Any = 1,
    shape: Any = None,
    content: bytes | None = None,
    sha256: str | None = None,
    map_version: str | None = '(100,"(0,1)")',
    db: str | None = "default",
    deferred: bool = True,
    stamped: bool = True,
    tx_has_writes: bool | None = None,
) -> CentreRun:
    pts = [[POINT_WEST.latitude, POINT_WEST.longitude]] if points is None else points
    arr = np.full((max(len(pts), 1), 24), 42.0) if values is None else values
    packed_bytes = packed(np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0), 1)
    raw_content = packed_bytes if content is None else content
    run_spec = cloud_run(run_day) if source == Source.CLOUD_LAYERS else weathernext_runs(run_day)[0]
    time_key = "instants_utc" if source == Source.CLOUD_LAYERS else "hours_end_utc"
    time_axis = list(range(-3, 22)) if source == Source.CLOUD_LAYERS else list(range(1, 25))
    layout: dict[str, Any] = {
        "points": pts,
        time_key: time_axis,
        "shape": list(arr.shape) if shape is None else shape,
        "per_unit": per_unit,
    }
    row = CentreRun(
        pk=pk,
        source=source,
        starts_at=run_spec.starts_at,
        day=run_day,
        road=ROADS[source][0].value,
        published_at=run_spec.starts_at + timedelta(hours=1),
        first_seen_at=run_spec.starts_at + timedelta(hours=1, minutes=1),
        read_at=run_spec.starts_at + timedelta(hours=1, minutes=2),
        layout=layout,
        sha256=digest(packed_bytes) if sha256 is None else sha256,
        content=raw_content,
    )
    row.__dict__["_test_content"] = raw_content
    if deferred:
        row.__dict__.pop("content", None)
    row._state.db = db
    row._state.adding = db is None
    if map_version is not None:
        row.__dict__["_map_version"] = map_version
    if tx_has_writes is not None:
        row.__dict__["_tx_has_writes"] = tx_has_writes
    if stamped and map_version is not None and db is not None and not row._state.adding:
        reads.stamp_versioned_run(row)
    return row


def _fetched_tuple(row: CentreRun) -> tuple[bytes | None, Any, str, str, bool]:
    stored = row.__dict__.get("content", row.__dict__.get("_test_content"))
    return (
        None if stored is None else bytes(stored),
        row.layout,
        row.sha256,
        row.row_version,
        bool(row.__dict__.get("_tx_has_writes", False)),
    )


def _assert_cache_accounting() -> None:
    with reads._point_cache_lock:
        expected_bytes = sum(entry.byte_size for entry in reads._point_cache.values())
        expected_points = sum(entry.point_count for entry in reads._point_cache.values())
        assert reads._point_cache_totals.byte_size == expected_bytes
        assert reads._point_cache_totals.point_count == expected_points


def test_duplicate_coordinates_preserve_first_matching_point_index() -> None:
    points: list[Any] = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [0, -0.0],
        [0.0, 0.0],
    ]
    raw_first_good = np.full((4, 24), 25.0)
    raw_first_good[1, 5] = np.nan
    raw_first_good[2, 3] = np.inf
    row_good = _versioned_point_run(pk=11, points=points, values=raw_first_good)

    fetches = 0

    def fake_fetch(db: str, pk: int) -> tuple[bytes | None, Any, str, str, bool]:
        nonlocal fetches
        fetches += 1
        assert (db, pk) == ("default", 11)
        return _fetched_tuple(row_good)

    with (
        patch.object(reads, "_fetch_versioned_point_row", side_effect=fake_fetch),
        patch.object(reads, "unpacked", return_value=raw_first_good) as unpack,
    ):
        assert reads._readable(row_good, Point(WEST.latitude, WEST.longitude)) is True
        assert reads._readable(row_good, Point(0.0, 0.0)) is False
        assert reads.covers(row_good, Point(WEST.latitude, WEST.longitude)) is True
        assert reads.covers(row_good, Point(0.0, 0.0)) is True
        assert fetches == 1
        assert unpack.call_count == 1

    raw_first_bad = np.full((4, 24), 25.0)
    raw_first_bad[0, 0] = np.nan
    row_bad = _versioned_point_run(
        pk=11, points=points, values=raw_first_bad, map_version='(101,"(0,2)")'
    )
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(row_bad)),
        patch.object(reads, "unpacked", return_value=raw_first_bad),
    ):
        assert reads._readable(row_bad, Point(WEST.latitude, WEST.longitude)) is False
    _assert_cache_accounting()


def test_missing_points_and_empty_point_maps_return_not_covered() -> None:
    empty_row = _versioned_point_run(pk=21, points=[], values=np.zeros((0, 24)))
    with patch.object(reads, "_fetch_versioned_point_row") as fetch_empty:
        assert reads.covers(empty_row, POINT_WEST) is False
        assert reads._readable(empty_row, POINT_WEST) is False
        fetch_empty.assert_not_called()

    index = reads._pack_point_index(
        ("default:::pyracast", 21, "sha", "v1", "layout"), {}, np.zeros((0, 24))
    )
    assert index.covers(POINT_WEST) is False

    points = [[39.0, 33.0], [39.0, 36.0]]
    row = _versioned_point_run(pk=22, points=points, values=np.full((2, 24), 10.0))
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(row)) as fn,
        patch.object(reads, "unpacked", wraps=unpacked) as unpack,
    ):
        assert reads._readable(row, Point(39.0, 35.25)) is False
        fn.assert_not_called()
        assert reads._readable(row, Point(39.0, 33.0)) is True
        assert fn.call_count == 1
        assert unpack.call_count == 1
        # Warm checks on missing coordinates (same latitude gap, lower/higher latitude) do zero I/O.
        for missing in (
            Point(39.0, 35.25),
            Point(39.0, 37.0),
            Point(38.0, 33.0),
            Point(40.0, 33.0),
        ):
            assert reads.covers(row, missing) is False
            assert reads._readable(row, missing) is False
        assert reads.covers(row, Point(39.0, 36.0)) is True
        assert reads._readable(row, Point(39.0, 36.0)) is True
        assert fn.call_count == 1
        assert unpack.call_count == 1


def test_finiteness_is_evaluated_on_raw_point_array_not_reshaped_light() -> None:
    points = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
        [POINT_SOUTH.latitude, POINT_SOUTH.longitude],
    ]
    raw = np.full((3, 3, 25), 40.0)
    # Instant index 0 corresponds to UTC hour -3, which reshaped `_at_the_plant` drops (`ends < 1`).
    raw[1, 0, 0] = np.nan
    raw[2, 1, 1] = -np.inf
    clouds = _versioned_point_run(
        pk=31, source=Source.CLOUD_LAYERS, points=points, values=raw, shape=[3, 3, 25]
    )

    # Confirm reshaped `_at_the_plant` leaves NaN padding on valid clouds and drops instant -3/-2.
    loaded_clouds = _versioned_point_run(
        pk=31,
        source=Source.CLOUD_LAYERS,
        points=points,
        values=raw,
        shape=[3, 3, 25],
        deferred=False,
    )
    with patch.object(reads, "unpacked", return_value=raw):
        rv = reads.RunValues(loaded_clouds)
        reshaped_valid = _at_the_plant(rv, POINT_WEST)
        reshaped_early_nan = _at_the_plant(rv, POINT_NORTH)
        assert isinstance(reshaped_valid, np.ndarray)
        assert isinstance(reshaped_early_nan, np.ndarray)
        assert np.isnan(reshaped_valid[:, 21:]).all()
        assert np.isfinite(reshaped_early_nan[:, :21]).all()

    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(clouds)),
        patch.object(reads, "unpacked", return_value=raw) as unpack,
    ):
        assert reads._readable(clouds, POINT_WEST) is True
        assert reads._readable(clouds, POINT_NORTH) is False
        assert reads._readable(clouds, POINT_SOUTH) is False
        assert unpack.call_count == 1


@pytest.mark.parametrize(
    "bad_coord",
    [
        ["bad", 35.25],
        [39.0],
        "not-a-pair",
        [True, 35.25],
        [float("nan"), 35.25],
        [float("inf"), 35.25],
        [1e20, 35.25],
        [10**400, 35.25],
        [39.0, -(10**400)],
        [Decimal("39.0"), 35.25],
        [39.0, "bad"],
    ],
)
def test_corrupt_sibling_coordinate_falls_back_without_poisoning_valid_point(
    bad_coord: object,
) -> None:
    points: list[Any] = [bad_coord, [POINT_WEST.latitude, POINT_WEST.longitude]]
    row = _versioned_point_run(pk=41, points=points, values=np.full((2, 24), 18.0))
    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(row)):
        assert reads._readable(row, POINT_WEST) is True
    assert len(reads._point_cache) == 0


def test_corrupt_shape_scale_layout_or_compression_falls_back_cleanly(
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    two_points = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
    ]
    # Truncated shape: sibling 0 stays readable while sibling 1 fails with warning; uncached.
    truncated = _versioned_point_run(
        pk=42, points=two_points, values=np.full((1, 24), 15.0), shape=[1, 24]
    )
    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(truncated)):
        assert reads._readable(truncated, POINT_WEST) is True
        assert reads._readable(truncated, POINT_NORTH) is False
    assert "invalid_centre_values run=42" in pyracast_logs.text
    assert len(reads._point_cache) == 0

    # Per-point array scale `[[1], [0]]`: sibling 0 finite, sibling 1 divides by zero -> non-finite.
    per_point_scale = _versioned_point_run(
        pk=43,
        points=two_points,
        values=np.full((2, 24), 12.0),
        per_unit=[[1], [0]],
    )
    with patch.object(
        reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(per_point_scale)
    ):
        assert reads._readable(per_point_scale, POINT_WEST) is True
        assert reads._readable(per_point_scale, POINT_NORTH) is False
    assert len(reads._point_cache) == 0

    # Corrupt compression logs once and never enters cache.
    damaged = _versioned_point_run(pk=44, content=b"damaged")
    pyracast_logs.clear()
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(damaged)),
        patch.object(reads, "unpacked", wraps=unpacked) as unpack,
    ):
        assert reads._readable(damaged, POINT_WEST) is False
        assert unpack.call_count == 1
    assert "invalid_centre_values run=44" in pyracast_logs.text
    assert len(reads._point_cache) == 0

    # Direct validation helpers reject malformed layout, points, shapes and scales cleanly.
    assert reads._prepare_point_decode(None) is None
    assert reads._prepare_point_decode({"points": "not-a-list"}) is None
    for bad_shape in (None, "24", b"24", [], [-1, 24], [True, 24]):
        assert (
            reads._prepare_point_decode({"points": two_points, "shape": bad_shape, "per_unit": 1})
            is None
        )
    for bad_scale in (0, -2, True, 0.5, "1", None):
        assert (
            reads._prepare_point_decode(
                {"points": two_points, "shape": [2, 24], "per_unit": bad_scale}
            )
            is None
        )


def test_oversized_single_entry_is_skipped_and_cached_representation_is_compact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    small = _versioned_point_run(pk=51)
    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(small)):
        assert reads._readable(small, POINT_WEST) is True
    assert len(reads._point_cache) == 1
    (small_key, small_index) = next(iter(reads._point_cache.items()))

    # Cached representation never retains ORM instances, layout dicts, or NumPy arrays/views.
    for obj in gc.get_referents(small_index):
        assert not isinstance(obj, CentreRun | dict | np.ndarray | memoryview)

    many_points = [[36.0 + i * 0.01, 30.0] for i in range(60)]
    many_values = np.full((60, 24), 20.0)
    many_values[-1, 0] = np.nan
    large = _versioned_point_run(pk=52, points=many_points, values=many_values)

    # Cap bytes above `small` and below `large`: `large` answers without evicting `small`.
    monkeypatch.setattr(reads, "_POINT_CACHE_MAX_BYTES", small_index.byte_size + 32)
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(large)),
        patch.object(reads, "unpacked", return_value=many_values),
    ):
        assert reads._readable(large, Point(36.0, 30.0)) is True
        assert reads._readable(large, Point(36.59, 30.0)) is False
    assert list(reads._point_cache.keys()) == [small_key]

    # Cap points above `small` (1 point) and below `large` (60 points): skipped without eviction.
    monkeypatch.setattr(reads, "_POINT_CACHE_MAX_BYTES", 1024 * 1024)
    monkeypatch.setattr(reads, "_POINT_CACHE_MAX_POINTS", 5)
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(large)),
        patch.object(reads, "unpacked", return_value=many_values),
    ):
        assert reads._readable(large, Point(36.0, 30.0)) is True
    assert list(reads._point_cache.keys()) == [small_key]
    _assert_cache_accounting()


def test_zero_budget_and_lru_eviction_across_runs_bytes_and_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fresh_run(idx: int) -> CentreRun:
        return _versioned_point_run(pk=60 + idx, map_version=f'(200,"(0,{idx + 1})")')

    runs = [fresh_run(idx) for idx in range(4)]

    def fetch_by_pk(_db: str, pk: int) -> tuple[bytes | None, Any, str, str, bool]:
        return _fetched_tuple(runs[pk - 60])

    for attr in ("_POINT_CACHE_MAX_RUNS", "_POINT_CACHE_MAX_BYTES", "_POINT_CACHE_MAX_POINTS"):
        with monkeypatch.context() as m:
            m.setattr(reads, attr, 0)
            with patch.object(reads, "_fetch_versioned_point_row", side_effect=fetch_by_pk):
                assert reads._readable(fresh_run(0), POINT_WEST) is True
            assert len(reads._point_cache) == 0
            _assert_cache_accounting()

    # Eviction by max cached runs with LRU promotion on warm `_readable` hits.
    with monkeypatch.context() as m:
        m.setattr(reads, "_POINT_CACHE_MAX_RUNS", 2)
        with patch.object(reads, "_fetch_versioned_point_row", side_effect=fetch_by_pk) as fn:
            assert reads._readable(fresh_run(0), POINT_WEST) is True
            assert reads._readable(fresh_run(1), POINT_WEST) is True
            # Promote run 0 via `_readable`, then insert run 2 -> evicts run 1.
            assert reads._readable(fresh_run(0), POINT_WEST) is True
            assert reads._readable(fresh_run(2), POINT_WEST) is True
            assert [key[1] for key in reads._point_cache] == [60, 62]
            # Promote run 0 again, then insert run 3 -> evicts run 2.
            assert reads._readable(fresh_run(0), POINT_WEST) is True
            assert reads._readable(fresh_run(3), POINT_WEST) is True
            assert [key[1] for key in reads._point_cache] == [60, 63]
            assert fn.call_count == 4
        _assert_cache_accounting()

    # Eviction by max bytes, including evicting multiple smaller entries for one medium entry.
    reads._clear_point_cache()
    with patch.object(reads, "_fetch_versioned_point_row", side_effect=fetch_by_pk):
        assert reads._readable(fresh_run(0), POINT_WEST) is True
        single_bytes = reads._point_cache_totals.byte_size
    medium_pts = [[37.0 + i * 0.01, 32.0] for i in range(25)]
    medium = _versioned_point_run(pk=70, points=medium_pts, values=np.full((25, 24), 9.0))
    reads._clear_point_cache()
    with monkeypatch.context() as m:
        m.setattr(reads, "_POINT_CACHE_MAX_BYTES", 2 * single_bytes + 16)
        with patch.object(reads, "_fetch_versioned_point_row", side_effect=fetch_by_pk):
            assert reads._readable(fresh_run(0), POINT_WEST) is True
            assert reads._readable(fresh_run(1), POINT_WEST) is True
            assert reads._readable(fresh_run(2), POINT_WEST) is True
            assert [key[1] for key in reads._point_cache] == [61, 62]
        with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(medium)):
            assert reads._readable(medium, Point(37.0, 32.0)) is True
            assert [key[1] for key in reads._point_cache] == [70]
        _assert_cache_accounting()

    # Eviction by max total points.
    reads._clear_point_cache()
    pair_pts = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
    ]
    two_a = _versioned_point_run(pk=81, points=pair_pts, values=np.full((2, 24), 5.0))
    two_b = _versioned_point_run(pk=82, points=pair_pts, values=np.full((2, 24), 6.0))
    with monkeypatch.context() as m:
        m.setattr(reads, "_POINT_CACHE_MAX_POINTS", 3)
        with patch.object(
            reads,
            "_fetch_versioned_point_row",
            side_effect=lambda _db, pk: _fetched_tuple(two_a if pk == 81 else two_b),
        ):
            assert reads._readable(two_a, POINT_WEST) is True
            assert reads._readable(two_b, POINT_NORTH) is True
            assert [key[1] for key in reads._point_cache] == [82]
            assert reads._point_cache_totals.point_count == 2
        _assert_cache_accounting()


def test_six_threads_decode_outside_lock_and_converge_consistently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pts = [[38.0 + idx * 0.1, 34.0] for idx in range(6)]
    raw = np.full((6, 24), 50.0)
    raw[2, 10] = np.nan
    raw[5, 0] = np.inf
    shared_row = _versioned_point_run(pk=90, points=pts, values=raw)

    # If `_point_cache_lock` were held during SQL fetch or unpacking, a 6-thread barrier inside
    # either step would deadlock immediately.
    fetch_barrier = Barrier(6, timeout=10)
    unpack_barrier = Barrier(6, timeout=10)

    def gated_fetch(_db: str, _pk: int) -> tuple[bytes | None, Any, str, str, bool]:
        fetch_barrier.wait()
        return _fetched_tuple(shared_row)

    def gated_unpack(_content: bytes, _shape: Any, _scale: int, *, said: str) -> FloatArray:
        unpack_barrier.wait()
        return raw

    with (
        patch.object(reads, "_fetch_versioned_point_row", side_effect=gated_fetch),
        patch.object(reads, "unpacked", side_effect=gated_unpack),
        ThreadPoolExecutor(max_workers=6) as pool,
    ):
        outcomes = list(
            pool.map(
                lambda i: reads._readable(
                    _versioned_point_run(pk=90, points=pts, values=raw), Point(*pts[i])
                ),
                range(6),
            )
        )

    assert outcomes == [True, True, False, True, True, False]
    assert len(reads._point_cache) == 1
    _assert_cache_accounting()

    # Concurrent multi-run LRU churn across 6 threads maintains exact byte and point accounting.
    churn_templates = [
        _versioned_point_run(pk=100 + idx, points=pts, values=np.full((6, 24), float(idx + 1)))
        for idx in range(12)
    ]
    monkeypatch.setattr(reads, "_POINT_CACHE_MAX_RUNS", 4)
    start_churn = Barrier(6, timeout=10)

    def churn_worker(worker_id: int) -> list[bool]:
        start_churn.wait()
        results: list[bool] = []
        for step in range(24):
            idx = (worker_id * 5 + step) % len(churn_templates)
            template = churn_templates[idx]
            run = _versioned_point_run(
                pk=100 + idx,
                points=pts,
                sha256=template.sha256,
                content=template.__dict__["_test_content"],
            )
            place = Point(*pts[(worker_id + step) % len(pts)])
            results.append(reads._readable(run, place))
            results.append(reads.covers(run, place))
        return results

    with (
        patch.object(
            reads,
            "_fetch_versioned_point_row",
            side_effect=lambda _db, pk: _fetched_tuple(churn_templates[pk - 100]),
        ),
        ThreadPoolExecutor(max_workers=6) as pool,
    ):
        worker_outcomes = list(pool.map(churn_worker, range(6)))

    assert all(all(items) for items in worker_outcomes)
    assert len(reads._point_cache) <= 4
    _assert_cache_accounting()


def test_recorded_runs_replay_neither_reads_nor_writes_caches() -> None:
    row = _versioned_point_run(pk=120, deferred=False)
    # 1. Direct `shared=False` calls never write to `_point_cache`.
    assert reads.covers(row, POINT_WEST) is True
    assert reads._readable(row, POINT_WEST, shared=False) is True
    assert len(reads._point_cache) == 0

    # 2. `read_source` with `RecordedRuns` (source omitted from `recorded.sources`) passes
    # `shared=False` to `runs_by_day` and returns `SourceReading` (not `_ChosenReading`).
    observed_shared: list[bool] = []

    def fake_runs_by_day(*_args: Any, **kwargs: Any) -> dict[date, CentreRun]:
        observed_shared.append(bool(kwargs["shared"]))
        return {DAY: row}

    with patch.object(centre_weather, "runs_by_day", side_effect=fake_runs_by_day):
        replay = read_source(
            Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW, recorded=RecordedRuns([], ())
        )
    assert observed_shared == [False]
    assert type(replay) is centre_weather.SourceReading

    # 3. `read_source` with `source in recorded.sources` skips `runs_by_day` completely.
    recorded = RecordedRuns([row.pk], (Source.WEATHERNEXT,))
    with (
        patch.object(RecordedRuns, "of", return_value=[row]),
        patch.object(centre_weather, "runs_by_day") as skipped_runs_by_day,
    ):
        pinned = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW, recorded=recorded)
    skipped_runs_by_day.assert_not_called()
    assert type(pinned) is centre_weather.SourceReading
    assert pinned.runs == [row]

    # 4. Even when `_point_cache` holds a different entry for `row`'s key, `shared=False` bypasses
    # the cache and reads `row` directly.
    target = reads.run_cache_key(row)
    assert target is not None
    poisoned = reads._pack_point_index(
        target[1],
        {(POINT_WEST.latitude, POINT_WEST.longitude): 0},
        np.full((1, 24), np.nan),
    )
    reads._store_cached_point_index(target[1], poisoned)
    assert reads._readable(row, POINT_WEST, shared=True) is False
    assert reads._readable(row, POINT_WEST, shared=False) is True
    assert reads.covers(row, POINT_NORTH) is False


def test_non_versioned_centrerun_and_grid_sources_stay_on_direct_path() -> None:
    # Simulates `CentreRun.objects.get()` / `refresh_reads.py:706` (`pk` + `db`, no `_map_version`).
    plain = _versioned_point_run(pk=130, map_version=None, deferred=False)
    assert "_map_version" not in plain.__dict__
    # Unsaved, detached, and `_state.adding=True` clones lack a valid cache key.
    unsaved = _versioned_point_run(pk=131, db=None, map_version=None, deferred=False)
    unsaved.__dict__.pop("id", None)
    detached = _versioned_point_run(pk=132, db=None, map_version='(1,"(0,1)")', deferred=False)
    adding_clone = copy(_versioned_point_run(pk=134, deferred=False))
    adding_clone._state.adding = True

    sample_light = np.full(24, 12.0)
    for candidate in (plain, unsaved, detached, adding_clone):
        assert reads.run_cache_key(candidate) is None
        assert reads.covers(candidate, POINT_WEST) is True
        assert reads._readable(candidate, POINT_WEST) is True
        kept_light.keep(candidate, {POINT_WEST: sample_light})
        assert kept_light.get(candidate, POINT_WEST) is None

    # A stamped versioned instance whose `layout` or `content` is replaced (`refresh_from_db`)
    # invalidates its trust stamp via object identity (`is`) and never reuses `_map_version`.
    refreshed = _versioned_point_run(pk=135, deferred=False)
    with patch.object(reads, "_layout_digest") as recompute_digest:
        reads.stamp_versioned_run(refreshed)
        recompute_digest.assert_not_called()
    assert reads.run_cache_key(refreshed) is not None
    refreshed.layout = {
        **refreshed.layout,
        "points": [[POINT_NORTH.latitude, POINT_NORTH.longitude]],
    }
    assert reads.covers(refreshed, POINT_WEST) is False
    assert reads.run_cache_key(refreshed) is None
    reads.stamp_versioned_run(refreshed)
    assert reads.run_cache_key(refreshed) is not None
    assert reads._layout_digest({"unserializable": object()}).startswith("id:")

    # Content-only replacement on a stamped row (same `layout`, same `sha256`, same `_map_version`)
    # invalidates its stamp and never hits stale `_point_cache` or `kept_light`.
    content_mutated = _versioned_point_run(pk=137, deferred=False)
    assert reads._readable(content_mutated, POINT_WEST) is True
    kept_light.keep(content_mutated, {POINT_WEST: sample_light})
    assert kept_light.get(content_mutated, POINT_WEST) is not None
    content_mutated.content = b"damaged"
    assert reads.run_cache_key(content_mutated) is None
    assert reads._readable(content_mutated, POINT_WEST) is False
    assert kept_light.get(content_mutated, POINT_WEST) is None
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0

    # Unstamped versioned instance (`versioned_runs().get()`) has no cache key and decodes directly.
    unstamped_loaded = _versioned_point_run(pk=136, deferred=False, stamped=False)
    assert reads.run_cache_key(unstamped_loaded) is None
    assert reads._readable(unstamped_loaded, POINT_WEST) is True
    kept_light.keep(unstamped_loaded, {POINT_WEST: sample_light})
    assert kept_light.get(unstamped_loaded, POINT_WEST) is None
    assert len(reads._point_cache) == 0

    # Grid sources (`ENSEMBLE`, `MET_OFFICE`) bypass `_point_cache` even when versioned.
    grid = stored_run(WEST, ensemble_run(DAY), 0.5)
    grid.pk = 133
    grid._state.db = "default"
    grid.__dict__["_map_version"] = '(1,"(0,4)")'
    assert reads._point_cache_key(grid) is None
    assert reads.covers(grid, POINT_WEST) is True
    assert reads._readable(grid, POINT_WEST) is True
    assert len(reads._point_cache) == 0
    assert len(kept_light._runs) == 0


def test_database_alias_separation_and_atomic_block_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Same `(pk, sha256, row_version)` across `default` vs `auth_cache` never collide.
    good_raw = np.full((1, 24), 10.0)
    bad_raw = np.full((1, 24), np.nan)
    row_default = _versioned_point_run(pk=140, db="default", map_version='(55,"(0,1)")')
    row_other = _versioned_point_run(
        pk=140,
        db="auth_cache",
        sha256=row_default.sha256,
        map_version='(55,"(0,1)")',
    )

    with (
        patch.object(
            reads,
            "_fetch_versioned_point_row",
            side_effect=lambda db, _pk: _fetched_tuple(
                row_default if db == "default" else row_other
            ),
        ),
        patch.object(
            reads,
            "unpacked",
            side_effect=[good_raw, bad_raw],
        ),
    ):
        assert reads._readable(row_default, POINT_WEST) is True
        assert reads._readable(row_other, POINT_WEST) is False
        # Cached entries remain separate across aliases.
        assert reads._readable(row_default, POINT_WEST) is True
        assert reads._readable(row_other, POINT_WEST) is False
    assert len(reads._point_cache) == 2

    kept_light.keep(row_default, {POINT_WEST: np.full(24, 11.0)})
    kept_light.keep(row_other, {POINT_WEST: np.full(24, 22.0)})
    light_default = kept_light.get(row_default, POINT_WEST)
    light_other = kept_light.get(row_other, POINT_WEST)
    assert isinstance(light_default, np.ndarray)
    assert isinstance(light_other, np.ndarray)
    np.testing.assert_array_equal(light_default, 11.0)
    np.testing.assert_array_equal(light_other, 22.0)

    # Read-only savepoints (`pg_current_xact_id_if_assigned() IS NULL`, `_tx_has_writes=False`)
    # populate BOTH process caches even when `in_atomic_block` is `True` (as in `centres_read`),
    # whereas transactions that assigned an XID (`_tx_has_writes=True`) never publish uncommitted
    # data under either `transaction.atomic()` or manual `autocommit=False`.
    assert reads._db_xact_has_writes("unconfigured_alias") is False
    assert reads._db_xact_has_writes("default") is False

    with monkeypatch.context() as m:
        m.setattr(connections["default"], "connection", object())
        m.setattr(connections["default"], "in_atomic_block", False)
        m.setattr(connections["default"], "get_autocommit", lambda: True)
        assert reads._db_xact_has_writes("default") is False

    readonly_savepoint = _versioned_point_run(
        pk=141, db="default", map_version='(56,"(0,1)")', tx_has_writes=False
    )
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    with monkeypatch.context() as m:
        m.setattr(connections["default"], "in_atomic_block", True)
        with patch.object(
            reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(readonly_savepoint)
        ):
            assert reads._readable(readonly_savepoint, POINT_WEST) is True
        kept_light.keep(readonly_savepoint, {POINT_WEST: np.full(24, 33.0)})
    assert len(reads._point_cache) == 1
    assert len(kept_light._runs) == 1

    annotated_write = _versioned_point_run(
        pk=142, db="default", map_version='(57,"(0,1)")', deferred=False, tx_has_writes=True
    )
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    assert reads._readable(annotated_write, POINT_WEST) is True
    kept_light.keep(annotated_write, {POINT_WEST: np.full(24, 33.0)})
    assert len(reads._point_cache) == 0
    assert len(kept_light._runs) == 0

    for mode, xact_assigned, expected_cached in (
        ("atomic", False, 1),
        ("atomic", True, 0),
        ("manual_autocommit", True, 0),
    ):
        reads._clear_point_cache()
        kept_light._runs.clear()
        kept_light._bytes = 0
        tx_row = _versioned_point_run(
            pk=143, db="default", map_version='(58,"(0,1)")', deferred=False
        )
        cursor_cm = MagicMock()
        cursor_cm.__enter__.return_value.fetchone.return_value = (xact_assigned,)
        with monkeypatch.context() as m:
            m.setattr(connections["default"], "connection", object())
            m.setattr(connections["default"], "cursor", lambda cm=cursor_cm: cm)
            if mode == "atomic":
                m.setattr(connections["default"], "in_atomic_block", True)
            else:
                m.setattr(connections["default"], "in_atomic_block", False)
                m.setattr(connections["default"], "get_autocommit", lambda: False)
            assert reads._readable(tx_row, POINT_WEST) is True
            kept_light.keep(tx_row, {POINT_WEST: np.full(24, 33.0)})
        assert len(reads._point_cache) == expected_cached
        assert len(kept_light._runs) == expected_cached


def test_single_select_version_mismatch_never_caches_old_key_or_pairs_stale_layout() -> None:
    # V1 had `[WEST, NORTH]` (WEST at index 0). V2 swapped `[NORTH, WEST]` where index 0 is NaN
    # and index 1 (WEST) is finite. Mixing V1 layout with V2 content would falsely mark WEST NaN!
    def make_v1() -> CentreRun:
        return _versioned_point_run(
            pk=150,
            points=[
                [POINT_WEST.latitude, POINT_WEST.longitude],
                [POINT_NORTH.latitude, POINT_NORTH.longitude],
            ],
            values=np.full((2, 24), 10.0),
            map_version='(70,"(0,1)")',
        )

    swapped_raw = np.full((2, 24), 30.0)
    swapped_raw[0, :] = np.nan
    v2 = _versioned_point_run(
        pk=150,
        points=[
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
            [POINT_WEST.latitude, POINT_WEST.longitude],
        ],
        values=swapped_raw,
        map_version='(71,"(0,2)")',
    )
    v2_removed = _versioned_point_run(
        pk=150,
        points=[[POINT_NORTH.latitude, POINT_NORTH.longitude]],
        values=np.full((1, 24), 30.0),
        map_version='(72,"(0,3)")',
    )

    # Direct `_readable` on stale `v1` evaluates single-SELECT `v2` without caching `v1`.
    with (
        patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(v2)),
        patch.object(reads, "unpacked", return_value=swapped_raw),
    ):
        assert reads._readable(make_v1(), POINT_WEST) is True
        assert reads._readable(make_v1(), POINT_NORTH) is False
    assert len(reads._point_cache) == 0

    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(v2_removed)):
        assert reads._readable(make_v1(), POINT_WEST) is False
    assert len(reads._point_cache) == 0

    with patch.object(reads, "_fetch_versioned_point_row", return_value=None):
        assert reads._readable(make_v1(), POINT_WEST) is False
    assert len(reads._point_cache) == 0

    # `_choose_point_target` re-queries filtered candidates WITH `content` in one SELECT on stale
    # mismatch: if `pk=150` moved `read_at > known_at`, the filtered query excludes `pk=150` and
    # selects the older eligible `older_eligible` run (5.0) instead of leaking future data.
    older_eligible = _versioned_point_run(
        pk=149,
        points=[[POINT_WEST.latitude, POINT_WEST.longitude]],
        values=np.full((1, 24), 5.0),
        map_version='(69,"(0,1)")',
        deferred=False,
    )
    held_qs: MagicMock = MagicMock(spec=QuerySet)
    held_qs.filter.return_value.order_by.return_value = [older_eligible]
    missing: set[date] = set()
    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(v2)):
        chosen = reads._choose_point_target([make_v1()], held_qs, DAY, POINT_WEST, missing)
    assert chosen is older_eligible
    assert "content" in chosen.__dict__
    assert not missing
    assert len(reads._point_cache) == 1

    # Row deleted before first fetch and absent on re-query returns `None` and leaves `missing`.
    reads._clear_point_cache()
    held_deleted: MagicMock = MagicMock(spec=QuerySet)
    held_deleted.filter.return_value.order_by.return_value = []
    with patch.object(reads, "_fetch_versioned_point_row", return_value=None):
        assert (
            reads._choose_point_target([make_v1()], held_deleted, DAY, POINT_WEST, missing) is None
        )
    assert not missing


def test_resolved_run_and_warm_target_refresh_branches() -> None:
    # 1. `_resolved_run` verifies deferred versioned rows before reading `content`.
    plain_deferred = _versioned_point_run(pk=170, map_version=None)
    assert reads._resolved_run(plain_deferred) is plain_deferred

    matched_deferred = _versioned_point_run(pk=171, values=np.full((1, 24), 12.0))
    with patch.object(
        reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(matched_deferred)
    ):
        resolved_same = reads._resolved_run(matched_deferred)
    assert resolved_same is matched_deferred
    assert "content" in matched_deferred.__dict__

    stale_deferred = _versioned_point_run(
        pk=172,
        points=[
            [POINT_WEST.latitude, POINT_WEST.longitude],
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
        ],
        values=np.vstack([np.full((1, 24), 12.0), np.full((1, 24), 34.0)]),
        map_version='(80,"(0,1)")',
    )
    newer_swapped = _versioned_point_run(
        pk=172,
        points=[
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
            [POINT_WEST.latitude, POINT_WEST.longitude],
        ],
        values=np.vstack([np.full((1, 24), 44.0), np.full((1, 24), 77.0)]),
        map_version='(81,"(0,2)")',
        deferred=False,
    )
    with patch.object(
        reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(newer_swapped)
    ):
        vals = reads.values_at_point(stale_deferred, POINT_WEST.latitude, POINT_WEST.longitude)
    assert vals is not None
    np.testing.assert_array_equal(vals, 77.0)

    deleted_deferred = _versioned_point_run(pk=173)
    with patch.object(reads, "_fetch_versioned_point_row", return_value=None):
        snap_deleted = reads._resolved_run(deleted_deferred)
    assert snap_deleted.content == b""

    # 2. `refresh_point_target` filters and scans loaded target candidates across target modes.
    fallback_loaded = _versioned_point_run(pk=174, values=np.full((1, 24), 5.0), deferred=False)
    corrupt_loaded = _versioned_point_run(pk=175, content=b"damaged", deferred=False)
    refresh_qs: MagicMock = MagicMock(spec=QuerySet)
    refresh_qs.filter.return_value.order_by.return_value = [corrupt_loaded, fallback_loaded]
    refresh_missing: set[date] = set()
    with patch.object(reads, "versioned_runs", return_value=refresh_qs):
        winner = reads.refresh_point_target(
            Source.WEATHERNEXT,
            DAY,
            NOW,
            POINT_WEST,
            include_bid=True,
            missing=refresh_missing,
        )
    assert winner is fallback_loaded
    assert refresh_missing == {DAY}

    empty_qs: MagicMock = MagicMock(spec=QuerySet)
    empty_qs.filter.return_value.order_by.return_value = [corrupt_loaded]
    with patch.object(reads, "versioned_runs", return_value=empty_qs):
        assert (
            reads.refresh_point_target(
                Source.WEATHERNEXT, DAY, NOW, POINT_WEST, include_today=True, missing=None
            )
            is None
        )

    # 3. `SourceReading._stored` warm-target verification: match, mismatch fallback, deletion,
    # no-fallback (`None`), and continuous change (`DamagedStoredDataError`).
    warm_same = _versioned_point_run(pk=180, values=np.full((1, 24), 15.0))
    loaded_same = _versioned_point_run(
        pk=180,
        values=np.full((1, 24), 15.0),
        sha256=warm_same.sha256,
        map_version=warm_same.row_version,
        deferred=False,
    )
    runs_same = [warm_same]
    centre_weather._attach_warm_target_refresh(
        warm_same,
        runs=runs_same,
        source=Source.WEATHERNEXT,
        day=DAY,
        known_at=NOW,
        place=POINT_WEST,
        include_bid=False,
        include_today=False,
        published_before=None,
        missing=None,
    )
    qs_same: MagicMock = MagicMock(spec=QuerySet)
    qs_same.filter.return_value.iterator.return_value = [loaded_same]
    with patch.object(centre_weather, "versioned_runs", return_value=qs_same):
        out_same = list(centre_weather.SourceReading(runs_same, WEST)._stored(runs_same))
    assert len(out_same) == 1
    assert "content" in warm_same.__dict__

    # Deleted warm target with no replacement yields empty and removes day from `runs`.
    warm_gone = _versioned_point_run(pk=181)
    runs_gone = [warm_gone]
    centre_weather._attach_warm_target_refresh(
        warm_gone,
        runs=runs_gone,
        source=Source.WEATHERNEXT,
        day=DAY,
        known_at=NOW,
        place=POINT_WEST,
        include_bid=False,
        include_today=False,
        published_before=None,
        missing=None,
    )
    qs_gone: MagicMock = MagicMock(spec=QuerySet)
    qs_gone.filter.return_value.iterator.return_value = []
    with (
        patch.object(centre_weather, "versioned_runs", return_value=qs_gone),
        patch.object(centre_weather, "refresh_point_target", return_value=None),
    ):
        assert list(centre_weather.SourceReading(runs_gone, WEST)._stored([warm_gone])) == []
    assert runs_gone == []

    # Refresh resolves `replacement` directly from its single-SELECT payload without a redundant
    # recheck query, keeping `runs` pins aligned with the decoded values.
    warm_recover = _versioned_point_run(pk=183, map_version='(90,"(0,1)")')
    fallback_v1 = _versioned_point_run(
        pk=184, values=np.full((1, 24), 7.0), map_version='(89,"(0,1)")', deferred=False
    )
    with patch.object(centre_weather, "runs_by_day", return_value={DAY: warm_recover}):
        chosen_reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
    assert "_warm_target_refresh" in warm_recover.__dict__
    with patch.object(centre_weather, "runs_by_day", return_value={DAY: fallback_v1}):
        loaded_reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
    assert "_warm_target_refresh" not in fallback_v1.__dict__
    assert type(loaded_reading) is centre_weather._ChosenReading

    # `_ReadingRuns` prevents cross-day sharing when either side carries a pending refresh hook,
    # while remaining equal to plain lists and to unguarded `_ReadingRuns` with identical elements.
    same_runs = chosen_reading.runs
    other_unguarded = centre_weather._ReadingRuns([warm_recover])
    plain_same = [warm_recover]
    unguarded_left = centre_weather._ReadingRuns([fallback_v1])
    unguarded_right = centre_weather._ReadingRuns([fallback_v1])
    unguarded_empty = centre_weather._ReadingRuns([])
    assert chosen_reading.runs == same_runs
    assert not operator.ne(chosen_reading.runs, same_runs)
    assert chosen_reading.runs != other_unguarded
    assert other_unguarded != chosen_reading.runs
    assert chosen_reading.runs == plain_same
    assert plain_same == chosen_reading.runs
    assert not operator.ne(chosen_reading.runs, plain_same)
    assert unguarded_left == unguarded_right
    assert unguarded_left != unguarded_empty

    qs_recover: MagicMock = MagicMock(spec=QuerySet)
    db_recover_v2 = _versioned_point_run(pk=183, map_version='(91,"(0,2)")', deferred=False)
    qs_recover.filter.return_value.iterator.return_value = [db_recover_v2]
    with (
        patch.object(centre_weather, "versioned_runs", return_value=qs_recover) as versioned_mock,
        patch.object(centre_weather, "refresh_point_target", return_value=fallback_v1),
    ):
        recovered = list(chosen_reading._stored(list(chosen_reading.runs)))
    assert versioned_mock.call_count == 1
    assert len(recovered) == 1
    np.testing.assert_array_equal(recovered[0][2], 7.0)
    assert chosen_reading.runs == [fallback_v1]
    assert reads._target_condition(DAY, include_bid=False, include_today=False) is not None


def test_same_at_every_shared_point_covers_errors_and_module_branches(
    pyracast_logs: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. `same_at_every_shared_point` preserves fetched `sha256` on stale snapshots (never equating
    # two stale deferred runs via `"" == ""`) and handles fast-SHA, shared-equal, and disjoint runs.
    stale_a = _versioned_point_run(pk=190, map_version='(10,"(0,1)")')
    stale_b = _versioned_point_run(pk=191, map_version='(10,"(0,2)")')
    fresh_a = _versioned_point_run(
        pk=190, values=np.full((1, 24), 7.0), map_version='(11,"(0,3)")', deferred=False
    )
    fresh_b = _versioned_point_run(
        pk=191, values=np.full((1, 24), 8.0), map_version='(11,"(0,4)")', deferred=False
    )
    with patch.object(
        reads,
        "_fetch_versioned_point_row",
        side_effect=lambda _db, pk: _fetched_tuple(fresh_a if pk == 190 else fresh_b),
    ):
        assert reads.same_at_every_shared_point(stale_a, stale_b) is False

    same_sha_copy = _versioned_point_run(
        pk=192, sha256=fresh_a.sha256, values=np.full((1, 24), 7.0), deferred=False
    )
    twice = [[POINT_WEST.latitude, POINT_WEST.longitude]] * 2
    diff_sha_equal_vals = _versioned_point_run(
        pk=193, points=twice, values=np.full((2, 24), 7.0), deferred=False
    )
    other_numbers = _versioned_point_run(
        pk=198, sha256="different-digest", values=np.full((1, 24), 7.0), deferred=False
    )
    disjoint_point = _versioned_point_run(
        pk=194,
        points=[[POINT_NORTH.latitude, POINT_NORTH.longitude]],
        values=np.full((1, 24), 7.0),
        deferred=False,
    )
    assert reads.same_at_every_shared_point(fresh_a, same_sha_copy) is True
    assert reads.same_at_every_shared_point(fresh_a, diff_sha_equal_vals) is True
    assert reads.same_at_every_shared_point(fresh_a, disjoint_point) is False
    with pytest.raises(ValuesError, match="not those that were read"):
        reads.same_at_every_shared_point(fresh_a, other_numbers)

    # 2. `covers` returns `False` on out-of-box `ValueError` and malformed-layout errors.
    grid = stored_run(WEST, ensemble_run(DAY), 0.5)
    grid.pk = 195
    assert reads.covers(grid, Point(89.0, 179.0)) is False
    broken_layout = _versioned_point_run(pk=196, deferred=False)
    broken_layout.layout = {}
    pyracast_logs.clear()
    assert reads.covers(broken_layout, POINT_WEST) is False
    assert "invalid_centre_layout run=196" in pyracast_logs.text

    # 3. `versioned_runs()` annotations, deterministic `_store_cached_point_index` overwrite,
    # and `runs_by_day` grid / `shared=False` selection branches.
    annotated_qs = reads.versioned_runs()
    assert {"_map_version", "_tx_has_writes"} <= set(annotated_qs.query.annotations)

    dup_key: reads.RunCacheKey = ("default:::pyracast", 197, "sha", "v1", "digest")
    idx_one = reads._pack_point_index(
        dup_key, {(POINT_WEST.latitude, POINT_WEST.longitude): 0}, np.full((1, 24), 1.0)
    )
    idx_two = reads._pack_point_index(
        dup_key,
        {
            (POINT_WEST.latitude, POINT_WEST.longitude): 0,
            (POINT_NORTH.latitude, POINT_NORTH.longitude): 1,
        },
        np.full((2, 24), 1.0),
    )
    reads._store_cached_point_index(dup_key, idx_one)
    reads._store_cached_point_index(dup_key, idx_two)
    assert reads._point_cache_totals.point_count == 2
    _assert_cache_accounting()

    grid_hist = stored_run(WEST, ensemble_run(YESTERDAY), 0.5)
    grid_hist.pk = 201
    grid_hist._state.db = "default"
    grid_hist.__dict__["_map_version"] = '(1,"(0,1)")'
    grid_dup = copy(grid_hist)
    grid_dup.pk = 202
    grid_out = stored_run(NORTH, ensemble_run(DAY), 0.5)
    grid_out.pk = 203
    grid_out.layout.update(
        latitudes={"first": 60, "step": 0.5, "count": 2},
        longitudes={"first": 60, "step": 0.5, "count": 2},
    )
    grid_target = stored_run(WEST, ensemble_run(DAY), 0.5)
    grid_target.pk = 204
    grid_target._state.db = "default"
    grid_target.__dict__["_map_version"] = '(1,"(0,2)")'
    qs_grid: MagicMock = MagicMock(spec=QuerySet)
    qs_grid.filter.return_value.filter.return_value.defer.return_value.order_by.return_value = [
        grid_hist,
        grid_dup,
        grid_out,
        grid_target,
    ]
    qs_grid.filter.return_value.defer.return_value.order_by.return_value = [grid_hist, grid_dup]
    with patch.object(reads, "versioned_runs", return_value=qs_grid):
        assert reads.runs_by_day(Source.ENSEMBLE, YESTERDAY, DAY, NOW, place=POINT_WEST) == {
            YESTERDAY: grid_hist,
            DAY: grid_target,
        }
        assert reads.runs_by_day(Source.ENSEMBLE, YESTERDAY, DAY, NOW, place=None) == {
            YESTERDAY: grid_hist
        }

    replay_bad = _versioned_point_run(pk=205, content=b"damaged", deferred=False)
    replay_good = _versioned_point_run(pk=206, deferred=False)
    qs_replay: MagicMock = MagicMock(spec=QuerySet)
    qs_replay.filter.return_value.filter.return_value.defer.return_value.order_by.return_value = [
        replay_bad,
        replay_good,
    ]
    replay_missing: set[date] = set()
    with patch.object(reads, "versioned_runs", return_value=qs_replay):
        assert reads.runs_by_day(
            Source.WEATHERNEXT,
            DAY,
            DAY,
            NOW,
            place=POINT_WEST,
            missing=replay_missing,
            shared=False,
        ) == {DAY: replay_good}
        assert (
            reads.runs_by_day(
                Source.WEATHERNEXT, DAY, DAY, NOW, place=POINT_NORTH, missing=None, shared=False
            )
            == {}
        )
        replay_chain = qs_replay.filter.return_value.filter.return_value.defer.return_value
        replay_chain.order_by.return_value = [replay_bad]
        assert (
            reads.runs_by_day(
                Source.WEATHERNEXT, DAY, DAY, NOW, place=POINT_WEST, missing=None, shared=False
            )
            == {}
        )
    assert replay_missing == {DAY}

    qs_point_shared: MagicMock = MagicMock(spec=QuerySet)
    qs_point_shared.filter.return_value.filter.return_value = qs_point_shared
    qs_point_shared.defer.return_value.order_by.return_value = []
    with patch.object(reads, "versioned_runs", return_value=qs_point_shared):
        assert reads.runs_by_day(Source.WEATHERNEXT, DAY, DAY, NOW, place=POINT_WEST) == {}

    # 4. `kept_light` MetOfficeLight sizing, duplicate-place idempotence, and byte-cap eviction.
    met_run_one = _versioned_point_run(pk=210, deferred=False)
    met_run_two = _versioned_point_run(pk=211, deferred=False)
    met_light = MetOfficeLight(np.full(15, 10.0), np.full(15, 5.0), True)
    with monkeypatch.context() as m:
        m.setattr(kept_light, "_MAX_BYTES", met_light.total.nbytes + met_light.direct.nbytes)
        kept_light.keep(met_run_one, {POINT_WEST: met_light})
        kept_light.keep(met_run_one, {POINT_WEST: met_light})
        assert kept_light.get(met_run_one, POINT_NORTH) is None
        assert kept_light.get(met_run_one, POINT_WEST) is met_light
        kept_light.keep(met_run_two, {POINT_WEST: met_light})
        assert kept_light.get(met_run_one, POINT_WEST) is None
        assert kept_light.get(met_run_two, POINT_WEST) is met_light

    # 5. `centre_weather` helpers: `sources_of`, `RecordedRuns`, `pins_of`, `_ChosenReading`,
    # `_at_the_plant` across sources/missing point, and `centre_weather` empty/populated mappings.
    assert centre_weather.sources_of("unknown-version") == ()
    assert Source.WEATHERNEXT not in centre_weather.sources_of("open-blend-v6")
    assert Source.WEATHERNEXT in centre_weather.sources_of("open-blend-v7")

    rec_wn = _versioned_point_run(pk=220, deferred=False)
    rec_cl = _versioned_point_run(pk=221, source=Source.CLOUD_LAYERS, deferred=False)
    qs_bulk: MagicMock = MagicMock(spec=QuerySet)
    qs_bulk.defer.return_value.in_bulk.return_value = {220: rec_wn, 221: rec_cl}
    with patch.object(centre_weather, "versioned_runs", return_value=qs_bulk):
        rec = RecordedRuns([220, 221], (Source.WEATHERNEXT, Source.CLOUD_LAYERS))
        assert rec.of(Source.WEATHERNEXT) == [rec_wn]
        assert rec.of(Source.ENSEMBLE) == []

    hist_pin = _versioned_point_run(pk=222, run_day=YESTERDAY, deferred=False)
    pins = centre_weather.pins_of([centre_weather.SourceReading([hist_pin, rec_wn], WEST)], DAY)
    assert pins["ids"] == [220, 222]
    target_map: Any = pins["target"]
    assert list(target_map) == ["weathernext"]

    # `_at_the_plant` for missing point (`None`), `ENSEMBLE`, and `MET_OFFICE`.
    assert _at_the_plant(reads.RunValues(rec_wn), POINT_NORTH) is None
    ens_loaded = stored_run(WEST, ensemble_run(DAY), 0.5)
    ens_loaded.pk = 223
    ens_loaded.layout.update(
        latitudes={"first": 38.5, "step": 0.5, "count": 3},
        longitudes={"first": 34.75, "step": 0.5, "count": 3},
        shape=[2, 4, 3, 3],
        per_unit=1,
    )
    ens_loaded.content = packed(np.full((2, 4, 3, 3), 14.0), 1)
    ens_loaded.sha256 = digest(ens_loaded.content)
    ens_val = _at_the_plant(reads.RunValues(ens_loaded), reads.place_in_run(ens_loaded, POINT_WEST))
    assert isinstance(ens_val, np.ndarray)
    np.testing.assert_array_equal(ens_val, 14.0)

    met_loaded = stored_run(WEST, morning_run(DAY), 0.5)
    met_loaded.pk = 224
    met_loaded.layout.update(
        latitudes={"first": 37.0, "step": 0.5, "count": 9},
        longitudes={"first": 33.0, "step": 0.5, "count": 9},
        light_is="at_the_stamp",
        shape=[2, 15, 9, 9],
        per_unit=1,
    )
    met_loaded.content = packed(np.full((2, 15, 9, 9), 18.0), 1)
    met_loaded.sha256 = digest(met_loaded.content)
    met_val = _at_the_plant(reads.RunValues(met_loaded), reads.place_in_run(met_loaded, POINT_WEST))
    assert isinstance(met_val, MetOfficeLight)

    # `SourceReading.by_day` (including missing point returning empty) and `_ChosenReading.by_day`
    # (covering warm hit, cold miss, valid neighbor, missing neighbor, and damaged neighbor coords).
    qs_sr: MagicMock = MagicMock(spec=QuerySet)
    qs_sr.filter.return_value.iterator.return_value = [rec_wn]
    with patch.object(centre_weather, "versioned_runs", return_value=qs_sr):
        assert DAY in centre_weather.SourceReading([rec_wn], WEST).by_day
    qs_sr.filter.return_value.iterator.return_value = [rec_wn]
    with patch.object(centre_weather, "versioned_runs", return_value=qs_sr):
        assert centre_weather.SourceReading([rec_wn], NORTH).by_day == {}

    chosen_two = _versioned_point_run(
        pk=225,
        points=[
            [POINT_WEST.latitude, POINT_WEST.longitude],
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
        ],
        values=np.vstack([np.full((1, 24), 12.0), np.full((1, 24), 24.0)]),
        deferred=False,
    )
    already_warm = _versioned_point_run(
        pk=226, run_day=YESTERDAY, values=np.full((1, 24), 9.0), deferred=False
    )
    kept_light.keep(already_warm, {POINT_WEST: np.full(24, 9.0)})
    fake_regions = MagicMock()
    fake_regions.filter.return_value.values_list.return_value = [
        (WEST.latitude, WEST.longitude),
        (NORTH.latitude, NORTH.longitude),
        (SOUTH_SITE.latitude, SOUTH_SITE.longitude),
        ("bad", 35.0),
    ]
    qs_chosen: MagicMock = MagicMock(spec=QuerySet)
    qs_chosen.filter.return_value.iterator.return_value = [already_warm, chosen_two]
    with (
        patch.object(Region.objects, "active", return_value=fake_regions),
        patch.object(centre_weather, "versioned_runs", return_value=qs_chosen),
    ):
        chosen_obj = centre_weather._ChosenReading([already_warm, chosen_two], WEST)
        first_map = chosen_obj.by_day
        assert set(first_map) == {YESTERDAY, DAY}
        warm_only = centre_weather._ChosenReading([already_warm, chosen_two], NORTH).by_day
        np.testing.assert_array_equal(warm_only[DAY], 24.0)

    cw_empty = centre_weather.centre_weather({})
    assert cw_empty.weathernext == {}
    cw_pop = centre_weather.centre_weather(
        {Source.WEATHERNEXT: centre_weather._ChosenReading([chosen_two], NORTH)}
    )
    np.testing.assert_array_equal(cw_pop.weathernext[DAY], 24.0)

    with patch.object(centre_weather, "runs_by_day", return_value={}) as cl_runs_by_day:
        empty_clouds = read_source(Source.CLOUD_LAYERS, WEST, YESTERDAY, DAY, known_at=NOW)
    assert cl_runs_by_day.call_args.args[1] == DAY
    assert empty_clouds.runs == []

    # `_replace_day_run` preserves other days while replacing or dropping the target day.
    day_list: list[CentreRun] = [already_warm, chosen_two]
    centre_weather._replace_day_run(day_list, DAY, rec_wn)
    assert day_list == [already_warm, rec_wn]
    centre_weather._replace_day_run(day_list, DAY, None)
    assert day_list == [already_warm]


def test_point_target_selection_and_single_select_fetcher_branches() -> None:
    row = _versioned_point_run(pk=160, deferred=False)
    mock_qs: MagicMock = MagicMock(spec=QuerySet)
    mock_qs.using.return_value.only.return_value.filter.return_value.first.side_effect = [row, None]
    with patch.object(reads, "versioned_runs", return_value=mock_qs):
        assert reads._fetch_versioned_point_row("default", 160) == _fetched_tuple(row)
        assert reads._fetch_versioned_point_row("default", 999) is None

    hist_skip = _versioned_point_run(
        pk=161, run_day=YESTERDAY, points=[[POINT_NORTH.latitude, POINT_NORTH.longitude]]
    )
    hist_win = _versioned_point_run(pk=162, run_day=YESTERDAY)
    hist_dup = _versioned_point_run(pk=163, run_day=YESTERDAY)
    target_skip = _versioned_point_run(
        pk=164, run_day=DAY, points=[[POINT_NORTH.latitude, POINT_NORTH.longitude]]
    )
    target_bad = _versioned_point_run(pk=165, run_day=DAY, content=b"damaged")
    target_win = _versioned_point_run(pk=166, run_day=DAY)

    held: MagicMock = MagicMock(spec=QuerySet)
    held.defer.return_value.order_by.return_value = [
        hist_skip,
        hist_win,
        hist_dup,
        target_skip,
        target_bad,
        target_win,
    ]
    by_pk = {item.pk: item for item in (target_bad, target_win)}
    missing: set[date] = set()
    with patch.object(
        reads, "_fetch_versioned_point_row", side_effect=lambda _db, pk: _fetched_tuple(by_pk[pk])
    ):
        selected = reads._select_point_runs_by_day(held, DAY, POINT_WEST, missing)
    assert selected == {YESTERDAY: hist_win, DAY: target_win}
    assert missing == {DAY}

    # Unreadable target with `missing=None` and no fallback, plus history-only (`target_runs=[]`).
    held_bad_only: MagicMock = MagicMock(spec=QuerySet)
    held_bad_only.defer.return_value.order_by.return_value = [target_bad]
    with patch.object(reads, "_fetch_versioned_point_row", return_value=_fetched_tuple(target_bad)):
        assert reads._select_point_runs_by_day(held_bad_only, DAY, POINT_WEST, None) == {}

    held_hist_only: MagicMock = MagicMock(spec=QuerySet)
    held_hist_only.defer.return_value.order_by.return_value = [hist_win]
    assert reads._select_point_runs_by_day(held_hist_only, DAY, POINT_WEST, missing) == {
        YESTERDAY: hist_win
    }


def _store_db_run(
    row: CentreRun, values: FloatArray, *, per_unit: Any = 1, keep_sha: bool = False
) -> CentreRun:
    prior_sha = row.sha256
    row.layout = {**row.layout, "shape": list(values.shape), "per_unit": per_unit}
    row.content = packed(values, 1)
    row.sha256 = prior_sha if keep_sha and prior_sha else digest(row.content)
    row.save()
    return row


@pytest.mark.django_db(transaction=True)
def test_pg_same_pk_same_sha_content_and_layout_mutations_invalidate_cache() -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    row.layout["points"] = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
    ]
    initial = np.vstack([np.full((1, 24), 20.0), np.full((1, 24), 80.0)])
    _store_db_run(row, initial)

    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY], 20.0
    )
    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, NORTH, DAY, DAY, known_at=NOW).by_day[DAY], 80.0
    )

    # 1. Same-PK, same-SHA `content` mutation is damage; with its own SHA it updates the values.
    replaced = packed(np.vstack([np.full((1, 24), 55.0), np.full((1, 24), 95.0)]), 1)
    CentreRun.objects.filter(pk=row.pk).update(content=replaced)
    assert not read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).runs
    CentreRun.objects.filter(pk=row.pk).update(sha256=digest(replaced))
    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY], 55.0
    )

    # 2. Same-PK, same-SHA point order mutation (`[WEST, NORTH]` -> `[NORTH, WEST]`).
    swapped_layout = {
        **row.layout,
        "points": [
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
            [POINT_WEST.latitude, POINT_WEST.longitude],
        ],
    }
    CentreRun.objects.filter(pk=row.pk).update(layout=swapped_layout)
    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY], 95.0
    )
    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, NORTH, DAY, DAY, known_at=NOW).by_day[DAY], 55.0
    )

    # 3. Same-PK, same-SHA `per_unit`, `shape`, and time-axis (`hours_end_utc`) mutations.
    scaled_layout = {**swapped_layout, "per_unit": 5}
    CentreRun.objects.filter(pk=row.pk).update(layout=scaled_layout)
    np.testing.assert_array_equal(
        read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY], 19.0
    )

    shifted_axis_layout = {**scaled_layout, "hours_end_utc": [0, *range(1, 24)]}
    CentreRun.objects.filter(pk=row.pk).update(layout=shifted_axis_layout)
    shifted = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
    assert np.isnan(shifted[23])
    np.testing.assert_array_equal(shifted[:23], 19.0)

    bad_shape_layout = {**scaled_layout, "shape": [2, 12]}
    CentreRun.objects.filter(pk=row.pk).update(layout=bad_shape_layout)
    assert not read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).runs


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_update_between_metadata_and_content_selects_never_mixes_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    row.layout["points"] = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
    ]
    _store_db_run(row, np.vstack([np.full((1, 24), 10.0), np.full((1, 24), 90.0)]))
    v1_version = reads.versioned_runs().get(pk=row.pk).row_version

    # Connection 2 swaps point order `[WEST, NORTH]` -> `[NORTH, WEST]` and replaces values
    # (`[44, 77]`) after Connection 1 has already loaded V1 metadata (`WEST` at index 0).
    # Pairing V1 layout with V2 content would return 44.0 instead of 77.0.
    swapped_content = packed(np.vstack([np.full((1, 24), 44.0), np.full((1, 24), 77.0)]), 1)
    swapped_layout = {
        **row.layout,
        "points": [
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
            [POINT_WEST.latitude, POINT_WEST.longitude],
        ],
    }

    def reader() -> FloatArray:
        reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
        light: FloatArray = reading.by_day[DAY]
        return light

    def concurrent_swap() -> None:
        CentreRun.objects.filter(pk=row.pk).update(
            layout=swapped_layout,
            content=swapped_content,
            sha256=digest(swapped_content),
        )

    observed, _ = paused_in(
        monkeypatch,
        reads,
        "_fetch_versioned_point_row",
        reader,
        concurrent_swap,
    )
    np.testing.assert_array_equal(observed, 77.0)
    assert len(reads._point_cache) == 1
    assert all(key[3] != v1_version for key in reads._point_cache)

    # Concurrent DELETE of a newer run between metadata and content SELECTs falls back to older run.
    CentreRun.objects.filter(pk=row.pk).delete()
    reads._clear_point_cache()
    dawn_spec, evening_spec = weathernext_runs(DAY)
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 31.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 62.0))
    missing: set[date] = set()

    def reader_with_missing() -> FloatArray:
        reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW, missing=missing)
        light: FloatArray = reading.by_day[DAY]
        return light

    fallback_light, _ = paused_in(
        monkeypatch,
        reads,
        "_fetch_versioned_point_row",
        reader_with_missing,
        lambda: CentreRun.objects.filter(pk=dawn.pk).delete(),
    )
    np.testing.assert_array_equal(fallback_light, 31.0)
    assert evening.pk is not None
    assert not missing


@pytest.mark.django_db(transaction=True)
def test_pg_atomic_rollback_never_leaks_uncommitted_runs_into_process_caches() -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    _store_db_run(row, np.full((1, 24), 30.0))

    with transaction.atomic():
        uncommitted = packed(np.full((1, 24), 99.0), 1)
        CentreRun.objects.filter(pk=row.pk).update(content=uncommitted, sha256=digest(uncommitted))
        reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
        np.testing.assert_array_equal(reading.by_day[DAY], 99.0)
        assert len(reads._point_cache) == 0
        assert len(kept_light._runs) == 0
        transaction.set_rollback(True)

    assert not connection.in_atomic_block
    committed_light = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
    np.testing.assert_array_equal(committed_light, 30.0)
    assert len(reads._point_cache) == 1
    assert len(kept_light._runs) == 1


@pytest.mark.django_db(transaction=True)
def test_pg_cross_tenant_coordinates_and_grid_boundary_plants_share_only_map_data() -> None:
    tenant_one = make_system(approved=True, label="one")
    tenant_two = make_system(approved=True, label="two")
    for system, name, site in (
        (tenant_one, "TenantOneWest", WEST),
        (tenant_two, "TenantTwoWest", WEST),
        (tenant_two, "TenantTwoEast", EAST),
        (tenant_two, "TenantTwoNorth", NORTH),
    ):
        region = submit_region(
            Member(system.member),
            system.tenant.pk,
            name=name,
            latitude=site.latitude,
            longitude=site.longitude,
        )
        set_review_status(region, RegionStatus.APPROVED, now=NOW)

    grid = stored_run(WEST, ensemble_run(DAY), 0.5)
    grid.layout.update(
        latitudes={"first": 37, "step": 0.5, "count": 9},
        longitudes={"first": 33, "step": 0.5, "count": 9},
    )
    cells = np.arange(81, dtype=float).reshape(9, 9)
    _store_db_run(grid, np.broadcast_to(cells, (5, 10, 9, 9)))

    met = stored_run(WEST, morning_run(DAY), 0.5)
    met.layout = grid.layout | {"light_is": "at_the_stamp"}
    _store_db_run(met, np.repeat(np.stack([cells, cells])[:, None], 15, axis=1))

    for spec in (cloud_run(DAY), weathernext_runs(DAY)[0]):
        pt_row = stored_run(WEST, spec, 0.5)
        pt_row.layout["points"] = [
            [POINT_WEST.latitude, POINT_WEST.longitude],
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
        ]
        first_pt = np.full(pt_row.layout["shape"], 35.0)
        _store_db_run(pt_row, np.concatenate([first_pt, first_pt + 20.0]))

    def forecast_weather(site: Site) -> Any:
        inputs = invented_plant((DAY,), 1, site=site)
        return Prepared(inputs, {"as_of": NOW.isoformat()}, {}, {}, 0).centre(DAY, "open-blend-v7")

    with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
        w_west = forecast_weather(WEST)
        cold_unpacks = unpack.call_count
        assert cold_unpacks == 6
        unpack.reset_mock()
        # Tenant 2's same-coordinate `WEST`, grid-boundary `EAST` (sharing rounded `(39.0, 35.25)`
        # across cells `40` vs `41`), and distinct `NORTH` (`(39.5, 35.5)`) unpack zero maps.
        w_west_two = forecast_weather(WEST)
        w_east = forecast_weather(EAST)
        w_north = forecast_weather(NORTH)
        unpack.assert_not_called()

    np.testing.assert_array_equal(w_west.ensemble[DAY], 40.0)
    np.testing.assert_array_equal(w_west_two.ensemble[DAY], 40.0)
    np.testing.assert_array_equal(w_east.ensemble[DAY], 41.0)
    np.testing.assert_array_equal(w_north.ensemble[DAY], 50.0)
    np.testing.assert_array_equal(w_west.weathernext[DAY], 35.0)
    np.testing.assert_array_equal(w_west_two.weathernext[DAY], 35.0)
    np.testing.assert_array_equal(w_east.weathernext[DAY], 35.0)
    np.testing.assert_array_equal(w_north.weathernext[DAY], 55.0)


@pytest.mark.django_db
def test_pg_an_emptied_target_run_counts_as_one_that_never_came() -> None:
    dawn_spec, evening_spec = weathernext_runs(DAY)
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 28.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 64.0))
    CentreRun.objects.filter(pk=dawn.pk).update(content=b"damaged")
    empty_damaged_run(dawn.pk)
    missing: set[date] = set()

    chosen = reads.runs_by_day(
        Source.WEATHERNEXT, DAY, DAY, NOW, place=POINT_WEST, missing=missing
    )[DAY]
    again = reads.refresh_point_target(Source.WEATHERNEXT, DAY, NOW, POINT_WEST, missing=missing)

    assert chosen == again == evening
    assert missing == set()


@pytest.mark.django_db(transaction=True)
def test_pg_newer_corrupt_target_run_falls_back_to_older_readable_run_and_fails_in_history() -> (
    None
):
    dawn_spec, evening_spec = weathernext_runs(DAY)
    assert isinstance(dawn_spec, Run)
    assert isinstance(evening_spec, Run)
    assert dawn_spec.starts_at > evening_spec.starts_at
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 28.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 64.0))
    committed_elsewhere(lambda: CentreRun.objects.filter(pk=dawn.pk).update(content=b"damaged"))

    missing: set[date] = set()
    target_reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW, missing=missing)
    assert [run.pk for run in target_reading.runs] == [evening.pk]
    assert missing == {DAY}
    np.testing.assert_array_equal(target_reading.by_day[DAY], 28.0)

    replay_missing: set[date] = set()
    replay_reading = read_source(
        Source.WEATHERNEXT,
        WEST,
        DAY,
        DAY,
        known_at=NOW,
        recorded=RecordedRuns([], ()),
        missing=replay_missing,
    )
    assert [run.pk for run in replay_reading.runs] == [evening.pk]
    assert replay_missing == {DAY}

    # When `DAY` becomes history for `TOMORROW`, damaged `dawn` is still selected in history and
    # raises `DamagedStoredDataError` upon decoding rather than being silently skipped.
    tomorrow_spec = weathernext_runs(TOMORROW)[0]
    tomorrow_row = _store_db_run(stored_run(WEST, tomorrow_spec, 0.5), np.full((1, 24), 50.0))
    later_now = NOW + timedelta(days=1)
    history_reading = read_source(Source.WEATHERNEXT, WEST, DAY, TOMORROW, known_at=later_now)
    assert [run.pk for run in history_reading.runs] == [dawn.pk, tomorrow_row.pk]
    with pytest.raises(DamagedStoredDataError):
        _ = history_reading.by_day


@pytest.mark.django_db(transaction=True)
def test_pg_live_issuance_centres_read_fills_both_caches_inside_limited_savepoint() -> None:
    days = (DAY - timedelta(days=2), YESTERDAY, DAY)
    for run_day in days:
        ens = stored_run(WEST, ensemble_run(run_day), 0.5)
        ens.save()
        met = stored_run(WEST, morning_run(run_day), 0.5)
        met.save()
        _store_db_run(stored_run(WEST, weathernext_runs(run_day)[0], 0.5), np.full((1, 24), 40.0))
    clouds = stored_run(WEST, cloud_run(DAY), 0.5)
    clouds.save()

    inputs = invented_plant((DAY,), 1, site=WEST)
    weather_site = WeatherSite(
        inputs.plant,
        PlantMethodFacts(),
        PlantCapacity(),
        NOW,
        Mode.PAID,
        "net_export",
    )
    configuration = PlantConfiguration()
    calc = Calculation("open-blend-v7")
    unpack_counts: list[int] = []

    for _ in range(3):
        prepared = Prepared(inputs, {"as_of": NOW.isoformat()}, {}, {}, 0)
        issuance = issue._Issuance(
            weather_site,
            configuration,
            prepared,
            lambda: 0.0,
            NOW,
            MethodIssueOrigin.LIVE,
        )
        with patch.object(reads, "unpacked", wraps=unpacked) as unpack:
            assert issuance.centres_read(calc, DAY) is True
            unpack_counts.append(unpack.call_count)

    assert unpack_counts == [12, 0, 0]
    assert len(reads._point_cache) == 2
    assert len(kept_light._runs) == 10


@pytest.mark.django_db(transaction=True)
def test_pg_warm_point_index_recovers_when_target_corrupts_and_keeps_pins_aligned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dawn_spec, evening_spec = weathernext_runs(DAY)
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 5.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 64.0))

    def new_prepared() -> Prepared:
        return Prepared(invented_plant((DAY,), 1, site=WEST), {"as_of": NOW.isoformat()}, {}, {}, 0)

    # Warm `_point_cache` via `centre_pins()` while keeping `kept_light` empty.
    warm_pins = new_prepared().centre_pins(DAY, "open-blend-v7")
    target_pins: Any = warm_pins["target"]
    assert target_pins["weathernext"]["id"] == dawn.pk
    assert len(reads._point_cache) == 1
    assert len(kept_light._runs) == 0

    # Corrupt `dawn` right after `runs_by_day` selects it from warm `_point_cache` and before
    # `SourceReading._stored` loads `content`.
    prepared = new_prepared()
    weather, _ = paused_in(
        monkeypatch,
        centre_weather.SourceReading,
        "_stored",
        lambda: prepared.centre(DAY, "open-blend-v7"),
        lambda: CentreRun.objects.filter(pk=dawn.pk).update(content=b"damaged"),
    )
    np.testing.assert_array_equal(weather.weathernext[DAY], 5.0)
    assert prepared.missing_points == {DAY}
    refreshed_pins: Any = prepared.centre_pins(DAY, "open-blend-v7")["target"]
    assert refreshed_pins["weathernext"]["id"] == evening.pk

    # A second concurrent update right after `refresh_point_target` loads V2 resolves V2 directly
    # without raising `DamagedStoredDataError` or splitting pins from decoded values.
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    _store_db_run(dawn, np.full((1, 24), 40.0))
    new_prepared().centre_pins(DAY, "open-blend-v7")
    assert len(kept_light._runs) == 0

    v2_bytes = packed(np.full((1, 24), 70.0), 1)
    v2_sha = digest(v2_bytes)
    v3_bytes = packed(np.full((1, 24), 88.0), 1)
    v3_sha = digest(v3_bytes)
    real_refresh = reads.refresh_point_target

    def mutating_refresh(*args: Any, **kwargs: Any) -> CentreRun | None:
        winner = real_refresh(*args, **kwargs)
        if winner is not None:
            committed_elsewhere(
                lambda: CentreRun.objects.filter(pk=winner.pk).update(
                    content=v3_bytes, sha256=v3_sha
                )
            )
        return winner

    monkeypatch.setattr(centre_weather, "refresh_point_target", mutating_refresh)
    aligned_prepared = new_prepared()
    aligned_weather, _ = paused_in(
        monkeypatch,
        centre_weather.SourceReading,
        "_stored",
        lambda: aligned_prepared.centre(DAY, "open-blend-v7"),
        lambda: CentreRun.objects.filter(pk=dawn.pk).update(content=v2_bytes, sha256=v2_sha),
    )
    np.testing.assert_array_equal(aligned_weather.weathernext[DAY], 70.0)
    aligned_pins: Any = aligned_prepared.centre_pins(DAY, "open-blend-v7")["target"]
    assert aligned_pins["weathernext"]["sha256"] == v2_sha

    # When both target runs corrupt before `centre()`, target day is recorded in `missing_points`
    # and omitted cleanly from both target weather and pins.
    monkeypatch.setattr(centre_weather, "refresh_point_target", real_refresh)
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    _store_db_run(dawn, np.full((1, 24), 40.0))
    new_prepared().centre_pins(DAY, "open-blend-v7")
    all_bad_prepared = new_prepared()
    empty_weather, _ = paused_in(
        monkeypatch,
        centre_weather.SourceReading,
        "_stored",
        lambda: all_bad_prepared.centre(DAY, "open-blend-v7"),
        lambda: CentreRun.objects.filter(pk__in=[dawn.pk, evening.pk]).update(content=b"damaged"),
    )
    assert DAY not in empty_weather.weathernext
    assert all_bad_prepared.missing_points == {DAY}
    empty_pins: Any = all_bad_prepared.centre_pins(DAY, "open-blend-v7")["target"]
    assert "weathernext" not in empty_pins


@pytest.mark.django_db(transaction=True)
def test_pg_cross_day_reading_never_drops_or_leaks_warm_target_refresh() -> None:
    dawn_spec, evening_spec = weathernext_runs(DAY)
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 5.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 64.0))
    inputs = invented_plant((DAY, TOMORROW), 1, site=WEST)

    for pin_order in ((TOMORROW, DAY), (DAY, TOMORROW)):
        reads._clear_point_cache()
        kept_light._runs.clear()
        kept_light._bytes = 0
        _store_db_run(dawn, np.full((1, 24), 64.0))
        # Warm `_point_cache` while keeping `kept_light` empty.
        Prepared(inputs, {"as_of": NOW.isoformat()}, {}, {}, 0).centre_pins(DAY, "open-blend-v7")

        prepared = Prepared(inputs, {"as_of": NOW.isoformat()}, {}, {}, 0)
        for pin_day in pin_order:
            prepared.centre_pins(pin_day, "open-blend-v7")

        CentreRun.objects.filter(pk=dawn.pk).update(content=b"damaged")
        today_weather = prepared.centre(DAY, "open-blend-v7")
        np.testing.assert_array_equal(today_weather.weathernext[DAY], 5.0)
        assert prepared.missing_points == {DAY}
        today_target: Any = prepared.centre_pins(DAY, "open-blend-v7")["target"]
        assert today_target["weathernext"]["id"] == evening.pk
        with pytest.raises(DamagedStoredDataError):
            prepared.centre(TOMORROW, "open-blend-v7")


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_update_moving_read_at_past_known_at_respects_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dawn_spec, evening_spec = weathernext_runs(DAY)
    evening = _store_db_run(stored_run(WEST, evening_spec, 0.5), np.full((1, 24), 5.0))
    dawn = _store_db_run(stored_run(WEST, dawn_spec, 0.5), np.full((1, 24), 10.0))
    future_content = packed(np.full((1, 24), 99.0), 1)

    def read_target() -> tuple[list[int], FloatArray]:
        reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
        light: FloatArray = reading.by_day[DAY]
        return [run.id for run in reading.runs], light

    def move_past_cutoff() -> None:
        CentreRun.objects.filter(pk=dawn.pk).update(
            content=future_content,
            sha256=digest(future_content),
            read_at=NOW + timedelta(hours=1),
        )

    (chosen_ids, light), _ = paused_in(
        monkeypatch,
        reads,
        "_fetch_versioned_point_row",
        read_target,
        move_past_cutoff,
    )
    assert chosen_ids == [evening.id]
    np.testing.assert_array_equal(light, 5.0)


@pytest.mark.django_db(transaction=True)
def test_pg_selected_run_never_pairs_old_layout_with_newer_swapped_content() -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    row.layout["points"] = [
        [POINT_WEST.latitude, POINT_WEST.longitude],
        [POINT_NORTH.latitude, POINT_NORTH.longitude],
    ]
    _store_db_run(row, np.vstack([np.full((1, 24), 12.0), np.full((1, 24), 34.0)]))

    cold_run = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).runs[0]
    warm_run = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).runs[0]
    assert "content" in cold_run.__dict__
    assert "content" not in warm_run.__dict__

    swapped_content = packed(np.vstack([np.full((1, 24), 44.0), np.full((1, 24), 77.0)]), 1)
    swapped_layout = {
        **row.layout,
        "points": [
            [POINT_NORTH.latitude, POINT_NORTH.longitude],
            [POINT_WEST.latitude, POINT_WEST.longitude],
        ],
    }
    CentreRun.objects.filter(pk=row.pk).update(
        layout=swapped_layout,
        content=swapped_content,
        sha256=digest(swapped_content),
    )

    cold_vals = reads.values_at_point(cold_run, POINT_WEST.latitude, POINT_WEST.longitude)
    warm_vals = reads.values_at_point(warm_run, POINT_WEST.latitude, POINT_WEST.longitude)
    assert cold_vals is not None
    assert warm_vals is not None
    # Cold selection holds its verified `[12, 34]` snapshot; warm deferred selection verifies row
    # version and reads consistent `[NORTH=44, WEST=77]` — neither ever returns neighbor `44.0`.
    np.testing.assert_array_equal(cold_vals, 12.0)
    np.testing.assert_array_equal(warm_vals, 77.0)


@pytest.mark.django_db(transaction=True)
def test_pg_huge_corrupt_neighbor_coordinate_does_not_block_valid_plant() -> None:
    row = stored_run(WEST, weathernext_runs(DAY)[0], 0.5)
    row.layout["points"] = [
        [10**400, 35.25],
        [POINT_WEST.latitude, POINT_WEST.longitude],
    ]
    _store_db_run(row, np.vstack([np.full((1, 24), 10.0), np.full((1, 24), 45.0)]))

    light = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
    np.testing.assert_array_equal(light, 45.0)
    assert len(reads._point_cache) == 0


@pytest.mark.django_db(transaction=True)
def test_pg_refresh_from_db_adding_state_and_manual_autocommit_isolation() -> None:
    row = _store_db_run(stored_run(WEST, weathernext_runs(DAY)[0], 0.5), np.full((1, 24), 21.0))
    reading = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW)
    selected = reading.runs[0]
    np.testing.assert_array_equal(reading.by_day[DAY], 21.0)
    queried = reads.versioned_runs().defer("content").get(pk=row.pk)

    adding_clone = copy(selected)
    adding_clone._state.adding = True
    assert reads.run_cache_key(adding_clone) is None

    # Same-SHA content-only corruption followed by `refresh_from_db()` on both stamped `selected`
    # and unstamped `versioned_runs().get()` never reuses stale `_point_cache` or `kept_light`.
    unstamped_loaded = reads.versioned_runs().get(pk=row.pk)
    CentreRun.objects.filter(pk=row.pk).update(content=b"damaged")
    selected.refresh_from_db()
    unstamped_loaded.refresh_from_db()
    for content_refreshed in (selected, unstamped_loaded):
        assert reads.run_cache_key(content_refreshed) is None
        assert reads._readable(content_refreshed, POINT_WEST) is False
        assert kept_light.get(content_refreshed, POINT_WEST) is None

    # Same-SHA point replacement followed by `refresh_from_db()` leaves `_map_version` untouched in
    # `__dict__`, yet neither `covers`, `_readable`, nor `kept_light` reuses the stale V1 cache.
    _store_db_run(row, np.full((1, 24), 21.0))
    selected = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).runs[0]
    north_only = {**row.layout, "points": [[POINT_NORTH.latitude, POINT_NORTH.longitude]]}
    CentreRun.objects.filter(pk=row.pk).update(layout=north_only)
    selected.refresh_from_db()
    queried.refresh_from_db()
    for refreshed in (selected, queried):
        assert reads.covers(refreshed, POINT_WEST) is False
        assert reads._readable(refreshed, POINT_WEST) is False
        assert kept_light.get(refreshed, POINT_WEST) is None

    # Manual `transaction.set_autocommit(False)` keeps `in_atomic_block=False`; uncommitted values
    # must never be published to `_point_cache` or `kept_light` or leak to another thread.
    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    _store_db_run(row, np.full((1, 24), 10.0))

    transaction.set_autocommit(False)
    try:
        assert not connection.in_atomic_block
        assert not connection.get_autocommit()
        uncommitted = packed(np.full((1, 24), 99.0), 1)
        CentreRun.objects.filter(pk=row.pk).update(content=uncommitted, sha256=digest(uncommitted))
        own_light = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
        np.testing.assert_array_equal(own_light, 99.0)
        assert len(reads._point_cache) == 0
        assert len(kept_light._runs) == 0
        outside = committed_elsewhere(
            lambda: read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
        )
        np.testing.assert_array_equal(outside, 10.0)
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)

    reads._clear_point_cache()
    kept_light._runs.clear()
    kept_light._bytes = 0
    after_rollback = read_source(Source.WEATHERNEXT, WEST, DAY, DAY, known_at=NOW).by_day[DAY]
    np.testing.assert_array_equal(after_rollback, 10.0)
    assert len(reads._point_cache) == 1
    assert len(kept_light._runs) == 1


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_pg_six_concurrent_readers_two_aliases_and_150_versions_respect_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coords = [(38.0 + idx * 0.1, 34.0) for idx in range(6)]
    pts = [[lat, lon] for lat, lon in coords]
    multi = stored_run(Site(coords[0][0], coords[0][1], 500), weathernext_runs(DAY)[0], 0.5)
    multi.layout["points"] = pts
    expected_rows = np.vstack([np.full((1, 24), 10.0 * (idx + 1)) for idx in range(6)])
    _store_db_run(multi, expected_rows)

    barrier = Barrier(6, timeout=20)

    def read_site(idx: int) -> FloatArray:
        try:
            barrier.wait()
            lat, lon = coords[idx]
            site = Site(lat, lon, 500)
            light: FloatArray = read_source(
                Source.WEATHERNEXT, site, DAY, DAY, known_at=NOW
            ).by_day[DAY]
            return light
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(read_site, range(6)))
    for idx, light in enumerate(results):
        np.testing.assert_array_equal(light, 10.0 * (idx + 1))
    _assert_cache_accounting()

    # Real reads from two configured PostgreSQL aliases (`default` vs `auth_cache`) stay separate.
    reads._clear_point_cache()
    via_default = reads.versioned_runs().using("default").defer("content").get(pk=multi.pk)
    via_auth = reads.versioned_runs().using("auth_cache").defer("content").get(pk=multi.pk)
    reads.stamp_versioned_run(via_default)
    reads.stamp_versioned_run(via_auth)
    assert reads._readable(via_default, Point(*coords[0])) is True
    assert reads._readable(via_auth, Point(*coords[0])) is True
    assert len(reads._point_cache) == 2

    # 150 sequential physical `(xmin, ctid)` updates keep `_point_cache` strictly bounded at 4 runs.
    reads._clear_point_cache()
    single = _store_db_run(
        stored_run(WEST, weathernext_runs(YESTERDAY)[0], 0.5), np.full((1, 24), 1.0)
    )
    monkeypatch.setattr(reads, "_POINT_CACHE_MAX_RUNS", 4)
    for step in range(1, 151):
        updated_bytes = packed(np.full((1, 24), float(step)), 1)
        CentreRun.objects.filter(pk=single.pk).update(
            content=updated_bytes, sha256=digest(updated_bytes)
        )
        light = read_source(Source.WEATHERNEXT, WEST, YESTERDAY, YESTERDAY, known_at=NOW).by_day[
            YESTERDAY
        ]
        np.testing.assert_array_equal(light, float(step))
        assert len(reads._point_cache) <= 4
    assert len(reads._point_cache) == 4
    _assert_cache_accounting()
