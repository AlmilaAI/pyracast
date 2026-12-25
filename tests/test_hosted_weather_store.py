import hashlib
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta, timezone
from decimal import Decimal
from threading import Barrier
from typing import TYPE_CHECKING, Any, Literal

import httpx
import pytest
from django.db import IntegrityError, connection, connections, transaction
from psycopg import sql

from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest, fetch_run
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point
from tests.support.hosted_weather import (
    FIXED_DAY,
    POINT,
    RUN,
    read_answer,
    recorded_history,
    refuse_socket,
    seed_hosted_runs,
)
from tests.support.openmeteo import clock, recorded

if TYPE_CHECKING:
    from pyracast.hosted_weather.plan import HistoryItem


@pytest.fixture(autouse=True)
def no_provider_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)


@pytest.fixture
def single_run() -> tuple[HistoryItem, ModelSeries]:
    from pyracast.hosted_weather.plan import HistoryItem

    model = Model.ECMWF_IFS025
    window = HourWindow(RUN, RUN + timedelta(hours=72))
    item = HistoryItem(model, "single_run", RUN, window)
    series = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        RUN,
        window,
        now=clock,
        transport=httpx.MockTransport(recorded_history),
    )
    assert isinstance(series, ModelSeries)
    return item, series


@pytest.mark.django_db(transaction=True)
def test_named_run_stores_exact_values_grid_and_canonical_digest(
    single_run: tuple[HistoryItem, ModelSeries],
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    item, series = single_run
    assert store_series(item, series, POINT) == "stored"
    row = HostedRun.objects.get()
    answer = read_answer("run-ecmwf_ifs025-2026-11-29T0000")
    hourly = answer["hourly"]
    arrays = {
        target: [None if value is None else float(value) for value in hourly[source][1:]]
        for target, source in {
            "ghi": "shortwave_radiation",
            "dni": "direct_normal_irradiance",
            "dhi": "diffuse_radiation",
            "temperature_2m": "temperature_2m",
            "wind_speed_10m": "wind_speed_10m",
        }.items()
    }
    canonical = {
        "model": "ecmwf_ifs025",
        "kind": "single_run",
        "mode": "free",
        "latitude": "39.00",
        "longitude": "35.00",
        "run_time": "2026-11-29T00:00:00+00:00",
        "first_hour": "2026-11-29T00:00:00+00:00",
        **arrays,
    }
    assert (
        row.sha256
        == hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )
    assert row.first_hour == row.run_time == RUN
    assert row.hour_count == 72
    assert row.fetched_at == clock()
    assert (row.latitude, row.longitude) == (Decimal("39.00"), Decimal("35.00"))
    assert (row.cell_latitude, row.cell_longitude, row.elevation_m) == (
        answer["latitude"],
        answer["longitude"],
        answer["elevation"],
    )
    assert row.ghi[0] is None
    assert row.ghi[1] == 0
    assert {name: getattr(row, name) for name in arrays} == arrays
    record = series.requests[0]
    assert row.request == {
        "endpoint": "single_runs",
        "host": "single-runs-api.open-meteo.com",
        "path": "/v1/forecast",
        "params": [list(pair) for pair in record.params],
        "call_weight": 1.0,
    }


@pytest.mark.parametrize("timestamp", ["run_time", "first_hour"])
def test_row_digest_uses_utc_for_aware_timestamps(
    single_run: tuple[HistoryItem, ModelSeries], timestamp: Literal["run_time", "first_hour"]
) -> None:
    from pyracast.hosted_weather.rows import row_sha256, row_values

    values = row_values(*single_run)
    digest = row_sha256(values)
    values[timestamp] = RUN.astimezone(timezone(timedelta(hours=3)))
    assert row_sha256(values) == digest


@pytest.mark.parametrize("timestamp", ["run_time", "first_hour"])
def test_row_digest_rejects_naive_timestamps(
    single_run: tuple[HistoryItem, ModelSeries], timestamp: Literal["run_time", "first_hour"]
) -> None:
    from pyracast.hosted_weather.rows import row_sha256, row_values

    values = row_values(*single_run)
    values[timestamp] = RUN.replace(tzinfo=None)
    with pytest.raises(ValueError, match="timezone-aware timestamps"):
        row_sha256(values)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("lead", "kind"), [(1, "fixed_24h"), (2, "fixed_48h")])
