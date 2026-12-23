from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import median
from typing import Literal, TypedDict, cast

SignalStatus = Literal["ongoing", "recovered", "stale"]
STOP_ALGORITHM = "strong-sun-stop-v1"
SEED_DAYS = 14
SEED_SPAN = timedelta(days=45)
REANCHOR_SPAN = timedelta(days=21)
REANCHOR_GAIN = 1.15
FRESHNESS_LIMIT = timedelta(days=8)


@dataclass(frozen=True, slots=True)
class OutageSignal:
    kind: Literal["short_stop"]
    starts_at: datetime
    ends_at: datetime | None
    observed_through: datetime
    severity: float
    actual_mwh: float
    expected_mwh: float
    status: SignalStatus
    evidence: dict[str, object]
    algorithm_version: str


@dataclass(frozen=True, slots=True)
class ReferencePiece:
    duration_hours: float
    power_mw: float
    snapshot_id: int | None
    clipped: bool = False


@dataclass(frozen=True, slots=True)
class DetectionHour:
    starts_at: datetime
    ends_at: datetime
    reference: tuple[ReferencePiece, ...]
    actual_mwh: float | None
    meter_sources: tuple[str, ...] = ()
    meter_observation_ids: tuple[int, ...] = ()
    meter_snapshot_ids: tuple[int, ...] = ()
    satellite_ghi_wm2: float | None = None

    def expected_mwh(self, factor: float, cap_mw: float) -> float:
        return sum(
            min(piece.power_mw * factor, cap_mw) * piece.duration_hours for piece in self.reference
        )

    @property
    def valid_actual(self) -> float | None:
        value = self.actual_mwh
        return value if value is not None and isfinite(value) and value >= 0 else None


class ObservationWindow(TypedDict):
    day: str
    begins: str
    ends: str
    actual_mwh: float
    expected_mwh: float
    compared_hours: int
    comparison_intervals: list[list[str]]
    satellite_ghi: list[list[str | float]]
    reference_snapshot_ids: list[int]
    meter_sources: list[str]
    meter_observation_ids: list[int]
    meter_snapshot_ids: list[int]


class FrozenReference(TypedDict):
    factor: float
    windows: list[ObservationWindow]


class DetectionCheckpoint(TypedDict):
    reference_source: str | None
    reference_model: str | None
    seed: list[ObservationWindow]
    baseline: FrozenReference | None


def initial_checkpoint() -> DetectionCheckpoint:
    return DetectionCheckpoint(
        reference_source=None,
        reference_model=None,
        seed=[],
        baseline=None,
    )


def _window(day: date, hours: Iterable[tuple[DetectionHour, float, float]]) -> ObservationWindow:
    rows = list(hours)
    return ObservationWindow(
        day=day.isoformat(),
        begins=rows[0][0].starts_at.isoformat(),
        ends=rows[-1][0].ends_at.isoformat(),
        actual_mwh=sum(actual for _, actual, _ in rows),
        expected_mwh=sum(expected for _, _, expected in rows),
        compared_hours=len(rows),
        comparison_intervals=_compress(
            (row.starts_at.isoformat(), row.ends_at.isoformat()) for row, _, _ in rows
        ),
        satellite_ghi=[
            [row.starts_at.isoformat(), row.satellite_ghi_wm2]
            for row, _, _ in rows
            if row.satellite_ghi_wm2 is not None
        ],
        reference_snapshot_ids=sorted(
            {
                piece.snapshot_id
                for hour, _, _ in rows
                for piece in hour.reference
                if piece.snapshot_id is not None
            }
        ),
        meter_sources=sorted({source for hour, _, _ in rows for source in hour.meter_sources}),
        meter_observation_ids=sorted(
            {identifier for hour, _, _ in rows for identifier in hour.meter_observation_ids}
        ),
        meter_snapshot_ids=sorted(
            {identifier for hour, _, _ in rows for identifier in hour.meter_snapshot_ids}
        ),
    )


def _compress(bounds: Iterable[tuple[str, str]]) -> list[list[str]]:
    merged: list[list[str]] = []
    for begin, end in bounds:
        if merged and merged[-1][1] == begin:
            merged[-1][1] = end
        else:
            merged.append([begin, end])
    return merged


def _ratio(window: ObservationWindow) -> float:
    return window["actual_mwh"] / window["expected_mwh"]


