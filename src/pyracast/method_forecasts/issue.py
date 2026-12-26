import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from django.db import OperationalError, connection
from django.utils import timezone

from pyracast.background.failures import log_failure
from pyracast.db import limited_savepoint
from pyracast.forecast_method import method
from pyracast.forecast_method.blend import MIN_MEMBERS
from pyracast.forecast_method.contract import DayForecast, MethodInput, MethodOutput, PlantFacts
from pyracast.forecast_method.levels import (
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
)
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, covering
from pyracast.plants.models import (
    CORRECTION,
    FAILED_VERSIONS,
    RESERVE_FOR,
    WHOLE_CAP_SERIES,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantConfiguration,
)
from pyracast.plants.present_version import PRESENT_VERSION
from pyracast.shared_correction.centre_version import (
    CENTRE_VERSIONS,
    OPEN_BLEND_V6,
    OPEN_BLEND_V7,
    NotLearntError,
    WithheldError,
    centre_forecast,
)
from pyracast.shared_correction.old_readings import old_readings
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    OPEN_BLEND_V5_SHARED,
    NewBaseDiagnostics,
    base_forecast,
    open_blend_v5,
    open_blend_v5_shared,
    record_days,
)
from pyracast.solar import daylight_window, forecast_cutoff

from .assemble import HistoryCoverageRefusal, HistoryThresholds, horizons, slot_day
from .calculation import Calculation, recorded_calculation
from .computed_day import ComputedDay, RefusedDay
from .inputs import Prepared, WeatherSite
from .payloads import day_diagnostics, figures

logger = logging.getLogger(__name__)


VERSIONS = (*method.VERSIONS, OPEN_BLEND_V5, OPEN_BLEND_V5_SHARED, *CENTRE_VERSIONS)
HISTORY_THRESHOLDS = HistoryThresholds(
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
    MIN_MEMBERS,
)
# The correction of `open-blend-v5-shared` was measured on longer records alone.
LONG_RECORD_DAYS = 180


def calculations_in_turn(present: str) -> tuple[Calculation, ...]:
    """For every live day the first that answers, from the first days that allow a forecast; the
    last gives a day its status whatever that is. A past day takes the first and the last alone."""
    corrections = dict.fromkeys((Calculation(present), Calculation(OPEN_BLEND_V6)))
    return (*corrections, Calculation(present, corrected=False))


SERVED = calculations_in_turn(PRESENT_VERSION)
# Of one statement that reads the weather centres' runs, which a morning can do without.
CENTRE_READ_LIMIT = timedelta(seconds=5)


class UnknownVersionError(ValueError):
    """Only a later release has the version."""

    def __init__(self, version: str) -> None:
        super().__init__(f"unknown_version:{version}")


def can_compute(version: str, inputs: Mapping[str, Any]) -> bool:
    """False where only a later release holds the version or the recorded fit."""
    return version in VERSIONS and recorded_calculation(version, inputs).is_known


def served_after(calculation: Calculation) -> tuple[Calculation, ...]:
    """All for a version that is not served."""
    served = calculation.unpinned
    return SERVED[SERVED.index(served) + 1 :] if served in SERVED else SERVED


def version_on_record(version: str, day: date, prepared: Prepared) -> str:
    """Of a stored day: the version itself, unless the record is now too short for its
    correction."""
    if version != OPEN_BLEND_V5_SHARED:
        return version
    counted = record_days(prepared.record).get(day, 0)
    return version if counted >= LONG_RECORD_DAYS else OPEN_BLEND_V5


def forecast(version: str, inputs: MethodInput) -> MethodOutput:
    return method.forecast(version, inputs)


def _refused_above_level(day: DayForecast) -> ComputedDay:
    known = day.diagnostics
    if (
        day.status != "issued"
        or not isinstance(known, NewBaseDiagnostics)
        or not known.is_above_level
    ):
        return day
    return RefusedDay(day.day, day.members_used, known)


def refused_by_level(output: MethodOutput) -> tuple[ComputedDay, ...]:
    return tuple(map(_refused_above_level, output.days))


def _of_the_centres(calculation: Calculation, prepared: Prepared, day: date) -> DayForecast:
    if not calculation.corrected:
        return base_forecast(prepared.record, day)
    version = calculation.version
    # No run reaches the day after tomorrow, for which the newest version was measured without.
    after_tomorrow = horizons(prepared.inputs.slot_at, prepared.inputs.plant.timezone)[1]
    return centre_forecast(
        version,
        prepared.record,
        prepared.centre(day, version),
        day,
        fit=calculation.fit_on(day),
        needs_a_run=version != OPEN_BLEND_V7 or day != after_tomorrow,
        old_readings=calculation.old_readings,
    )


