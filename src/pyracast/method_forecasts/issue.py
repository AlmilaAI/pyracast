import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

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
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row, capacity_rows, covering
from pyracast.plants.layout import plant_version
from pyracast.plants.models import (
    FAILED_VERSIONS,
    WHOLE_CAP_SERIES,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    PlantConfiguration,
)
from pyracast.shared_correction.centre_version import (
    CENTRE_FITS,
    OPEN_BLEND_V6,
    WithheldError,
    centre_forecast,
)
from pyracast.shared_correction.version import (
    OPEN_BLEND_V5,
    OPEN_BLEND_V5_SHARED,
    NewBaseDiagnostics,
    open_blend_v5,
    open_blend_v5_shared,
    record_days,
)
from pyracast.solar import daylight_window, forecast_cutoff

from .assemble import HistoryCoverageRefusal, HistoryThresholds, horizons, slot_day
from .computed_day import ComputedDay, RefusedDay
from .inputs import Prepared, WeatherSite
from .payloads import day_diagnostics, figures

logger = logging.getLogger(__name__)


VERSIONS = (*method.VERSIONS, OPEN_BLEND_V5, OPEN_BLEND_V5_SHARED, *CENTRE_FITS)
choose_version = method.choose_version
HISTORY_THRESHOLDS = HistoryThresholds(
    METER_LAG_DAYS,
    MIN_DAY_HOURS,
    MIN_METER_DAYS,
    MIN_METER_HOURS,
    MIN_MEMBERS,
)
LONG_RECORD_DAYS = 180
# Set to the usual version, new forecasts go back to it; stored ones keep their own.
LONG_RECORD_VERSION = OPEN_BLEND_V5_SHARED
# For the day after the forecast's own, from the first days that allow a forecast: the first that
# answers. Without any, each record's own version answers again.
TOMORROW_VERSIONS: tuple[str, ...] = (OPEN_BLEND_V6,)
# Of one statement that reads the weather centres' runs, which a morning can do without.
CENTRE_READ_LIMIT = timedelta(seconds=5)
# Above it the declared power is too low, or a direction, unit or meter point is wrong. There is
# no lower bound: standstills in a short record push a sound plant to a third.
MAX_MEAN_LEVEL = 1.05


class UnknownVersionError(ValueError):
    """Only a later release has the version."""

    def __init__(self, version: str) -> None:
        super().__init__(f"unknown_version:{version}")


def versions_by_record(prepared: Prepared) -> dict[date, str]:
    """The version of each target day's record. The correction of `open-blend-v5-shared` was
    measured on long records alone."""
    return {
        day: LONG_RECORD_VERSION if counted >= LONG_RECORD_DAYS else OPEN_BLEND_V5
        for day, counted in record_days(prepared.record).items()
    }


def version_on_record(version: str, day: date, prepared: Prepared) -> str:
    """The version itself, unless the day's record is too short for its correction."""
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
        or known.mean_level is None
        or known.mean_level <= MAX_MEAN_LEVEL
    ):
        return day
    return RefusedDay(day.day, day.members_used, known)


def refused_by_level(output: MethodOutput) -> tuple[ComputedDay, ...]:
    return tuple(map(_refused_above_level, output.days))