def _summarize(windows: list[ObservationWindow]) -> dict[str, object]:
    return {
        "observed_from": windows[0]["begins"],
        "observed_through": windows[-1]["ends"],
        "compared_hours": sum(row["compared_hours"] for row in windows),
        "comparison_intervals": _compress(
            (begin, end) for row in windows for begin, end in row["comparison_intervals"]
        ),
        "satellite_ghi_wm2": [sample for row in windows for sample in row["satellite_ghi"]],
        "reference_snapshot_ids": sorted(
            {pk for row in windows for pk in row["reference_snapshot_ids"]}
        ),
        "meter_sources": sorted({source for row in windows for source in row["meter_sources"]}),
        "meter_observation_ids": sorted(
            {pk for row in windows for pk in row["meter_observation_ids"]}
        ),
        "meter_snapshot_ids": sorted({pk for row in windows for pk in row["meter_snapshot_ids"]}),
    }


def _stop_signal(
    start: datetime,
    end: datetime | None,
    status: SignalStatus,
    window: ObservationWindow,
    baseline: FrozenReference | None,
    *,
    details: dict[str, object],
) -> OutageSignal:
    evidence = {**_summarize([window]), **details}
    actual, expected = window["actual_mwh"], window["expected_mwh"]
    if baseline is not None:
        reference = _summarize(baseline["windows"])
        evidence.update(
            baseline_start=reference["observed_from"],
            baseline_end=reference["observed_through"],
            baseline_factor=baseline["factor"],
            baseline=reference,
        )
    return OutageSignal(
        "short_stop",
        start,
        end,
        datetime.fromisoformat(window["ends"]),
        max(0.0, 1 - actual / expected),
        actual,
        expected,
        status,
        evidence,
        STOP_ALGORITHM,
    )


def short_stops(
    day: date,
    hours: tuple[DetectionHour, ...],
    baseline: FrozenReference | None,
    *,
    dc_mw: float,
    cap_mw: float,
    as_of: datetime,
    reference_source: str,
    in_service_share: float = 1.0,
) -> list[OutageSignal]:
    factor = 0.75 if baseline is None else baseline["factor"]
    rows = [(hour, hour.valid_actual, hour.expected_mwh(factor, cap_mw)) for hour in hours]
    runs: list[list[tuple[DetectionHour, float, float]]] = []
    for hour, actual, expected in rows:
        if actual is None or expected < 0.25 * dc_mw or actual >= 0.4 * expected:
            continue
        if not runs or runs[-1][-1][0].ends_at != hour.starts_at:
            runs.append([])
        runs[-1].append((hour, actual, expected))
    strong_hours = [hour for hour, _, expected in rows if expected >= 0.25 * dc_mw]
    boundary_known = all(hour.reference for hour in hours)
    candidates = []
    for run in runs:
        # Near zero is 2 % of the AC cap scaled to the share of panels in service.
        if len(run) < 2 or min(actual for _, actual, _ in run) > 0.02 * cap_mw * in_service_share:
            continue
        start, last = run[0][0].starts_at, run[-1][0].ends_at
        witness = next(
            (
                (hour, actual, expected)
                for hour, actual, expected in rows
                if hour.starts_at >= last
                and actual is not None
                and expected >= 0.15 * dc_mw
                and actual >= 0.7 * expected
            ),
            None,
        )
        recovery = witness[0].starts_at if witness is not None else None
        status: SignalStatus = "recovered" if recovery is not None else "stale"
        if recovery is None and as_of <= last + FRESHNESS_LIMIT:
            status = "ongoing"
        signal = _stop_signal(
            start,
            recovery,
            status,
            _window(day, run),
            baseline,
            details={
                "reference_source": reference_source,
                "snow_condition": "unknown",
                "starts_with_first_strong_hour": boundary_known
                and start == strong_hours[0].starts_at,
                "ends_with_last_strong_hour": boundary_known and last == strong_hours[-1].ends_at,
                "last_stop_day": day.isoformat(),
                "expected_lower_mwh": 0.8 * sum(expected for _, _, expected in run),
                "recovery": _window(day, [witness]) if witness is not None else None,
                "reference_factor": factor,
            },
        )
        candidates.append(signal)
    return candidates


def continue_stop(prior: OutageSignal, current: OutageSignal, day: date) -> OutageSignal | None:
    if not (
        prior.evidence.get("last_stop_day") == (day - timedelta(days=1)).isoformat()
        and prior.evidence.get("ends_with_last_strong_hour") is True
        and current.evidence.get("starts_with_first_strong_hour") is True
        and prior.evidence.get("reference_source") == current.evidence.get("reference_source")
        and prior.evidence.get("reference_factor") == current.evidence.get("reference_factor")
    ):
        return None
    actual = prior.actual_mwh + current.actual_mwh
    expected = prior.expected_mwh + current.expected_mwh
    evidence = {
        **current.evidence,
        "observed_from": prior.starts_at.isoformat(),
        "compared_hours": cast(int, prior.evidence["compared_hours"])
        + cast(int, current.evidence["compared_hours"]),
        "expected_lower_mwh": 0.8 * expected,
        "prior_deficit_through": prior.observed_through.isoformat(),
    }
    return replace(
        current,
        starts_at=prior.starts_at,
        actual_mwh=actual,
        expected_mwh=expected,
        severity=max(0.0, 1 - actual / expected),
        evidence=evidence,
    )


