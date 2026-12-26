from collections.abc import Callable, Sequence
from datetime import datetime

import numpy as np
import numpy.typing as npt

from pyracast.openmeteo.access import Access
from pyracast.openmeteo.client import (
    FORECAST_PATH,
    Endpoint,
    ExchangeKind,
    ExchangeMeter,
    ExchangeSpec,
    get_json,
    open_client,
)
from pyracast.openmeteo.public_store.objects import unreadable
from pyracast.openmeteo.series import stamp

from ..runs import HOUR, Run
from ..values import packed
from .child import ReadRun
from .cloud_layers import HOURS, LAYERS

_MODEL = "ecmwf_ifs"
_VARIABLES = tuple(f"cloud_cover_{layer}" for layer in LAYERS)
_FORECAST_HOURS = 72
_CELL_WITHIN_DEGREES = 0.25


def _cover(
    answer: object, point: tuple[float, float], stamps: list[str], steps: slice
) -> npt.NDArray[np.float64] | None:
    if not isinstance(answer, dict):
        raise unreadable()
    offset = answer.get("utc_offset_seconds")
    if type(offset) is not int or offset != 0:
        raise unreadable()
    for name, asked in zip(("latitude", "longitude"), point, strict=True):
        value = answer.get(name)
        if (
            not isinstance(value, int | float)
            or isinstance(value, bool)
            or not abs(value - asked) <= _CELL_WITHIN_DEGREES
        ):
            raise unreadable()
    hourly, units = answer.get("hourly"), answer.get("hourly_units")
    if (
        not isinstance(hourly, dict)
        or not isinstance(units, dict)
        or units.get("time") != "iso8601"
        or hourly.get("time") != stamps
    ):
        raise unreadable()
    layers = []
    for variable in _VARIABLES:
        values = hourly.get(variable)
        if units.get(variable) != "%" or not isinstance(values, list) or len(values) != len(stamps):
            raise unreadable()
        layers.append(values[steps])
    if any(
        type(value) not in (int, float) or not 0 <= value <= 100
        for layer in layers
        for value in layer
    ):
        return None
    return np.array(layers, dtype=np.float64)


def read_paid_clouds(
    run: Run,
    points: Sequence[tuple[float, float]],
    access: Access,
    meter: ExchangeMeter,
    now: Callable[[], datetime],
) -> ReadRun | None:
    params = (
        ("latitude", ",".join(str(latitude) for latitude, _ in points)),
        ("longitude", ",".join(str(longitude) for _, longitude in points)),
        ("models", _MODEL),
        ("run", stamp(run.starts_at)),
        ("forecast_hours", str(_FORECAST_HOURS)),
        ("hourly", ",".join(_VARIABLES)),
        ("timezone", "GMT"),
        ("cell_selection", "land"),
    )
    spec = ExchangeSpec(
        access.mode,
        Endpoint.SINGLE_RUNS,
        ExchangeKind.SINGLE_RUNS,
        FORECAST_PATH,
        len(_VARIABLES),
        _FORECAST_HOURS,
        location_count=len(points),
    )
    with open_client(None, meter=meter) as client:
        payload, record = get_json(
            client,
            access,
            spec.endpoint,
            spec.path,
            params,
            now,
            meter=meter,
            spec=spec,
            expected_run_absence=((_MODEL,), run.starts_at),
        )
    answers = [payload] if len(points) == 1 else payload
    if not isinstance(answers, list) or len(answers) != len(points):
        raise unreadable()
    stamps = [stamp(run.starts_at + hour * HOUR) for hour in range(_FORECAST_HOURS)]
    steps = slice(run.hours_to(HOURS.start), run.hours_to(HOURS.stop))
    whole = {
        point: values
        for point, answer in zip(points, answers, strict=True)
        if (values := _cover(answer, point, stamps, steps)) is not None
    }
    if not whole:
        return None
    values = np.stack(list(whole.values()))
    return ReadRun(
        record.received_at,
        record.fetched_at,
        0,
        {
            "points": list(whole),
            "layers": list(LAYERS),
            "instants_utc": list(HOURS),
            "shape": list(values.shape),
            "per_unit": 1,
        },
        packed(values, 1),
    )
