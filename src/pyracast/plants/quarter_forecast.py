from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from math import fsum
from typing import Any, cast

import numpy as np

from pyracast.forecast_method import quarters as quarter_math
from pyracast.forecast_method.contract import (
    DatedFacts,
    DatedLayout,
    FloatArray,
    Site,
    TimeArray,
)
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.solar import Daylight, TimeWindows

_HOUR = timedelta(hours=1)
_QUARTER = timedelta(minutes=15)


def _interval_uncovered(row: Mapping[str, Any]) -> bool:
    return row["complete"] is False and float(row["coverage_fraction"]) <= 0.0


def _hour_matches_quarters(hour: Mapping[str, Any], quarters: Sequence[Mapping[str, Any]]) -> bool:
    if hour["complete"] is True:
        return all(quarter["complete"] is True for quarter in quarters)
    return _interval_uncovered(hour) and all(_interval_uncovered(quarter) for quarter in quarters)


def copy_hourly_day_totals(
    quarter_result: dict[str, Any], hourly_result: Mapping[str, Any]
) -> None:
    hourly_rows = cast(list[Mapping[str, Any]], hourly_result["intervals"])
    quarter_rows = cast(list[Mapping[str, Any]], quarter_result["intervals"])
    if len(quarter_rows) != 4 * len(hourly_rows) or not all(
        _hour_matches_quarters(hour, quarter_rows[4 * index : 4 * (index + 1)])
        for index, hour in enumerate(hourly_rows)
    ):
        return
    if hourly_result["complete"] is True and quarter_result["complete"] is True:
        quarter_result["energy_mwh"] = hourly_result["energy_mwh"]
    quarter_result["partial_energy_mwh"] = hourly_result["partial_energy_mwh"]
    hourly_daylight = cast(Mapping[str, Any], hourly_result["daylight"])
    quarter_daylight = cast(dict[str, Any], quarter_result["daylight"])
    if hourly_daylight["complete"] is True and quarter_daylight["complete"] is True:
        quarter_daylight["energy_mwh"] = hourly_daylight["energy_mwh"]
    quarter_daylight["partial_energy_mwh"] = hourly_daylight["partial_energy_mwh"]


def capped_quarter_energies(
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    hour_starts: TimeArray,
    hourly_energy_mwh: FloatArray,
    hourly_cap_mw: FloatArray,
    *,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
) -> FloatArray:
    """`hourly_cap_mw` lowers the export limit in constant hours; `quarter_caps_mw` and
    `quarter_weights` preserve sub-hour partial-loss boundaries."""
    n_hours = len(hour_starts)
    if n_hours == 0:
        return np.empty((0, 4), dtype=np.float64)
    caps: FloatArray = (
        np.minimum(facts.export_limit_mw, quarter_caps_mw).astype(np.float64, copy=True)
        if quarter_caps_mw is not None
        else np.repeat(np.minimum(facts.export_limit_mw, hourly_cap_mw)[:, None], 4, axis=1).astype(
            np.float64, copy=True
        )
    )
    for idx in range(n_hours):
        energy = float(hourly_energy_mwh[idx])
        cap_sum = fsum(caps[idx] / 4.0)
        if 0.0 < cap_sum < energy:
            # Rounding can leave an hour's energy a hair above its summed quarter caps.
            caps[idx] = np.minimum(facts.export_limit_mw, caps[idx] * (energy / cap_sum))
    return quarter_math.quarter_energies(
        site,
        facts,
        layout,
        hour_starts,
        hourly_energy_mwh,
        quarter_caps_mw=caps,
        quarter_weights=quarter_weights,
    )


def quarter_payload(
    hourly_payload: Mapping[str, Any],
    *,
    site: Site,
    facts: DatedFacts,
    layout: DatedLayout,
    start: datetime,
    end: datetime,
    daylight: Daylight,
    energy_windows: TimeWindows,
    limit_mw: float | None,
    factor: float,
    hourly_cap_mw: FloatArray | None = None,
    quarter_caps_mw: FloatArray | None = None,
    quarter_weights: FloatArray | None = None,
    delivered: Mapping[int, tuple[float, ...]] | None = None,
) -> dict[str, object]:
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    rows = hourly_payload["intervals"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("Hourly forecast payload must carry a nonempty interval list.")

    delivered = delivered or {}
    cursor = start_utc
    hour_starts: list[datetime] = []
    complete_positions: dict[int, int] = {}
    complete_starts: list[np.datetime64] = []
    complete_energies: list[float] = []
    for index, row in enumerate(rows):
        row_start = datetime.fromisoformat(row["start"]).astimezone(UTC)
        row_end = datetime.fromisoformat(row["end"]).astimezone(UTC)
        if row_start != cursor or row_end - row_start != _HOUR:
            raise ValueError("Hourly intervals must tile the day in contiguous 1-hour steps.")
        hour_starts.append(row_start)
        if index not in delivered and row["complete"] is True and row["energy_mwh"] is not None:
            complete_positions[index] = len(complete_starts)
            complete_starts.append(np.datetime64(row_start.replace(tzinfo=None), "s"))
            complete_energies.append(float(row["energy_mwh"]))
        cursor = row_end
    if cursor != end_utc:
        raise ValueError("Hourly intervals must cover the full local day.")

    if hourly_cap_mw is None:
        hourly_cap_mw = np.full(len(rows), facts.export_limit_mw)
    complete_indices = list(complete_positions)
    allocated = capped_quarter_energies(
        site,
        facts,
        layout,
        np.array(complete_starts, dtype="datetime64[s]"),
        np.array(complete_energies, dtype=np.float64),
        hourly_cap_mw[complete_indices],
        quarter_caps_mw=None if quarter_caps_mw is None else quarter_caps_mw[complete_indices],
        quarter_weights=None if quarter_weights is None else quarter_weights[complete_indices],
    )

    quarter_intervals: list[PowerInterval] = []
    for index, row_start in enumerate(hour_starts):
        position = complete_positions.get(index)
        energies = delivered.get(index)
        if position is not None:
            energies = tuple(allocated[position])
        for q_idx in range(4):
            q_start = row_start + q_idx * _QUARTER
            q_end = q_start + _QUARTER
            power_mw = None if energies is None else float(energies[q_idx]) * 4.0
            quarter_intervals.append(PowerInterval(q_start, q_end, power_mw))

    result = forecast(
        tuple(quarter_intervals),
        start=start_utc,
        end=end_utc,
        resolution_minutes=15,
        limit_mw=limit_mw,
        daylight=daylight,
        energy_windows=energy_windows,
    )
    result["factor"] = factor
    result["model_version"] = hourly_payload["model_version"]
    result["configuration"] = deepcopy(hourly_payload["configuration"])
    result["provenance"] = deepcopy(hourly_payload["provenance"])

    flags = list(cast(list[str], hourly_payload["quality_flags"]))
    if result["complete"] is False and "incomplete" not in flags:
        flags.append("incomplete")
    if "uniform_mean_proration" in flags:
        raise ValueError("Quarter forecast must not carry uniform_mean_proration.")
    result["quality_flags"] = flags

    copy_hourly_day_totals(result, hourly_payload)
    return result