def compute_version(
    version: str, prepared: Prepared, days: tuple[date, ...]
) -> tuple[ComputedDay, ...]:
    """`days` are some of the target days of `prepared`."""
    if version == OPEN_BLEND_V5:
        output = open_blend_v5(prepared.record, days)
    elif version == OPEN_BLEND_V5_SHARED:
        output = open_blend_v5_shared(prepared.record, days)
    elif version in CENTRE_FITS:
        output = MethodOutput(
            version,
            tuple(
                centre_forecast(
                    version, prepared.record, prepared.centre(day, version).weather, day
                )
                for day in days
            ),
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
    versions: tuple[str, ...] | None = None,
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
            version,
            day,
            now,
            status,
            {"provider_outcomes": errors}
            if prepared is None
            else recorded_inputs(prepared, day, version),
            {} if prepared is None else recorded_diagnostics(site, prepared, day),
            label,
            origin=origin,
        )
        for version in (
            (plant_version(capacity_rows(site.capacity)),) if versions is None else versions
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
    origin: MethodIssueOrigin = MethodIssueOrigin.LIVE,
) -> list[MethodIssue]:
    label = site.slot if label is None else label
    now = max(timezone.now(), label)
    return [
        _row(
            site,
            configuration,
            OPEN_BLEND_V5,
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
            origin=origin,
        )
        for day, refusal in sorted(refusals.items())
    ]


def _inputs_of(inputs: MethodInput, days: tuple[date, ...]) -> MethodInput:
    if days == inputs.target_days:
        return inputs
    return replace(
        inputs, target_days=days, runs=tuple(run for run in inputs.runs if run.day in days)
    )


def recorded_inputs(prepared: Prepared, day: date, version: str) -> dict[str, object]:
    recorded = {**prepared.manifest, "target_runs": prepared.target_runs[day.isoformat()]}
    if version in CENTRE_FITS:
        recorded["centre_runs"] = prepared.centre(day, version).pins
    return recorded


