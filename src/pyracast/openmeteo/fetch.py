from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from types import MappingProxyType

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
    KeptConnections,
    OpenMeteoError,
    RequestRecord,
    get_json,
    open_client,
)
from .public_store.child import (
    CHILD_SECONDS,
    HeldSteps,
    point_answer,
    read_many_runs_apart,
    read_run_apart,
)
from .series import (
    HOUR,
    VARIABLES,
    GridCell,
    HourValues,
    HourWindow,
    Missing,
    Model,
    ModelSeries,
    Point,
    decode_forecast,
    stamp,
    validate_hour_count,
    validate_utc_hour,
)

type _Weather = tuple[GridCell, tuple[HourValues, ...], tuple[Missing, ...]]
type RunReader = Callable[[Model, Point, datetime, int], Mapping[str, object]]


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
    kept: KeptConnections | None = None,
) -> ModelSeries:
    if type(lead_days) is not int or not 1 <= lead_days <= 7:
        raise ValueError("The forecast lead must be between 1 and 7 days.")
    with open_client(transport, before_send=before_send, meter=meter, kept=kept) as client:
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
    kept: KeptConnections | None = None,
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
    with open_client(transport, before_send=before_send, meter=meter, kept=kept) as client:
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
    if before_send:
        before_send()
    fetched_at = now()
    payload = read(model, point, run, _run_hours(run, window))
    return _series_from_files(payload, access, model, point, run, window, fetched_at, now())


def fetch_runs_from_store(
    access: Access,
    point: Point,
    runs: Sequence[tuple[Model, HourWindow]],
    *,
    now: Callable[[], datetime],
    held: Mapping[tuple[Model, datetime], HeldSteps] = MappingProxyType({}),
) -> list[ModelSeries | OpenMeteoError]:
    """Runs that start with their windows, all of one length, by one reader. Each has its own
    answer; all were asked for before the first and had arrived after the last of them. Of runs
    that are `held` the store gives only the ground and the grid."""
    (hours,) = {_run_hours(window.start, window) for _, window in runs}
    for _, window in runs:
        _validate_run(window.start, window)
    fetched_at = now()
    try:
        payloads = read_many_runs_apart(
            point, [(model, window.start) for model, window in runs], hours, CHILD_SECONDS, held
        )
    except OpenMeteoError as error:
        return [error] * len(runs)
    received_at = now()
    answers: list[ModelSeries | OpenMeteoError] = []
    for (model, window), payload in zip(runs, payloads, strict=True):
        steps = held.get((model, window.start))
        try:
            answers.append(
                _series_from_files(
                    point_answer(payload),
                    access,
                    model,
                    point,
                    window.start,
                    window,
                    fetched_at,
                    received_at,
                    host=steps.host if steps else "",
                )
            )
        except OpenMeteoError as error:
            answers.append(error)
    return answers


def _run_hours(run: datetime, window: HourWindow) -> int:
    return (window.end - run) // HOUR + 1


def _series_from_files(
    payload: Mapping[str, object],
    access: Access,
    model: Model,
    point: Point,
    run: datetime,
    window: HourWindow,
    fetched_at: datetime,
    received_at: datetime,
    *,
    host: str = "",
) -> ModelSeries:
    first_stamp, params = weather_parameters(model, point, window, suffix="", run=run)
    try:
        weather = decode_forecast(payload, window, first_stamp, "")
    except OpenMeteoError as error:
        # Only the service can say that a run is empty; here another road is asked.
        raise OpenMeteoError("invalid_provider_schema", retryable=True) from error
    record = RequestRecord(
        access.mode,
        Endpoint.SINGLE_RUNS,
        host or HOSTS[access.road, Endpoint.SINGLE_RUNS],
        FORECAST_PATH,
        params,
        fetched_at,
        max(received_at, fetched_at),
        0.0,
    )
    return _series(access, model, window, weather, (record,), run=run)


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
    lead_days: int | None = None,
    run: datetime | None = None,
) -> ModelSeries:
    cell, hours, missing = weather
    return ModelSeries(model, access.mode, window, hours, cell, missing, requests, lead_days, run)