def recover_stop(
    signal: OutageSignal,
    day: date,
    hours: tuple[DetectionHour, ...],
    *,
    dc_mw: float,
    cap_mw: float,
    as_of: datetime,
) -> OutageSignal:
    factor = signal.evidence.get("reference_factor")
    if not isinstance(factor, int | float):
        return signal
    for hour in hours:
        if hour.starts_at < signal.observed_through:
            continue
        actual, expected = hour.valid_actual, hour.expected_mwh(factor, cap_mw)
        if actual is not None and expected >= 0.15 * dc_mw and actual >= 0.7 * expected:
            evidence = {**signal.evidence, "recovery": _window(day, [(hour, actual, expected)])}
            return replace(signal, ends_at=hour.starts_at, status="recovered", evidence=evidence)
    outdated = as_of > signal.observed_through + FRESHNESS_LIMIT
    return replace(signal, status="stale" if outdated else "ongoing")


def reference_expected_mwh(
    hour: DetectionHour,
    *,
    factor: float,
    dc_mw: float,
    cap_mw: float,
) -> float | None:
    if not hour.reference or any(
        piece.clipped or piece.power_mw * factor >= 0.98 * cap_mw for piece in hour.reference
    ):
        return None
    expected = hour.expected_mwh(factor, cap_mw)
    if not (isfinite(expected) and expected > 0) or expected < 0.20 * dc_mw:
        return None
    return expected


def comparable_hour(
    hour: DetectionHour,
    *,
    factor: float,
    dc_mw: float,
    cap_mw: float,
) -> tuple[float, float] | None:
    expected = reference_expected_mwh(hour, factor=factor, dc_mw=dc_mw, cap_mw=cap_mw)
    actual = hour.valid_actual
    if expected is None or actual is None or actual >= 0.98 * cap_mw:
        return None
    return actual, expected


def daily_comparison(
    day: date,
    hours: tuple[DetectionHour, ...],
    *,
    factor: float,
    dc_mw: float,
    cap_mw: float,
) -> ObservationWindow | None:
    expected_support = 0.0
    compared = []
    for hour in hours:
        expected = reference_expected_mwh(hour, factor=factor, dc_mw=dc_mw, cap_mw=cap_mw)
        if expected is None:
            continue
        actual = hour.valid_actual
        if actual is not None and actual >= 0.98 * cap_mw:
            continue
        expected_support += expected
        if actual is not None:
            compared.append((hour, actual, expected))
    if len(compared) < 3 or sum(row[2] for row in compared) < 0.8 * expected_support:
        return None
    return _window(day, compared)


def _within(
    windows: list[ObservationWindow], day: date, span: timedelta
) -> list[ObservationWindow]:
    return [row for row in windows if timedelta() < day - date.fromisoformat(row["day"]) < span]


def _establish_reference(
    state: DetectionCheckpoint,
    day: date,
    window: ObservationWindow,
    *,
    prior_factor: float = 1.0,
    span: timedelta = SEED_SPAN,
) -> DetectionCheckpoint:
    if not 0.55 <= _ratio(window) * prior_factor <= 1.45:
        return state
    seed = [*_within(state["seed"], day, span), window][-SEED_DAYS:]
    updated: DetectionCheckpoint = {**state, "seed": seed}
    if len(seed) == SEED_DAYS:
        ratios = sorted(map(_ratio, seed))
        factor = median(ratios)
        if ratios[-3] - ratios[2] <= 0.16 * factor:
            updated["baseline"] = FrozenReference(factor=factor * prior_factor, windows=seed)
            updated["seed"] = []
    return updated


def advance_reference(
    state: DetectionCheckpoint, day: date, window: ObservationWindow
) -> DetectionCheckpoint:
    """Freeze the plant's level against its reference, and raise it when output stays above it."""
    baseline = state["baseline"]
    if baseline is None:
        return _establish_reference(state, day, window)
    ratio = _ratio(window)
    if ratio >= REANCHOR_GAIN and ratio * baseline["factor"] <= 1.45:
        return _establish_reference(
            state, day, window, prior_factor=baseline["factor"], span=REANCHOR_SPAN
        )
    return {**state, "seed": []}