def test_fixed_lead_stores_a_utc_day_without_an_initialization(
    lead: int,
    kind: Literal["fixed_24h", "fixed_48h"],
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.plan import HistoryItem
    from pyracast.hosted_weather.store import store_series

    model = Model.ICON_GLOBAL
    window = HourWindow(FIXED_DAY, FIXED_DAY + timedelta(days=1))
    item = HistoryItem(model, kind, None, window)
    series = fetch_by_lead(
        access_for("", production=False),
        model,
        POINT,
        window,
        lead,
        now=clock,
        transport=httpx.MockTransport(recorded_history),
    )
    assert store_series(item, series, POINT) == "stored"
    row = HostedRun.objects.get()
    answer = read_answer(f"lead-{lead}-icon_global")
    assert row.kind == kind
    assert row.run_time is None
    assert row.first_hour == FIXED_DAY
    assert row.hour_count == 24
    assert row.wind_speed_10m == answer["hourly"][f"wind_speed_10m_previous_day{lead}"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("mismatch", ["window", "run", "model", "lead", "mode", "point", "newest"])
def test_storage_refuses_a_series_from_a_different_request(
    single_run: tuple[HistoryItem, ModelSeries],
    mismatch: str,
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import SeriesMismatch, store_series

    item, series = single_run
    point = POINT
    if mismatch == "window":
        series = replace(series, window=HourWindow(RUN, RUN + timedelta(days=1)))
    elif mismatch == "run":
        series = replace(series, run=RUN - timedelta(hours=6))
    elif mismatch == "model":
        series = replace(series, model=Model.ICON_GLOBAL)
    elif mismatch == "lead":
        series = replace(series, lead_days=1)
    elif mismatch == "mode":
        series = replace(series, mode=Mode.PAID)
    elif mismatch == "point":
        point = Point(39.01, 35)
    else:
        start = RUN + timedelta(days=1, hours=12)
        newest = fetch_newest(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            HourWindow(start, start + timedelta(days=2)),
            now=clock,
            transport=httpx.MockTransport(recorded),
        )
        assert isinstance(newest, ModelSeries)
        series = newest
        item = replace(item, model=series.model, window=series.window)
    with pytest.raises(SeriesMismatch):
        store_series(item, series, point)
    assert not HostedRun.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("override", "constraint"),
    [
        ("model = 'other'", "model"),
        ("kind = 'other'", "kind"),
        ("mode = 'fake'", "mode"),
        ("latitude = 91", "latitude"),
        ("longitude = -181", "longitude"),
        ("run_time = NULL", "shape"),
        ("run_time = run_time + interval '1 hour'", "shape"),
        (
            "hour_count = 24, ghi = ghi[1:24], dni = dni[1:24], dhi = dhi[1:24], "
            "temperature_2m = temperature_2m[1:24], wind_speed_10m = wind_speed_10m[1:24]",
            "shape",
        ),
        ("kind = 'fixed_24h'", "shape"),
        ("kind = 'fixed_24h', run_time = NULL", "shape"),
        (
            "first_hour = first_hour + interval '1 minute', "
            "run_time = run_time + interval '1 minute'",
            "cycle",
        ),
        (
            "first_hour = first_hour + interval '1 hour', run_time = run_time + interval '1 hour'",
            "cycle",
        ),
        (
            "first_hour = first_hour + interval '6 hours', kind = 'fixed_24h', "
            "run_time = NULL, hour_count = 24, ghi = ghi[1:24], dni = dni[1:24], dhi = dhi[1:24], "
            "temperature_2m = temperature_2m[1:24], wind_speed_10m = wind_speed_10m[1:24]",
            "cycle",
        ),
        ("ghi = ghi[1:71]", "ghi"),
        ("dni = dni[1:71]", "dni"),
        ("dhi = dhi[1:71]", "dhi"),
        ("temperature_2m = temperature_2m[1:71]", "temperature_2m"),
        ("wind_speed_10m = wind_speed_10m[1:71]", "wind_speed_10m"),
        ("dni = array_fill(0.0::double precision, ARRAY[8, 9])", "dni"),
        ("ghi = array_fill(0.0::double precision, ARRAY[72], ARRAY[0])", "ghi"),
        ("""request = '{"params":[["apikey","sentinel"]]}'""", "request"),
        ("sha256 = 'short'", "sha256"),
        ("version = 0", "version"),
        (
            "first_hour = first_hour + interval '1 day', kind = 'fixed_24h', "
            "run_time = NULL, version = 2, hour_count = 24, ghi = ghi[1:24], "
            "dni = dni[1:24], dhi = dhi[1:24], temperature_2m = temperature_2m[1:24], "
            "wind_speed_10m = wind_speed_10m[1:24]",
            "version",
        ),
    ],
)
def test_postgresql_rejects_invalid_inserted_rows(
    single_run: tuple[HistoryItem, ModelSeries],
    override: str,
    constraint: str,
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    assert store_series(*single_run, POINT) == "stored"
    row = HostedRun.objects.get()
    columns = [
        field.column
        for field in HostedRun._meta.concrete_fields
        if field.column is not None and field.name != "id"
    ]
    sql_names = sql.SQL(", ").join(map(sql.Identifier, columns))
    with connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE weather_candidate (LIKE hosted_weather_hostedrun)")
        cursor.execute(
            "INSERT INTO weather_candidate SELECT * FROM hosted_weather_hostedrun WHERE id = %s",
            [row.pk],
        )
        cursor.execute(sql.SQL("UPDATE weather_candidate SET {}").format(sql.SQL(override)))
        with (
            pytest.raises(IntegrityError, match=rf"hostedrun_{constraint}_chk"),
            transaction.atomic(),
        ):
            cursor.execute(
                sql.SQL(
                    "INSERT INTO hosted_weather_hostedrun ({0}) SELECT {0} FROM weather_candidate"
                ).format(sql_names)
            )
    assert HostedRun.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_stored_runs_cannot_be_updated_or_deleted(
    single_run: tuple[HistoryItem, ModelSeries],
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    assert store_series(*single_run, POINT) == "stored"
    row = HostedRun.objects.get()
    selected = HostedRun.objects.filter(pk=row.pk)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        selected.update(elevation_m=0)
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        selected.delete()
    for statement in [
        "UPDATE hosted_weather_hostedrun SET elevation_m = 0 WHERE id = %s",
        "DELETE FROM hosted_weather_hostedrun WHERE id = %s",
    ]:
        with (
            pytest.raises(IntegrityError, match="immutable"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(statement, [row.pk])
    assert selected.values_list("elevation_m", "sha256").get() == (row.elevation_m, row.sha256)


@pytest.mark.django_db(transaction=True)
def test_named_run_versions_are_stored_as_distinct_immutable_rows(
    single_run: tuple[HistoryItem, ModelSeries],
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    item, series = single_run
    assert store_series(item, series, POINT) == "stored"
    first = HostedRun.objects.get()
    original = (first.pk, first.sha256, first.fetched_at)
    acquired = first.fetched_at + timedelta(hours=1)
    (request,) = series.requests
    refreshed = replace(
        series, requests=(replace(request, fetched_at=acquired, received_at=acquired),)
    )

    assert store_series(item, refreshed, POINT, version=2) == "stored"

    first, second = HostedRun.objects.order_by("version")
    assert (first.version, second.version) == (1, 2)
    assert (first.pk, first.sha256, first.fetched_at) == original
    assert second.pk != first.pk
    assert second.sha256 == first.sha256
    assert second.fetched_at == acquired


@pytest.mark.django_db(transaction=True)
def test_the_same_run_version_cannot_be_inserted_twice(
    single_run: tuple[HistoryItem, ModelSeries],
) -> None:
    from pyracast.hosted_weather.models import RUN_UNIQUE, HostedRun
    from pyracast.hosted_weather.store import store_series

    assert store_series(*single_run, POINT) == "stored"
    original = HostedRun.objects.get()
    values = {
        field.attname: getattr(original, field.attname)
        for field in HostedRun._meta.concrete_fields
        if not field.primary_key
    }
    with pytest.raises(IntegrityError, match=RUN_UNIQUE), transaction.atomic():
        HostedRun.objects.create(**values)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("version", [1, 2])
def test_concurrent_inserts_report_one_stored_and_one_held(
    single_run: tuple[HistoryItem, ModelSeries], version: int
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    barrier = Barrier(2, timeout=10)
    if version == 2:
        assert store_series(*single_run, POINT) == "stored"

    def insert() -> tuple[int, str]:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                pid: Any = cursor.fetchone()[0]
            barrier.wait()
            if version == 1:
                return pid, store_series(*single_run, POINT)
            return pid, store_series(*single_run, POINT, version=version)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda _: insert(), range(2)))
    assert len({pid for pid, _ in results}) == 2
    assert sorted(state for _, state in results) == ["held", "stored"]
    assert HostedRun.objects.count() == version


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("latitude", ["bad", "39.001"])
def test_storage_refuses_invalid_or_unrounded_request_coordinates(
    single_run: tuple[HistoryItem, ModelSeries], latitude: str
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import SeriesMismatch, store_series

    item, series = single_run
    (record,) = series.requests
    params = dict(record.params) | {"latitude": latitude}
    series = replace(series, requests=(replace(record, params=tuple(params.items())),))

    with pytest.raises(SeriesMismatch, match="point"):
        store_series(item, series, POINT)
    assert not HostedRun.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_storage_propagates_other_database_constraint_failures(
    single_run: tuple[HistoryItem, ModelSeries],
) -> None:
    from pyracast.hosted_weather.models import HostedRun
    from pyracast.hosted_weather.store import store_series

    item, series = single_run
    window = HourWindow(RUN, RUN + timedelta(hours=24))
    with pytest.raises(IntegrityError, match="hostedrun_shape_chk"):
        store_series(
            replace(item, window=window),
            replace(
                series,
                window=window,
                hours=series.hours[:24],
                requests=(
                    replace(
                        series.requests[0],
                        params=tuple(
                            (k, "25" if k == "forecast_hours" else v)
                            for k, v in series.requests[0].params
                        ),
                    ),
                ),
            ),
            POINT,
        )
    assert not HostedRun.objects.exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("models", "gfs_global"),
        ("latitude", "-0.0"),
        ("latitude", "40.0049996"),
        ("cell_selection", "nearest"),
        ("elevation", "1000"),
        ("wind_speed_unit", "kmh"),
    ],
)
def test_wire_contract_rejects_ambiguous_or_altered_parameters(
    single_run: tuple[HistoryItem, ModelSeries], key: str, value: str
) -> None:
    from pyracast.hosted_weather.store import SeriesMismatch, store_series

    item, series = single_run
    record = series.requests[0]
    kept = tuple(pair for pair in record.params if key == "models" or pair[0] != key)
    altered = replace(record, params=((key, value), *kept))
    point = Point(float(value), POINT.longitude) if key == "latitude" else POINT
    with pytest.raises(SeriesMismatch):
        store_series(item, replace(series, requests=(altered,)), point)


@pytest.mark.django_db
def test_seeded_runs_hold_the_numbers_and_gaps_they_were_given() -> None:
    from pyracast.hosted_weather.models import HostedRun, HostedRunEvidence

    gapped = [0.1 + hour / 3 for hour in range(23)] + [None]
    full = [15.0] * 24
    run = HostedRun(
        model=Model.ICON_GLOBAL,
        kind="fixed_24h",
        first_hour=FIXED_DAY,
        hour_count=24,
        latitude=POINT.latitude,
        longitude=POINT.longitude,
        mode="paid",
        cell_latitude=POINT.latitude,
        cell_longitude=POINT.longitude,
        elevation_m=1000,
        ghi=full,
        dni=gapped,
        dhi=full,
        temperature_2m=full,
        wind_speed_10m=full,
        request={},
        fetched_at=FIXED_DAY + timedelta(days=9),
        sha256="0" * 64,
    )

    seed_hosted_runs([run])

    assert (run.ghi, run.dni) == (full, gapped)
    stored = HostedRun.objects.get(pk=run.pk)
    assert (stored.ghi, stored.dni, stored.dhi) == (full, gapped, full)
    assert HostedRunEvidence.objects.filter(run=stored).exists()
# Run once beside this change.
