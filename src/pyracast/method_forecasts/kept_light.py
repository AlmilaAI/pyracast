"""Light at the plants, kept together for each run in order of last use."""

from collections import OrderedDict
from threading import Lock

from pyracast.forecast_method.contract import FloatArray
from pyracast.shared_correction.centre_light import MetOfficeLight
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.reads import (
    Place,
    RunCacheKey,
    cache_in_transaction,
    run_cache_key,
    stamp_versioned_run,
)

type Light = FloatArray | MetOfficeLight

# Array bytes only. The objects around them take about as much again in the six-thread worker.
_MAX_BYTES = 128 * 1024 * 1024
_runs: OrderedDict[RunCacheKey, dict[Place, Light]] = OrderedDict()
_bytes = 0
_lock = Lock()


def _size(light: Light) -> int:
    if isinstance(light, MetOfficeLight):
        return light.total.nbytes + light.direct.nbytes
    return light.nbytes


def get(run: CentreRun, place: Place) -> Light | None:
    target = run_cache_key(run)
    if target is None:
        return None
    _, key = target
    with _lock:
        light = _runs.get(key, {}).get(place)
        if light is not None:
            _runs.move_to_end(key)
        return light


def keep(run: CentreRun, places: dict[Place, Light]) -> None:
    global _bytes
    target = run_cache_key(run)
    if target is None or cache_in_transaction(target[0]):
        return
    stamp_versioned_run(run)
    _, key = target
    with _lock:
        held = _runs.setdefault(key, {})
        _runs.move_to_end(key)
        for place, light in places.items():
            if place not in held:
                held[place] = light
                _bytes += _size(light)
        while _bytes > _MAX_BYTES:
            _, oldest = _runs.popitem(last=False)
            _bytes -= sum(map(_size, oldest.values()))