def at_the_age_of_the_readings(
    calculation: Calculation, prepared: Prepared, day: date
) -> Calculation:
    """For a day that no issue has recorded: an issue keeps to what it recorded."""
    if calculation.version != OPEN_BLEND_V7:
        return calculation
    inputs = prepared.inputs
    # Two days before the day after tomorrow is today, whose readings are still to come.
    yesterday = slot_day(inputs.slot_at, inputs.plant.timezone) - timedelta(days=1)
    last_readable = min(day - timedelta(days=METER_LAG_DAYS), yesterday)
    old = old_readings(prepared.record, day, last_readable, prepared.unlearnt_hours)
    return replace(calculation, old_readings=old)


def compute(
    calculation: Calculation, prepared: Prepared, days: tuple[date, ...]
) -> tuple[ComputedDay, ...]:
    """`days` are some of the target days of `prepared`."""
    version = calculation.version
    if version == OPEN_BLEND_V5:
        output = open_blend_v5(prepared.record, days)
    elif version == OPEN_BLEND_V5_SHARED:
        output = open_blend_v5_shared(prepared.record, days)
    elif version in CENTRE_VERSIONS:
        output = MethodOutput(
            version, tuple(_of_the_centres(calculation, prepared, day) for day in days)
        )
    elif version not in VERSIONS:
        raise UnknownVersionError(version)
    else:
        output = forecast(version, _inputs_of(prepared.inputs, days))
    return refused_by_level(checked_output(output, version, days))


def site_cutoff(day: date, plant: PlantFacts) -> datetime:
    daylight = daylight_window(day, plant.timezone, plant.site.latitude, plant.site.longitude)
    return daylight.windows[0][0] if daylight.windows else local_day_bounds(day, plant.timezone)[0]


def day_cutoff(day: date, site: WeatherSite, configuration: PlantConfiguration | None) -> datetime:
    if configuration is not None:
        return forecast_cutoff(day, configuration)
    return site_cutoff(day, site.plant)


def _row(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    version: str,
    day: date,
    issued_at: datetime,
    status: str,
    inputs: dict[str, object],
    diagnostics: dict[str, object],
    label: datetime,
    *,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    **values: object,
) -> MethodIssue:
    return MethodIssue(
        plant_id=site.facts.plant_id,
        configuration=configuration,
        facts=site.facts,
        capacity=site.capacity,
        version=version,
        slot_at=label,
        reference_at=site.slot,
        target_date=day,
        cutoff_at=day_cutoff(day, site, configuration),
        issued_at=issued_at,
        mode=site.mode.value,
        origin=origin,
        status=status,
        inputs=inputs,
        diagnostics=diagnostics,
        **values,
    )


