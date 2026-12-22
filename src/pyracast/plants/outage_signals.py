from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import isfinite
from statistics import median
from typing import Literal, TypedDict, cast

SignalKind = Literal["short_stop", "persistent_derating"]
SignalStatus = Literal["ongoing", "recovered", "stale"]
STOP_ALGORITHM = "strong-sun-stop-v1"
DERATING_ALGORITHM = "frozen-reference-derating-v1"
SEED_DAYS = 14
SEED_SPAN = timedelta(days=45)
REANCHOR_SPAN = timedelta(days=21)
REANCHOR_GAIN = 1.15
DEFICIT_RATIO = 0.85
HEALTHY_RATIO = 0.93
ONSET_DAYS = 7
ONSET_SPAN = timedelta(days=14)
RECOVERY_DAYS = 3
RECOVERY_SPAN = timedelta(days=7)
FRESHNESS_LIMIT = timedelta(days=8)


@dataclass(frozen=True, slots=True)
class OutageSignal:
    kind: SignalKind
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
    deficit_intervals: list[list[str]]
    satellite_ghi: list[list[str | float]]
    reference_snapshot_ids: list[int]
    meter_sources: list[str]
    meter_observation_ids: list[int]
    meter_snapshot_ids: list[int]


class FrozenReference(TypedDict):
    factor: float
    windows: list[ObservationWindow]


class OpenDerating(TypedDict):
    start: str
    windows: list[ObservationWindow]


class DetectionCheckpoint(TypedDict):
    reference_source: str | None
    reference_model: str | None
    seed: list[ObservationWindow]
    baseline: FrozenReference | None
    onset: list[ObservationWindow]
    active: OpenDerating | None
    recovery: list[ObservationWindow]
    healthy_through: str | None


def initial_checkpoint() -> DetectionCheckpoint:
    return DetectionCheckpoint(
        reference_source=None,
        reference_model=None,
        seed=[],
        baseline=None,
        onset=[],
        active=None,
        recovery=[],
        healthy_through=None,
    )


def _is_deficit(actual: float, expected: float) -> bool:
    return actual < DEFICIT_RATIO * expected


def _is_low_window(window: ObservationWindow) -> bool:
    return bool(window["deficit_intervals"]) and _is_deficit(
        window["actual_mwh"], window["expected_mwh"]
    )


def _low_windows(windows: Iterable[ObservationWindow]) -> list[ObservationWindow]:
    return [row for row in windows if _is_low_window(row)]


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
        deficit_intervals=_compress(
            (row.starts_at.isoformat(), row.ends_at.isoformat())
            for row, actual, expected in rows
            if _is_deficit(actual, expected)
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


def _signal(
    kind: SignalKind,
    start: datetime,
    end: datetime | None,
    status: SignalStatus,
    windows: list[ObservationWindow],
    baseline: FrozenReference | None,
    *,
    details: dict[str, object],
) -> OutageSignal:
    evidence = _summarize(windows)
    actual = sum(window["actual_mwh"] for window in windows)
    expected = sum(window["expected_mwh"] for window in windows)
    evidence.update(details)
    observed_through = windows[-1]["ends"]
    if kind == "persistent_derating":
        deficits = _compress(
            (begin, end) for window in windows for begin, end in window["deficit_intervals"]
        )
        evidence["comparison_intervals"] = deficits
        observed_through = deficits[-1][1]
        evidence["last_deficit_through"] = observed_through
    if baseline is not None:
        reference = _summarize(baseline["windows"])
        evidence.update(
            baseline_start=reference["observed_from"],
            baseline_end=reference["observed_through"],
            baseline_factor=baseline["factor"],
            baseline=reference,
        )
    return OutageSignal(
        kind,
        start,
        end,
        datetime.fromisoformat(observed_through),
        max(0.0, 1 - actual / expected),
        actual,
        expected,
        status,
        evidence,
        STOP_ALGORITHM if kind == "short_stop" else DERATING_ALGORITHM,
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
        signal = _signal(
            "short_stop",
            start,
            recovery,
            status,
            [_window(day, run)],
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
            updated["healthy_through"] = window["ends"]
    return updated


def _persistent_signal(
    active: OpenDerating,
    baseline: FrozenReference,
    *,
    status: SignalStatus,
    healthy_through: str | None,
    recovery: list[ObservationWindow],
    reference_source: str | None,
) -> OutageSignal:
    return _signal(
        "persistent_derating",
        datetime.fromisoformat(active["start"]),
        datetime.fromisoformat(recovery[0]["begins"]) if recovery else None,
        status,
        active["windows"],
        baseline,
        details={
            "reference_source": reference_source,
            "snow_condition": "unknown",
            "recovery": _summarize(recovery) if recovery else None,
            "prior_healthy_through": healthy_through,
        },
    )


def advance_derating(
    state: DetectionCheckpoint,
    day: date,
    window: ObservationWindow | None,
) -> tuple[DetectionCheckpoint, OutageSignal | None]:
    if window is None:
        return state, None
    baseline = state["baseline"]
    if baseline is None:
        return _establish_reference(state, day, window), None
    ratio = _ratio(window)
    low = _is_low_window(window)
    healthy = ratio >= HEALTHY_RATIO
    active = state["active"]
    if active is None:
        onset = [] if healthy else _low_windows(_within(state["onset"], day, ONSET_SPAN))
        if low:
            onset.append(window)
        if len(onset) == ONSET_DAYS:
            active = OpenDerating(start=onset[0]["deficit_intervals"][0][0], windows=onset)
            return {**state, "seed": [], "onset": [], "active": active}, None
        updated: DetectionCheckpoint = {
            **state,
            "onset": onset,
            "healthy_through": window["ends"] if healthy else state["healthy_through"],
        }
        if ratio >= REANCHOR_GAIN and ratio * baseline["factor"] <= 1.45:
            return _establish_reference(
                updated, day, window, prior_factor=baseline["factor"], span=REANCHOR_SPAN
            ), None
        return {**updated, "seed": []}, None
    if low and active["windows"][-1]["day"] < window["day"]:
        active = {**active, "windows": [*_low_windows(active["windows"]), window][-ONSET_DAYS:]}
    recovery = [*_within(state["recovery"], day, RECOVERY_SPAN), window] if healthy else []
    if len(recovery) == RECOVERY_DAYS:
        signal = _persistent_signal(
            active,
            baseline,
            status="recovered",
            healthy_through=state["healthy_through"],
            recovery=recovery,
            reference_source=state["reference_source"],
        )
        return {**state, "active": None, "recovery": [], "healthy_through": window["ends"]}, signal
    return {**state, "active": active, "recovery": recovery}, None


def open_derating(state: DetectionCheckpoint, as_of: datetime) -> OutageSignal | None:
    active, baseline = state["active"], state["baseline"]
    if active is None or baseline is None:
        return None
    signal = _persistent_signal(
        active,
        baseline,
        status="ongoing",
        healthy_through=state["healthy_through"],
        recovery=[],
        reference_source=state["reference_source"],
    )
    return (
        replace(signal, status="stale")
        if as_of > signal.observed_through + FRESHNESS_LIMIT
        else signal
    )
