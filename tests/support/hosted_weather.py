import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Never, cast

import httpx

from pyracast.openmeteo.series import Point

FIXTURES = Path(__file__).parents[1] / "fixtures" / "hosted_weather"
RUN = datetime(2026, 11, 29, tzinfo=UTC)
FIXED_DAY = datetime(2026, 4, 3, tzinfo=UTC)
POINT = Point(39, 35)


def refuse_socket(*_args: object, **_kwargs: object) -> Never:
    raise AssertionError("Use a recorded response through MockTransport.")


def read_answer(name: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads((FIXTURES / f"{name}.json").read_bytes()))


def recorded_history(request: httpx.Request) -> httpx.Response:
    params = request.url.params
    if "run" in params:
        run = datetime.fromisoformat(params["run"])
        model = params["models"]
        stamp = (
            "2026-11-28T1800" if run.hour == 18 and model == "ecmwf_ifs025" else ("2026-11-29T0000")
        )
        answer = read_answer(f"run-{model}-{stamp}")
        first = run
    else:
        lead = params["hourly"].split(",")[0][-1]
        answer = read_answer(f"lead-{lead}-icon_global")
        first = datetime.fromisoformat(params["start_hour"])
    hourly = answer["hourly"]
    hourly["time"] = [
        (first + timedelta(hours=index)).isoformat(timespec="minutes")
        for index in range(len(hourly["time"]))
    ]
    return httpx.Response(200, json=answer)
