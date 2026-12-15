from collections.abc import Callable
from datetime import datetime

import httpx

from .access import Access
from .client import FIXED_PARAMS, FORECAST_PATH, Endpoint, RequestRecord, get_json, open_client
from .series import (
    HOUR,
    VARIABLES,
    GridCell,
    HourValues,
    HourWindow,
    Missing,
    Model,
    ModelRun,
    ModelSeries,
    Point,
    compare_runs,
    decode_forecast,
    decode_metadata,
    stamp,
    validate_hour_count,
    validate_utc_hour,
)

type _Weather = tuple[GridCell, tuple[HourValues, ...], tuple[Missing, ...]]
type _Observation = tuple[datetime | None, datetime | None]


def fetch_newest(
    access: Access,
    model: Model,
    point: Point,
    window: HourWindow,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
) -> ModelSeries:
    with open_client(transport) as client:
        before, before_requests = _metadata(client, access, model, now)
        weather, record = _weather(client, access, Endpoint.FORECAST, model, point, window, now)
        after, after_requests = _metadata(client, access, model, now)
    runs = tuple(compare_runs(domain, before[domain], after[domain]) for domain in model.domains)
    return _series(
        access, model, window, weather, (*before_requests, record, *after_requests), runs=runs
    )


def fetch_by_lead(
    access: Access,
    model: Model,
    point: Point,
    window: HourWindow,
    lead_days: int,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    before_send: Callable[[], None] | None = None,
) -> ModelSeries:
    if type(lead_days) is not int or not 1 <= lead_days <= 7:
        raise ValueError("The forecast lead must be between 1 and 7 days.")
    with open_client(transport, before_send=before_send) as client:
        weather, record = _weather(
            client,
            access,
            Endpoint.PREVIOUS_RUNS,
            model,
            point,
            window,
            now,
            suffix=f"_previous_day{lead_days}",
        )
    return _series(access, model, window, weather, (record,), lead_days=lead_days)


def fetch_run(
    access: Access,
    model: Model,
    point: Point,
    run: datetime,
    window: HourWindow,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    before_send: Callable[[], None] | None = None,
) -> ModelSeries:
    validate_utc_hour(run)
    if run > window.start:
        raise ValueError("The run must start at or before the first requested hour.")
    validate_hour_count((window.end - run) // HOUR + 1)
    with open_client(transport, before_send=before_send) as client:
        weather, record = _weather(
            client, access, Endpoint.SINGLE_RUNS, model, point, window, now, run=run
        )
    return _series(access, model, window, weather, (record,), run=run)


def _metadata(
    client: httpx.Client, access: Access, model: Model, now: Callable[[], datetime]
) -> tuple[dict[str, _Observation], tuple[RequestRecord, ...]]:
    observations = {}
    requests = []
    for domain in model.domains:
        payload, record = get_json(
            client, access, Endpoint.FORECAST, f"/data/{domain}/static/meta.json", (), now
        )
        observations[domain] = decode_metadata(payload)
        requests.append(record)
    return observations, tuple(requests)


def weather_parameters(
    model: Model, point: Point, window: HourWindow, *, suffix: str, run: datetime | None
) -> tuple[datetime, tuple[tuple[str, str], ...]]:
    if run is None:
        first_stamp = window.start + HOUR
        time_params = (("start_hour", stamp(first_stamp)), ("end_hour", stamp(window.end)))
    else:
        first_stamp = run
        time_params = (("run", stamp(run)), ("forecast_hours", str((window.end - run) // HOUR + 1)))
    params = (
        ("latitude", str(float(point.latitude))),
        ("longitude", str(float(point.longitude))),
        ("models", model.value),
        ("hourly", ",".join(f"{variable}{suffix}" for variable in VARIABLES)),
        *FIXED_PARAMS,
        *time_params,
    )
    return first_stamp, params


def _weather(
    client: httpx.Client,
    access: Access,
    endpoint: Endpoint,
    model: Model,
    point: Point,
    window: HourWindow,
    now: Callable[[], datetime],
    *,
    suffix: str = "",
    run: datetime | None = None,
) -> tuple[_Weather, RequestRecord]:
    first_stamp, params = weather_parameters(model, point, window, suffix=suffix, run=run)
    payload, record = get_json(
        client,
        access,
        endpoint,
        FORECAST_PATH,
        params,
        now,
        expected_run_absence=(model.run_refusal_domains, run) if run else None,
    )
    return decode_forecast(payload, window, first_stamp, suffix), record


def _series(
    access: Access,
    model: Model,
    window: HourWindow,
    weather: _Weather,
    requests: tuple[RequestRecord, ...],
    *,
    runs: tuple[ModelRun, ...] | None = None,
    lead_days: int | None = None,
    run: datetime | None = None,
) -> ModelSeries:
    cell, hours, missing = weather
    return ModelSeries(
        model, access.mode, window, hours, cell, missing, requests, runs, lead_days, run
    )
