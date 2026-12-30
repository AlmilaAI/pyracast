import logging
from collections import OrderedDict
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from typing import Literal

from django.db import DatabaseError

from pyracast.background.failures import log_failure
from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.method_forecasts.calculation import recorded_calculation
from pyracast.method_forecasts.inputs import recorded_call
from pyracast.method_forecasts.latest_production import (
    LatestProductionCache,
    latest_usable_production_day,
)
from pyracast.plants.capacity import Row, covering, local_day
from pyracast.plants.forecasting import stored_figure
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import (
    Issued,
    capacity_rows_for_source,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
)
from pyracast.stored_data import DamagedStoredDataError, decoding, log_fault

type LimitKind = Literal["export_limit", "inverter_capacity"]


@dataclass(frozen=True, slots=True)
class ForecastBasis:
    panel_capacity_mwp: float
    limit_mw: float | None
    limit_kind: LimitKind | None
    measurement_basis: MeasurementBasis
    history_from: date | None
    history_through: date | None
    meter_days: int | None
    simulated: bool
    configuration_assumed: bool | None

    def as_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "history_from": self.history_from.isoformat() if self.history_from else None,
            "history_through": self.history_through.isoformat() if self.history_through else None,
        }


def _window(
    issue: MethodIssue, version: MethodIssueVersion | None, rows: Sequence[Row]
) -> tuple[date | None, date | None]:
    if not isinstance(issue.inputs, dict) or not {
        "site",
        "as_of",
        "weather_ids",
        "meter_snapshot_ids",
    }.issubset(issue.inputs):
        return None, None
    call = recorded_call(issue)
    if version is not None:
        # An update may have learnt from fewer days than the round did.
        call = replace(call, calculation=recorded_calculation(issue.version, version.inputs))
    zone = call.site.plant.timezone
    if issue.configuration is None or zone != issue.configuration.timezone:
        raise ValueError("Inconsistent forecast time zone.")
    window = call.window_from(rows)
    first = local_day(window.start, zone)
    if first > issue.target_date:
        raise ValueError("History starts after forecast day.")
    last = min(
        call.read_through or issue.target_date - timedelta(days=METER_LAG_DAYS),
        local_day(window.end - timedelta(seconds=1), zone),
    )
    return first, last if last >= first else None


def _limit_kind(row: Row, basis: MeasurementBasis, limit: float | None) -> LimitKind | None:
    if limit is None:
        return None
    if limit <= 0:
        raise ValueError("Invalid forecast limit.")
    if basis == MeasurementBasis.AC_GENERATION or (
        row.inverter_capacity_mw is not None
        and row.export_limit_mw is not None
        and row.inverter_capacity_mw < row.export_limit_mw
        and abs(limit - row.inverter_capacity_mw) <= 1e-9
    ):
        return "inverter_capacity"
    return "export_limit"


