import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import datetime

import django
import httpx
from django.apps import apps
from django.utils import timezone

from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest, fetch_run
from pyracast.openmeteo.series import (
    VARIABLES,
    HourWindow,
    Model,
    ModelSeries,
    Point,
    validate_utc_hour,
)


def _point(raw: str) -> Point:
    try:
        latitude, longitude = raw.split(",")
        return Point(float(latitude), float(longitude))
    except ValueError:
        raise argparse.ArgumentTypeError("Use latitude,longitude in decimal degrees.") from None


def _hour(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
        validate_utc_hour(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Use a UTC hour such as 2026-11-30T12:00Z.") from None
    return value


def _report(result: ModelSeries) -> dict[str, object]:
    ranges = {}
    for variable in VARIABLES:
        values = [value for hour in result.hours if (value := hour.values[variable]) is not None]
        ranges[variable] = {"min": min(values, default=None), "max": max(values, default=None)}
    return {
        "mode": result.mode,
        "model": result.model,
        "window": asdict(result.window),
        "requests": [
            asdict(record)
            | {
                "params": dict(record.params),
                "reported_cost": str(record.reported_cost)
                if record.reported_cost is not None
                else None,
            }
            for record in result.requests
        ],
        "missing": [asdict(cell) for cell in result.missing],
        "cell": asdict(result.cell),
        "hours": len(result.hours),
        "runs": None if result.runs is None else [asdict(run) for run in result.runs],
        "lead_days": result.lead_days,
        "run": result.run,
        "ranges": ranges,
    }


def main(
    argv: Sequence[str] | None = None,
    *,
    now: Callable[[], datetime] = timezone.now,
    transport: httpx.BaseTransport | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Fetch hourly Open-Meteo values for one model.")
    parser.add_argument("--model", type=Model, choices=list(Model), required=True)
    parser.add_argument("--point", type=_point, metavar="LAT,LON", required=True)
    parser.add_argument("--start", type=_hour, required=True)
    parser.add_argument("--end", type=_hour, required=True)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--lead", type=int, choices=range(1, 8))
    selection.add_argument("--run", type=_hour)
    args = parser.parse_args(argv)

    if not apps.ready:
        # django.setup() also rebuilds logging on the streams current now, which a caller that
        # already set Django up may replace and close.
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "pyracast.settings")
        django.setup()

    from pyracast.method_forecasts.weather_requests import diagnostic_meter

    try:
        access = configured_access()
        meter = diagnostic_meter(access, now)
        window = HourWindow(args.start, args.end)
        if args.lead is not None:
            result = fetch_by_lead(
                access,
                args.model,
                args.point,
                window,
                args.lead,
                now=now,
                transport=transport,
                meter=meter,
            )
        elif args.run is not None:
            result = fetch_run(
                access,
                args.model,
                args.point,
                args.run,
                window,
                now=now,
                transport=transport,
                meter=meter,
            )
        else:
            result = fetch_newest(
                access, args.model, args.point, window, now=now, transport=transport, meter=meter
            )
    except ValueError as error:
        parser.error(str(error))
    except OpenMeteoError as error:
        print(f"{error.code} {error.reason}" if error.reason else error.code, file=sys.stderr)
        return 2

    print(json.dumps(_report(result), default=datetime.isoformat, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