def failure_rows(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    status: MethodIssueStatus,
    errors: dict[str, str],
    *,
    prepared: Prepared | None = None,
    days: tuple[date, ...] | None = None,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    now = max(timezone.now(), label)
    if days is None:
        zone = site.plant.timezone
        days = (
            (slot_day(site.slot, zone), *horizons(site.slot, zone))
            if prepared is None
            else prepared.inputs.target_days
        )
    return [
        _row(
            site,
            configuration,
            SERVED[0].version,
            day,
            now,
            status,
            {"provider_outcomes": errors} if prepared is None else recorded_inputs(prepared, day),
            {} if prepared is None else recorded_diagnostics(site, prepared, day),
            label,
            origin=origin,
        )
        for day in days
    ]


def history_refusal_rows(
    site: WeatherSite,
    configuration: PlantConfiguration | None,
    refusals: Mapping[date, HistoryCoverageRefusal],
    errors: dict[str, str],
    *,
    label: datetime | None = None,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    now = max(timezone.now(), label)
    return [
        _row(
            site,
            configuration,
            SERVED[0].version,
            day,
            now,
            MethodIssueStatus.SHORT_METER_HISTORY,
            {"provider_outcomes": errors},
            {
                "history_coverage": {
                    "stage": MethodIssueStatus.SHORT_METER_HISTORY,
                    "member_meter_counts": [list(pair) for pair in refusal.member_meter_counts],
                }
            },
            label,
        )
        for day, refusal in sorted(refusals.items())
    ]


def _inputs_of(inputs: MethodInput, days: tuple[date, ...]) -> MethodInput:
    if days == inputs.target_days:
        return inputs
    return replace(
        inputs, target_days=days, runs=tuple(run for run in inputs.runs if run.day in days)
    )


def recorded_inputs(
    prepared: Prepared, day: date, calculation: Calculation | None = None
) -> dict[str, object]:
    """Without a calculation, of a day that none could make."""
    recorded = {**prepared.manifest, "target_runs": prepared.target_runs[day.isoformat()]}
    plant = prepared.inputs.plant
    recorded["daylight"] = [
        t.isoformat() for t in sorted(daylight_starts(plant.site, hours_on(day, plant.timezone)))
    ]
    recorded["weather_arrived_at"] = prepared.weather_arrival(
        day, calculation.version if calculation and calculation.corrected else None
    )
    if calculation is None or calculation.version not in CENTRE_VERSIONS:
        return recorded
    if calculation.corrected:
        recorded["centre_runs"] = prepared.centre_pins(day, calculation.version)
    return recorded | {"calculation": calculation.record(day)}


def recorded_diagnostics(site: WeatherSite, prepared: Prepared, day: date) -> dict[str, object]:
    elevations = prepared.elevations[day.isoformat()]
    return {
        "dropped_meter_intervals": prepared.dropped_meter,
        "elevations_m": elevations,
        "elevation_mismatch": any(
            abs(value - site.plant.site.altitude_m) > 100 for value in elevations.values()
        ),
    }


def uncorrected(reason: object) -> dict[str, object]:
    """In the diagnostics of a day that a version of the weather centres gave its base alone."""
    return {CORRECTION: "none", "correction_withheld": str(reason)}


def checked_output(
    output: MethodOutput, version: str, target_days: tuple[date, ...]
) -> MethodOutput:
    if output.version != version or tuple(day.day for day in output.days) != target_days:
        raise ValueError("The method returned a different version or target days")
    return output


def recorded_day_payloads(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: Prepared,
    capacity: Sequence[Row],
    day: ComputedDay,
    version: str,
    issued_at: datetime,
    label: datetime,
) -> dict[str, object]:
    if day.status != "issued":
        return {}
    if day.stages_error is not None:
        log_failure(
            logger,
            "method_stages_unrecorded",
            day.stages_error,
            plant_id=site.facts.plant_id,
            day=day.day,
        )
    return figures(
        day,
        prepared.inputs.plant,
        covering(capacity, day.day),
        configuration,
        version,
        site.slot,
        issued_at,
        label=label,
        inverter_ac=() if version in WHOLE_CAP_SERIES else prepared.inverter_ac,
    )


def _connection_is_sound() -> bool:
    return connection.is_usable() and not connection.needs_rollback


@dataclass(frozen=True)
class _Unanswered:
    """Why the correction of the present version gave no forecast for a day."""

    reason: str
    may_answer_later: bool


@dataclass(frozen=True)
class _Issuance:
    site: WeatherSite
    configuration: PlantConfiguration
    prepared: Prepared
    elapsed: Callable[[], float]
    label: datetime
    origin: MethodIssueOrigin
    failed: dict[date, dict[str, str]] = field(default_factory=dict)
    unanswered: dict[date, _Unanswered] = field(default_factory=dict)

    @property
    def of_a_past_day(self) -> bool:
        return self.origin == MethodIssueOrigin.RETROSPECTIVE

    def rows(self, calculation: Calculation, days: tuple[date, ...]) -> list[MethodIssue]:
        site, prepared, version = self.site, self.prepared, calculation.version
        computed = compute(calculation, prepared, days)
        issued_at = max(timezone.now(), self.label)
        capacity = capacity_rows(site.capacity)
        rows = []
        for day in computed:
            values = recorded_day_payloads(
                site, self.configuration, prepared, capacity, day, version, issued_at, self.label
            )
            rows.append(
                _row(
                    site,
                    self.configuration,
                    version,
                    day.day,
                    issued_at,
                    day.status,
                    recorded_inputs(prepared, day.day, calculation),
                    recorded_diagnostics(site, prepared, day.day) | day_diagnostics(day),
                    self.label,
                    origin=self.origin,
                    **values,
                )
            )
        compute_seconds = self.elapsed()
        for row in rows:
            row.diagnostics["compute_seconds"] = compute_seconds
        return rows

    def log_failure(self, version: str, error: Exception) -> None:
        log_failure(
            logger,
            "method_version_failed",
            error,
            plant_id=self.site.facts.plant_id,
            version=version,
        )

    def failed_rows(self, days: tuple[date, ...], error: Exception) -> list[MethodIssue]:
        self.log_failure(SERVED[0].version, error)
        return failure_rows(
            self.site,
            self.configuration,
            MethodIssueStatus.METHOD_ERROR,
            {},
            prepared=self.prepared,
            days=days,
            label=self.label,
            origin=self.origin,
        )

    def note_failure(
        self, calculation: Calculation, days: Iterable[date], error: Exception
    ) -> None:
        self.log_failure(calculation.version, error)
        name = type(error).__name__
        for day in days:
            self.failed.setdefault(day, {})[calculation.version] = name
            self.unanswered.setdefault(day, _Unanswered(name, may_answer_later=True))

    def note_withheld(self, calculation: Calculation, day: date, why: _Unanswered) -> None:
        logger.warning(
            "method_version_withheld plant_id=%s version=%s statuses=%s",
            self.site.facts.plant_id,
            calculation.version,
            why.reason,
        )
        self.unanswered.setdefault(day, why)

    def counted_days(self, first: Calculation) -> dict[date, int]:
        """Of the record behind each target day; empty where the count fails."""
        try:
            return record_days(self.prepared.record)
        except OperationalError:
            raise
        except Exception as error:
            self.note_failure(first, self.prepared.inputs.target_days, error)
            return {}

    def rows_in_turn(self) -> list[MethodIssue]:
        """One for each target day, by the first calculation that answers."""
        days = self.prepared.inputs.target_days
        *corrections, last = (
            calculation
            for calculation in SERVED
            if not self.of_a_past_day or calculation in (SERVED[0], SERVED[-1])
        )
        counted = self.counted_days(corrections[0]) if corrections else {}
        rows: dict[date, MethodIssue] = {}
        for calculation in corrections:
            for day in days:
                if counted.get(day, 0) < MIN_METER_DAYS:
                    self.unanswered.setdefault(day, _Unanswered("short_record", False))
                elif day not in rows and (row := self.answer(calculation, day)):
                    rows[day] = row
        left = tuple(day for day in days if day not in rows)
        return [*rows.values(), *self.last_rows(last, left)]

    def answer(self, calculation: Calculation, day: date) -> MethodIssue | None:
        """None where the next calculation is to answer. A past day waits for no mail: a fault
        fails it, so that it is computed again instead of kept with less."""
        if not self.of_a_past_day and not self.centres_read(calculation, day):
            return None
        try:
            asked = at_the_age_of_the_readings(calculation, self.prepared, day)
            (row,) = self.rows(asked, (day,))
        except OperationalError:
            raise
        except WithheldError as reason:
            later = not isinstance(reason, NotLearntError)
            self.note_withheld(calculation, day, _Unanswered(str(reason), later))
            return None
        except Exception as error:
            if self.of_a_past_day:
                return self.failed_rows((day,), error)[0]
            self.note_failure(calculation, (day,), error)
            return None
        if row.status != MethodIssueStatus.ISSUED:
            self.note_withheld(calculation, day, _Unanswered(row.status, may_answer_later=True))
            return None
        return row

    def centres_read(self, calculation: Calculation, day: date) -> bool:
        try:
            with limited_savepoint(CENTRE_READ_LIMIT):
                self.prepared.centre(day, calculation.version)
        except Exception as error:
            if not isinstance(error, OperationalError) and not _connection_is_sound():
                raise
            self.note_failure(calculation, (day,), error)
            return False
        return True

    def last_rows(self, calculation: Calculation, days: tuple[date, ...]) -> list[MethodIssue]:
        if not days:
            return []
        try:
            return self.rows(calculation, days)
        except OperationalError:
            raise
        except Exception as error:
            return self.failed_rows(days, error)

    def notes(self, row: MethodIssue) -> dict[str, object]:
        """Which versions failed for the row's day and what it has instead of the correction."""
        day, present = row.target_date, SERVED[0].version
        notes: dict[str, object] = {}
        if failed := self.failed.get(day):
            notes[FAILED_VERSIONS] = failed
        if row.status != MethodIssueStatus.ISSUED:
            return notes
        why = self.unanswered.get(day)
        corrected = recorded_calculation(row.version, row.inputs).corrected
        if not corrected:
            notes |= uncorrected(why.reason if why else "no_correction_served")
        if why and not self.of_a_past_day and (corrected or why.may_answer_later):
            notes[RESERVE_FOR] = present
        return notes


def compute_rows(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: Prepared,
    elapsed: Callable[[], float],
    *,
    retry_database_errors: bool = False,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    """A database error fails every day of the call, whichever version met it, so that the whole
    call is tried again; only the runs of the weather centres may stay unread before a mail."""
    issuance = _Issuance(
        site, configuration, prepared, elapsed, site.slot if label is None else label, origin
    )
    try:
        rows = issuance.rows_in_turn()
    except OperationalError as error:
        if retry_database_errors:
            raise
        return issuance.failed_rows(prepared.inputs.target_days, error)
    for row in rows:
        row.diagnostics |= issuance.notes(row)
    return sorted(rows, key=lambda row: row.target_date)