def _basis_with_rows(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> tuple[ForecastBasis, tuple[Row, ...]]:
    configuration = issue.configuration
    capacity_obj = version.capacity if version is not None else issue.capacity
    if configuration is None or any(
        source.plant_id != issue.plant_id for source in (configuration, capacity_obj, issue.facts)
    ):
        raise ValueError("Inconsistent forecast plant.")
    rows = capacity_rows_for_source(issue, version)
    row = covering(rows, issue.target_date)
    payloads = version.payloads if version is not None else issue.payloads
    if not payloads or not isinstance(hour := payloads["60"], dict):
        raise ValueError("Invalid hourly forecast.")
    recorded = hour["configuration"]
    if not isinstance(recorded, dict):
        raise ValueError("Invalid forecast configuration.")
    basis = MeasurementBasis(recorded.get("measurement_basis", configuration.measurement_basis))
    capacity = stored_figure(recorded.get("dc_capacity_mw", row.dc_capacity_mw))
    if capacity is None or capacity <= 0:
        raise ValueError("Invalid forecast panel capacity.")
    limit = stored_figure(hour.get("limit_mw"))
    first, last = _window(issue, version, rows)
    raw_diag = version.diagnostics if version is not None else issue.diagnostics
    diagnostics = raw_diag if isinstance(raw_diag, dict) else {}
    method = diagnostics.get("method")
    days = method.get("meter_days") if isinstance(method, dict) else None
    simulated = issue.origin == MethodIssueOrigin.RETROSPECTIVE
    assumed = diagnostics.get("configuration_assumed")
    return (
        ForecastBasis(
            capacity,
            limit,
            _limit_kind(row, basis, limit),
            basis,
            first,
            last,
            days if isinstance(days, int) and not isinstance(days, bool) and days >= 0 else None,
            simulated,
            assumed if simulated and isinstance(assumed, bool) else None,
        ),
        rows,
    )


def _safe_basis_with_rows(
    issue: MethodIssue, *, version: MethodIssueVersion | None = None
) -> tuple[ForecastBasis, tuple[Row, ...]] | None:
    try:
        with decoding("method_issue", issue.pk):
            return _basis_with_rows(issue, version=version)
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "forecast_basis", damage)
        return None


LATEST_USABLE_PRODUCTION_WARNING_DAYS = METER_LAG_DAYS + 3


def latest_usable_production_is_behind(forecast_date: date, latest_day: date | None) -> bool:
    return (
        latest_day is not None
        and (forecast_date - latest_day).days > LATEST_USABLE_PRODUCTION_WARNING_DAYS
    )


def safe_latest_usable_production_day(
    issue: MethodIssue, version: MethodIssueVersion | None = None
) -> date | None:
    try:
        rows = capacity_rows_for_source(issue, version)
        return latest_usable_production_day(issue, version=version, rows=rows)
    except DatabaseError:
        raise
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "latest_usable_production", damage)
    except Exception as error:
        log_failure(
            logging.getLogger(__name__),
            "notification_production_read_failed",
            error,
            issue_id=issue.pk,
        )
    return None


def forecast_basis_payload(source: Chosen) -> dict[str, object] | None:
    if source.issue is None:
        return None
    resolved = _safe_basis_with_rows(source.issue, version=source.version)
    return resolved[0].as_dict() if resolved else None


# A stored issue or version never changes and pins, or cuts off in time, every reading it was made
# from: the answer holds as long as the process, and a release starts a new one. Only for the days
# read: the forecast page and the mail must notice when readings cannot be read.
_KEPT_LATEST_DAYS = 4096
_latest_days: OrderedDict[tuple[int, int | None], date | None] = OrderedDict()


def _kept_latest_day(
    issue: MethodIssue,
    version: MethodIssueVersion | None,
    rows: Sequence[Row],
    cache: LatestProductionCache,
) -> date | None:
    key = (issue.pk, None if version is None else version.pk)
    with suppress(KeyError):
        return _latest_days[key]
    day = latest_usable_production_day(issue, version=version, rows=rows, cache=cache)
    _latest_days[key] = day
    if len(_latest_days) > _KEPT_LATEST_DAYS:
        _latest_days.popitem(last=False)
    return day


def forecast_basis_with_latest_production() -> Callable[
    [Chosen | Issued | MethodIssue | None], dict[str, object] | None
]:
    cache = LatestProductionCache()

    def read(source: Chosen | Issued | MethodIssue | None) -> dict[str, object] | None:
        issue = source.issue if isinstance(source, (Chosen, Issued)) else source
        if issue is None:
            return None
        version = source.version if isinstance(source, Chosen) else None
        resolved = _safe_basis_with_rows(issue, version=version)
        if resolved is None:
            return None
        basis, rows = resolved
        latest_day = _kept_latest_day(issue, version, rows, cache)
        return {
            **basis.as_dict(),
            "latest_usable_production_day": (
                latest_day.isoformat() if latest_day is not None else None
            ),
        }

    return read