def recorded_diagnostics(site: WeatherSite, prepared: Prepared, day: date) -> dict[str, object]:
    elevations = prepared.elevations[day.isoformat()]
    return {
        "dropped_meter_intervals": prepared.dropped_meter,
        "elevations_m": elevations,
        "elevation_mismatch": any(
            abs(value - site.plant.site.altitude_m) > 100 for value in elevations.values()
        ),
    }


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
class _Issuance:
    site: WeatherSite
    configuration: PlantConfiguration
    prepared: Prepared
    elapsed: Callable[[], float]
    label: datetime
    origin: MethodIssueOrigin
    failed: dict[date, dict[str, str]] = field(default_factory=dict)

    def rows(self, version: str, days: tuple[date, ...]) -> list[MethodIssue]:
        site, prepared = self.site, self.prepared
        computed = compute_version(version, prepared, days)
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
                    recorded_inputs(prepared, day.day, version),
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

    def log_withheld(self, version: str, reasons: str) -> None:
        logger.warning(
            "method_version_withheld plant_id=%s version=%s statuses=%s",
            self.site.facts.plant_id,
            version,
            reasons,
        )

    def failed_rows(
        self, version: str, days: tuple[date, ...], error: Exception
    ) -> list[MethodIssue]:
        self.log_failure(version, error)
        return failure_rows(
            self.site,
            self.configuration,
            MethodIssueStatus.METHOD_ERROR,
            {},
            versions=(version,),
            prepared=self.prepared,
            days=days,
            label=self.label,
            origin=self.origin,
        )

    def note_failure(self, version: str, days: tuple[date, ...], error: Exception) -> None:
        self.log_failure(version, error)
        for day in days:
            self.failed.setdefault(day, {})[version] = type(error).__name__

    def _or_none[T](
        self, version: str, days: tuple[date, ...], compute: Callable[[], T]
    ) -> T | None:
        """None where the version fails, so that another one answers."""
        try:
            return compute()
        except OperationalError:
            raise
        except WithheldError as reason:
            self.log_withheld(version, str(reason))
            return None
        except Exception as error:
            self.note_failure(version, days, error)
            return None

    def counted_days(self) -> dict[date, int]:
        """Of the record behind each target day; empty where the count fails."""
        days = self.prepared.inputs.target_days
        count = self._or_none(OPEN_BLEND_V5, days, lambda: record_days(self.prepared.record))
        return count or {}

    def may_have_long_record(self) -> bool:
        """The readings of a long record span at least its counted days."""
        inputs = self.prepared.inputs
        if not inputs.meter:
            return False
        first = slot_day(min(hour.start for hour in inputs.meter), inputs.plant.timezone)
        return (max(inputs.target_days) - first).days >= LONG_RECORD_DAYS

    def short_record_rows(self, days: tuple[date, ...]) -> list[MethodIssue]:
        if not days:
            return []
        return self._or_none(OPEN_BLEND_V5, days, lambda: self.rows(OPEN_BLEND_V5, days)) or []

    def issued_rows(self, version: str, days: tuple[date, ...]) -> list[MethodIssue]:
        rows = self.rows(version, days)
        if withheld := {row.status for row in rows if row.status != MethodIssueStatus.ISSUED}:
            self.log_withheld(version, ",".join(sorted(withheld)))
        return [row for row in rows if row.status == MethodIssueStatus.ISSUED]

    def rows_by_record(self, usual: str) -> list[MethodIssue]:
        """None for a day the usual version answers for."""
        past = self.origin == MethodIssueOrigin.RETROSPECTIVE
        corrected = usual != LONG_RECORD_VERSION
        if past and not (corrected and self.may_have_long_record()):
            return []
        counted = self.counted_days()
        rows = self.tomorrow_rows(counted) if corrected and not past else []
        answered = {row.target_date for row in rows}
        left = [day for day in counted if day not in answered]
        if not past:
            short = tuple(day for day in left if counted[day] < LONG_RECORD_DAYS)
            rows += self.short_record_rows(short)
        if corrected:
            long = tuple(day for day in left if counted[day] >= LONG_RECORD_DAYS)
            rows += self._issued_or_none(LONG_RECORD_VERSION, long)
        return rows

    def tomorrow_rows(self, counted_days: Mapping[date, int]) -> list[MethodIssue]:
        """None where the version of the day's record answers."""
        tomorrow = horizons(self.site.slot, self.prepared.inputs.plant.timezone)[0]
        if counted_days.get(tomorrow, 0) < MIN_METER_DAYS:
            return []
        for version in TOMORROW_VERSIONS:
            if self.centres_read(version, tomorrow) and (
                rows := self._issued_or_none(version, (tomorrow,))
            ):
                return rows
        return []

    def centres_read(self, version: str, day: date) -> bool:
        try:
            with limited_savepoint(CENTRE_READ_LIMIT):
                self.prepared.centre(day, version)
        except Exception as error:
            if not isinstance(error, OperationalError) and not _connection_is_sound():
                raise
            self.note_failure(version, (day,), error)
            return False
        return True

    def _issued_or_none(self, version: str, days: tuple[date, ...]) -> list[MethodIssue]:
        if not days:
            return []
        return self._or_none(version, days, lambda: self.issued_rows(version, days)) or []

    def usual_rows(self, version: str, days: tuple[date, ...]) -> list[MethodIssue]:
        try:
            return self.rows(version, days)
        except OperationalError:
            raise
        except Exception as error:
            return self.failed_rows(version, days, error)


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
    """The version is chosen for each target day by the record behind it; an estimate of a past
    day with a short record takes the usual version. A database error fails every day of the call,
    whichever version met it, so that the whole call is tried again; only the runs of the weather
    centres may stay unread. A row names the versions that failed before its own."""
    issuance = _Issuance(
        site, configuration, prepared, elapsed, site.slot if label is None else label, origin
    )
    usual = choose_version(prepared.inputs.plant.layouts_by_date)
    target_days = prepared.inputs.target_days
    try:
        rows = issuance.rows_by_record(usual)
        done = {row.target_date for row in rows}
        if days := tuple(day for day in target_days if day not in done):
            rows += issuance.usual_rows(usual, days)
    except OperationalError as error:
        if retry_database_errors:
            raise
        return issuance.failed_rows(usual, target_days, error)
    for row in rows:
        if failed := issuance.failed.get(row.target_date):
            row.diagnostics[FAILED_VERSIONS] = failed
    return sorted(rows, key=lambda row: row.target_date)
