from collections.abc import Callable, Mapping
from datetime import datetime

import httpx

from .access import Access, Road
from .client import (
    FIXED_PARAMS,
    FORECAST_PATH,
    HOSTS,
    Endpoint,
    ExchangeKind,
    ExchangeMeter,
    ExchangeSpec,
    OpenMeteoError,
    RequestRecord,
    get_json,
    open_client,
)
from .public_store.child import CHILD_SECONDS, read_run_apart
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
type RunReader = Callable[[Model, Point, datetime, int], Mapping[str, object]]
type _Observation = tuple[datetime | None, datetime | None]


def fetch_newest(
    access: Access,
    model: Model,
    point: Point,
    window: HourWindow,
    *,
    now: Callable[[], datetime],
    transport: httpx.BaseTransport | None = None,
    meter: ExchangeMeter | None = None,
) -> ModelSeries:
    with open_client(transport, meter=meter) as client:
        before, before_requests = _metadata(client, access, model, now, meter)
        weather, record = _weather(
            client, access, Endpoint.FORECAST, model, point, window, now, meter=meter
        )
        after, after_requests = _metadata(client, access, model, now, meter)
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
    meter: ExchangeMeter | None = None,
    before_send: Callable[[], None] | None = None,
) -> ModelSeries:
    if type(lead_days) is not int or not 1 <= lead_days <= 7:
        raise ValueError("The forecast lead must be between 1 and 7 days.")
    with open_client(transport, before_send=before_send, meter=meter) as client:
        weather, record = _weather(
            client,
            access,
            Endpoint.PREVIOUS_RUNS,
            model,
            point,
            window,
            now,
            meter=meter,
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
    meter: ExchangeMeter | None = None,
    before_send: Callable[[], None] | None = None,
    store_seconds: float = CHILD_SECONDS,
) -> ModelSeries:
    if access.road == Road.STORE:
        return fetch_from_files(
            lambda model, point, run, hours: read_run_apart(
                model, point, run, hours, store_seconds
            ),
            access,
            model,
            point,
            run,
            window,
            now=now,
            before_send=before_send,
        )
    _validate_run(run, window)
    with open_client(transport, before_send=before_send, meter=meter) as client:
        weather, record = _weather(
            client, access, Endpoint.SINGLE_RUNS, model, point, window, now, meter=meter, run=run
        )
    return _series(access, model, window, weather, (record,), run=run)


def _validate_run(run: datetime, window: HourWindow) -> None:
    validate_utc_hour(run)
    if run > window.start:
        raise ValueError("The run must start at or before the first requested hour.")
    validate_hour_count((window.end - run) // HOUR + 1)


def fetch_from_files(
    read: RunReader,
    access: Access,
    model: Model,
    point: Point,
    run: datetime,
    window: HourWindow,
    *,
    now: Callable[[], datetime],
    before_send: Callable[[], None] | None = None,
) -> ModelSeries:
    """A run that ``read`` takes from public files, in the form of the service's answer."""
    _validate_run(run, window)
    host = HOSTS[access.road, Endpoint.SINGLE_RUNS]
    first_stamp, params = weather_parameters(model, point, window, suffix="", run=run)
    if before_send:
        before_send()
    fetched_at = now()
    payload = read(model, point, run, (window.end - run) // HOUR + 1)
    try:
        weather = decode_forecast(payload, window, first_stamp, "")
    except OpenMeteoError as error:
        # Only the service can say that a run is empty; here another road is asked.
        raise OpenMeteoError("invalid_provider_schema", retryable=True) from error
    record = RequestRecord(
        access.mode,
        Endpoint.SINGLE_RUNS,
        host,
        FORECAST_PATH,
        params,
        fetched_at,
        max(now(), fetched_at),
        0.0,
    )
    return _series(access, model, window, weather, (record,), run=run)


def _metadata(
    client: httpx.Client,
    access: Access,
    model: Model,
    now: Callable[[], datetime],
    meter: ExchangeMeter | None,
) -> tuple[dict[str, _Observation], tuple[RequestRecord, ...]]:
    observations = {}
    requests = []
    for domain in model.domains:
        path = f"/data/{domain}/static/meta.json"
        payload, record = get_json(
            client,
            access,
            Endpoint.FORECAST,
            path,
            (),
            now,
            meter=meter,
            spec=ExchangeSpec(access.mode, Endpoint.FORECAST, ExchangeKind.METADATA, path, 0, 0),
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
    meter: ExchangeMeter | None,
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
        meter=meter,
        spec=ExchangeSpec(
            access.mode,
            endpoint,
            ExchangeKind(endpoint.value),
            FORECAST_PATH,
            len(VARIABLES),
            (window.end - first_stamp) // HOUR + 1,
        ),
        expected_run_absence=(model.run_refusal_domains, run) if run else None,
    )
    try:
        return decode_forecast(payload, window, first_stamp, suffix), record
    except OpenMeteoError as error:
        error.reported_cost = record.reported_cost
        error.reported_cost_invalid = record.reported_cost_invalid
        raise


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
