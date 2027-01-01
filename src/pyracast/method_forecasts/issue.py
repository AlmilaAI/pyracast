import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any

from django.db import OperationalError, connection, transaction
from django.utils import timezone

from pyracast.background.failures import log_failure
from pyracast.db import limited_savepoint
from pyracast.forecast_method.blend import MIN_MEMBERS
from pyracast.forecast_method.contract import DayForecast, MethodOutput, PlantFacts
from pyracast.forecast_method.levels import (
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
)
from pyracast.forecast_method.weather_selection import daylight_starts, hours_on
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, covering
from pyracast.plants.layout import method_cap_mw
from pyracast.plants.models import (
    CORRECTION,
    FAILED_VERSIONS,
    RESERVE_FOR,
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
from pyracast.shared_correction.correction_file import DamagedCorrectionFileError
from pyracast.shared_correction.old_readings import old_readings
from pyracast.shared_correction.version import (
    BasedDay,
    BaseDiagnostics,
    base_forecast,
    record_days,
)
from pyracast.solar import daylight_window, forecast_cutoff
from pyracast.stored_data import DamagedStoredDataError
from pyracast.weather_centres.damaged_runs import empty_damaged_run

from .assemble import HistoryCoverageRefusal, HistoryThresholds
from .calculation import DUAL_AXIS, Calculation, recorded_calculation, shared_fit_applies
from .computed_day import ComputedDay, RefusedDay
from .gate import horizons, slot_day
from .inputs import (
    Prepared,
    PreparedCall,
    WeatherSite,
    for_target,
    last_meter_day,
    ordinary_history,
)
from .payloads import day_diagnostics, figures
from .yesterday import Refusal, YesterdayRefusedError, judgement

logger = logging.getLogger(__name__)


HISTORY_THRESHOLDS = HistoryThresholds(
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
    MIN_MEMBERS,
)


def calculations_in_turn(present: str) -> tuple[Calculation, ...]:
    """For every live day the first that answers, from the first days that allow a forecast; the
    last gives a day its status whatever that is. A past day takes the first and the last alone."""
    corrections = dict.fromkeys((Calculation(present), Calculation(OPEN_BLEND_V6)))
    return (*corrections, Calculation(present, corrected=False))


SERVED = calculations_in_turn(PRESENT_VERSION)
# Of one statement that reads the weather centres' runs, which a morning can do without.
CENTRE_READ_LIMIT = timedelta(seconds=5)


class UnknownVersionError(ValueError):
    """The recorded version is unavailable in this release."""

    def __init__(self, version: str) -> None:
        super().__init__(f"unknown_version:{version}")


def can_compute(version: str, inputs: Mapping[str, Any]) -> bool:
    """Whether this release has the recorded version and fit."""
    return version in CENTRE_VERSIONS and recorded_calculation(version, inputs).is_known


def served_after(calculation: Calculation) -> tuple[Calculation, ...]:
    """All for a version that is not served."""
    served = calculation.unpinned
    return SERVED[SERVED.index(served) + 1 :] if served in SERVED else SERVED


def no_correction_for_dcac(day: date, rows: Sequence[Row], basis: str) -> bool:
    """Whether every correction refuses the day for the whole plant's panels over its cap. Not read
    from a stored refusal, which can be of an outage, of another capacity or of an earlier release.
    """
    row = covering(rows, day)
    dcac = row.dc_capacity_mw / method_cap_mw(row, basis)
    corrections = [calculation for calculation in SERVED if calculation.corrected]
    try:
        return bool(corrections) and not any(
            calculation.answers_for_dcac(day, dcac) for calculation in corrections
        )
    except DamagedCorrectionFileError, WithheldError:
        return False


def stands_above_level(day: DayForecast) -> bool:
    known = day.diagnostics
    return day.status == "issued" and isinstance(known, BaseDiagnostics) and known.is_above_level


def _refused_above_level(day: DayForecast) -> ComputedDay:
    if not stands_above_level(day):
        return day
    return RefusedDay(day.day, day.members_used, day.diagnostics)


def refused_by_level(output: MethodOutput) -> tuple[ComputedDay, ...]:
    return tuple(map(_refused_above_level, output.days))


def _forecast_day(calculation: Calculation, prepared: PreparedCall, day: date) -> DayForecast:
    whole = _whole_plant_day(calculation, prepared, day)
    return prepared.losses.laid_on(
        whole, whole.uncapped_mw if isinstance(whole, BasedDay) else None
    )


def _full(prepared: PreparedCall) -> Prepared:
    if not isinstance(prepared, Prepared):
        raise TypeError("Full preparation required.")
    return prepared


def _whole_plant_day(calculation: Calculation, prepared: PreparedCall, day: date) -> DayForecast:
    if not calculation.corrected:
        return base_forecast(_full(prepared).record_for(day), day)
    version = calculation.version
    # Only v7 was measured without a centre run for the day after tomorrow.
    after_tomorrow = horizons(prepared.slot_at, prepared.plant.timezone)[1]
    work = prepared.days if version == OPEN_BLEND_V7 else None
    if work and day in work.applied:
        return work.applied[day][1]
    full = _full(prepared)
    return centre_forecast(
        version,
        full.record_for(day),
        full.centre(day, version),
        day,
        fit=calculation.fit_on(day),
        needs_a_run=version != OPEN_BLEND_V7 or day != after_tomorrow,
        old_readings=calculation.old_readings,
        lag=calculation.lag_on(day),
        accept=judgement(full, day),
        **({"keep": work.made} if work and work.keep else {}),
    )


def at_the_age_of_the_readings(
    calculation: Calculation, prepared: PreparedCall, day: date
) -> Calculation:
    """For a day that no issue has recorded: an issue keeps to what it recorded."""
    if calculation.version != OPEN_BLEND_V7:
        return calculation
    if prepared.days and day in prepared.days.applied:
        return prepared.days.applied[day][0]
    knowing = replace(calculation, read_through=prepared.read_through)
    old = old_readings(
        _full(prepared).record_for(day),
        day,
        last_readable(prepared, day),
        prepared.unlearnt_hours,
        knowing.lag_on(day),
    )
    return replace(knowing, old_readings=old)


def last_readable(prepared: PreparedCall, day: date) -> date:
    # Two days before the day after tomorrow is today, whose readings are still to come.
    return last_meter_day(
        prepared.slot_at, prepared.plant.timezone, day, read_through=prepared.read_through
    )


def forecast(
    calculation: Calculation, prepared: PreparedCall, days: tuple[date, ...]
) -> MethodOutput:
    return MethodOutput(
        calculation.version, tuple(_forecast_day(calculation, prepared, day) for day in days)
    )


def compute(
    calculation: Calculation, prepared: PreparedCall, days: tuple[date, ...]
) -> tuple[ComputedDay, ...]:
    if calculation.version not in CENTRE_VERSIONS:
        raise UnknownVersionError(calculation.version)
    output = forecast(calculation, prepared, days)
    return refused_by_level(checked_output(output, calculation.version, days))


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
    prepared: PreparedCall | None = None,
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
            else prepared.target_days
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


def recorded_inputs(
    prepared: PreparedCall, day: date, calculation: Calculation | None = None
) -> dict[str, object]:
    """Without a calculation, of a day that none could make."""
    recorded = {**prepared.manifest, "target_runs": prepared.target_runs[day.isoformat()]}
    plant = prepared.plant
    recorded["daylight"] = [
        t.isoformat() for t in sorted(daylight_starts(plant.site, hours_on(day, plant.timezone)))
    ]
    recorded["weather_arrived_at"] = prepared.weather_arrival(
        day, calculation.version if calculation and calculation.corrected else None
    )
    if calculation is None:
        return recorded
    if calculation.corrected:
        recorded["centre_runs"] = prepared.centre_pins(day, calculation.version)
    record = calculation.record(day)
    through = prepared.read_through
    if through is not None and through == day - timedelta(days=METER_LAG_DAYS):
        # Unlike yesterday's readings, those of this day teach the base and every version.
        record["read_through"] = through.isoformat()
    return recorded | {"calculation": record}


def recorded_diagnostics(site: WeatherSite, prepared: PreparedCall, day: date) -> dict[str, object]:
    elevations = prepared.elevations[day.isoformat()]
    return {
        "dropped_meter_intervals": prepared.dropped_meter,
        "elevations_m": elevations,
        "elevation_mismatch": any(
            abs(value - site.plant.site.altitude_m) > 100 for value in elevations.values()
        ),
        "equipment_out": prepared.equipment_out,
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
    prepared: PreparedCall,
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
        prepared.plant,
        covering(capacity, day.day),
        configuration,
        version,
        site.slot,
        issued_at,
        label=label,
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
    prepared: PreparedCall
    elapsed: Callable[[], float]
    label: datetime
    origin: MethodIssueOrigin
    failed: dict[date, dict[str, str]] = field(default_factory=dict)
    unanswered: dict[date, _Unanswered] = field(default_factory=dict)
    # Of a stored round made again: its version keeps to the fit that the round records.
    recorded: Calculation | None = None

    @property
    def of_a_past_day(self) -> bool:
        return self.origin == MethodIssueOrigin.RETROSPECTIVE

    def asked(self, calculation: Calculation, day: date) -> Calculation:
        recorded = self.recorded
        if recorded is not None and recorded.version == calculation.version:
            calculation = replace(calculation, fit=recorded.fit)
        return at_the_age_of_the_readings(calculation, self.prepared, day)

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
            if (
                version == OPEN_BLEND_V7
                and prepared.days is not None
                and (past := prepared.days.source.get(row.target_date))
            ):
                row.diagnostics["past"] = past
        return rows

    def log_failure(self, version: str, error: Exception) -> None:
        log_failure(
            logger,
            "method_version_failed",
            error,
            plant_id=self.site.facts.plant_id,
            version=version,
        )
        if isinstance(error, DamagedStoredDataError) and error.kind == "centre_run":
            transaction.on_commit(partial(empty_damaged_run, error.identity), robust=True)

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

    def counted_days(self, first: Calculation, days: tuple[date, ...]) -> dict[date, int]:
        """Of the record behind each target day; empty where the count fails."""
        work = self.prepared.days
        if work and work.applied.keys() >= set(days):
            return dict.fromkeys(work.applied, MIN_METER_DAYS)
        try:
            return record_days(_full(self.prepared).record_for(max(days)))
        except OperationalError:
            raise
        except Exception as error:
            self.note_failure(first, days, error)
            return {}

    def rows_in_turn(self, days: tuple[date, ...]) -> list[MethodIssue]:
        """One for each target day, by the first calculation that answers."""
        if self.prepared.clock_by_day:
            return [
                row
                for day in days
                for row in replace(self, prepared=for_target(self.prepared, day)).rows_in_turn(
                    (day,)
                )
            ]
        eligible = tuple(
            day for day in days if shared_fit_applies(self.prepared.plant.layouts_by_date, day)
        )
        base_only = tuple(day for day in days if day not in eligible)
        for day in base_only:
            self.unanswered[day] = _Unanswered(DUAL_AXIS, False)
        rows = self.rows_with_fits(eligible) if eligible else []
        if base_only:
            rows.extend(self.base_rows(SERVED[-1], base_only))
        return rows

    def rows_with_fits(self, days: tuple[date, ...]) -> list[MethodIssue]:
        *corrections, last = (
            calculation
            for calculation in SERVED
            if not self.of_a_past_day or calculation in (SERVED[0], SERVED[-1])
        )
        counted = self.counted_days(corrections[0], days) if corrections else {}
        rows: dict[date, MethodIssue] = {}
        fallback: _Issuance | None = None
        ordinary_counts: dict[date, int] = {}
        for calculation in corrections:
            for day in days:
                if day in rows:
                    continue
                if counted.get(day, 0) < MIN_METER_DAYS:
                    self.unanswered.setdefault(day, _Unanswered("short_record", False))
                elif row := self.answer(calculation, day):
                    rows[day] = row
                    continue
                # A refusal may be unrelated to the meter. Each lower tier starts masked.
                if not self.prepared.ordinary or day in self.failed:
                    continue
                if fallback is None:
                    fallback = replace(self, prepared=ordinary_history(self.prepared))
                if day not in ordinary_counts:
                    ordinary_counts[day] = fallback.counted_days(calculation, (day,)).get(day, 0)
                if ordinary_counts[day] >= MIN_METER_DAYS and (
                    row := fallback.answer(calculation, day)
                ):
                    if calculation == SERVED[0]:
                        self.unanswered.pop(day, None)
                    rows[day] = row
        left = tuple(day for day in days if day not in rows)
        return [*rows.values(), *self.base_rows(last, left, fallback)]

    def base_rows(
        self, last: Calculation, days: tuple[date, ...], fallback: _Issuance | None = None
    ) -> list[MethodIssue]:
        rows = self.last_rows(last, days)
        for index, row in enumerate(rows):
            day = row.target_date
            if (
                self.prepared.ordinary
                and day not in self.failed
                and row.status not in (MethodIssueStatus.ISSUED, MethodIssueStatus.METHOD_ERROR)
            ):
                if fallback is None:
                    fallback = replace(self, prepared=ordinary_history(self.prepared))
                retry = fallback.last_rows(last, (day,))[0]
                if retry.status in (MethodIssueStatus.ISSUED, MethodIssueStatus.METHOD_ERROR):
                    rows[index] = retry
        return rows

    def _applied(self, calculation: Calculation, day: date) -> bool:
        return (
            calculation.version == OPEN_BLEND_V7
            and self.prepared.days is not None
            and day in self.prepared.days.applied
        )

    def answer(self, calculation: Calculation, day: date) -> MethodIssue | None:
        """None where the next calculation is to answer. A past day waits for no mail: a fault
        fails it, so that it is computed again instead of kept with less."""
        if (
            not self.of_a_past_day
            and not self._applied(calculation, day)
            and not self.centres_read(calculation, day)
        ):
            return None
        try:
            (row,) = self.rows(self.asked(calculation, day), (day,))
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
    prepared: PreparedCall,
    elapsed: Callable[[], float],
    *,
    retry_database_errors: bool = False,
    label: datetime | None = None,
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
    recorded: Calculation | None = None,
) -> list[MethodIssue]:
    """A database error fails every day of the call, whichever version met it, so that the whole
    call is tried again; only the runs of the weather centres may stay unread before a mail."""
    issuance = _Issuance(
        site,
        configuration,
        prepared,
        elapsed,
        site.slot if label is None else label,
        origin,
        recorded=recorded,
    )
    try:
        rows = issuance.rows_in_turn(prepared.target_days)
    except OperationalError as error:
        if retry_database_errors:
            raise
        return issuance.failed_rows(prepared.target_days, error)
    for row in rows:
        row.diagnostics |= issuance.notes(row)
    return sorted(rows, key=lambda row: row.target_date)


def row_that_knows_yesterday(
    site: WeatherSite,
    configuration: PlantConfiguration,
    prepared: PreparedCall,
    elapsed: Callable[[], float],
    *,
    label: datetime,
    recorded: Calculation | None = None,
) -> MethodIssue | Refusal:
    """The present correction alone answers. Without a row the forecast that knows no reading of
    yesterday stands, by whichever calculation gives it; a fault here must not cost it."""
    issuance = _Issuance(
        site, configuration, prepared, elapsed, label, MethodIssueOrigin.LIVE, recorded=recorded
    )
    present, (day,) = SERVED[0], prepared.target_days
    if issuance.counted_days(present, (day,)).get(day, 0) < MIN_METER_DAYS:
        return Refusal.NO_FORECAST
    if not issuance.centres_read(present, day):
        return Refusal.FAILED
    try:
        (row,) = issuance.rows(issuance.asked(present, day), (day,))
    except OperationalError:
        raise
    except YesterdayRefusedError as refused:
        return refused.why
    except WithheldError:
        return Refusal.WITHHELD
    except Exception as error:
        issuance.log_failure(present.version, error)
        return Refusal.FAILED
    return row if row.status == MethodIssueStatus.ISSUED else Refusal.WITHHELD
