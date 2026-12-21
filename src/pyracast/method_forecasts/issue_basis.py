from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Literal

from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.forecasts.faults import DamagedStoredDataError, decoding, log_fault
from pyracast.method_forecasts.inputs import meter_window, recorded_call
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
    issues_by_id,
    versions_by_id,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueVersion,
)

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
    latest_usable_production_day: date | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            **asdict(self),
            "history_from": self.history_from.isoformat() if self.history_from else None,
            "history_through": self.history_through.isoformat() if self.history_through else None,
            "latest_usable_production_day": (
                self.latest_usable_production_day.isoformat()
                if self.latest_usable_production_day
                else None
            ),
        }


def _window(issue: MethodIssue, rows: Sequence[Row]) -> tuple[date | None, date | None]:
    if not isinstance(issue.inputs, dict) or not {
        "site",
        "as_of",
        "weather_ids",
        "meter_snapshot_ids",
    }.issubset(issue.inputs):
        return None, None
    call = recorded_call(issue)
    zone = call.site.plant.timezone
    if issue.configuration is None or zone != issue.configuration.timezone:
        raise ValueError("Inconsistent forecast time zone.")
    window = meter_window(call.site, call.meter_known_by, rows=rows)
    first = local_day(window.start, zone)
    if first > issue.target_date:
        raise ValueError("History starts after forecast day.")
    last = min(
        issue.target_date - timedelta(days=METER_LAG_DAYS),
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


def _basis(
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None = None,
    include_latest_production: bool = False,
    latest_production_cache: LatestProductionCache | None = None,
) -> ForecastBasis:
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
    first, last = _window(issue, rows)
    raw_diag = version.diagnostics if version is not None else issue.diagnostics
    diagnostics = raw_diag if isinstance(raw_diag, dict) else {}
    method = diagnostics.get("method")
    days = method.get("meter_days") if isinstance(method, dict) else None
    simulated = issue.origin == MethodIssueOrigin.RETROSPECTIVE
    assumed = diagnostics.get("configuration_assumed")
    latest_production = (
        latest_usable_production_day(
            issue,
            version=version,
            rows=rows,
            cache=latest_production_cache,
        )
        if include_latest_production
        else None
    )
    return ForecastBasis(
        capacity,
        limit,
        _limit_kind(row, basis, limit),
        basis,
        first,
        last,
        days if isinstance(days, int) and not isinstance(days, bool) and days >= 0 else None,
        simulated,
        assumed if simulated and isinstance(assumed, bool) else None,
        latest_production,
    )


def safe_forecast_basis(
    issue: MethodIssue,
    *,
    version: MethodIssueVersion | None = None,
    include_latest_production: bool = False,
    latest_production_cache: LatestProductionCache | None = None,
) -> ForecastBasis | None:
    try:
        with decoding("method_issue", issue.pk):
            return _basis(
                issue,
                version=version,
                include_latest_production=include_latest_production,
                latest_production_cache=latest_production_cache,
            )
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "forecast_basis", damage)
        return None


def forecast_basis_payload(
    source: Chosen | Issued | MethodIssue | None,
    *,
    include_latest_production: bool = False,
    latest_production_cache: LatestProductionCache | None = None,
) -> dict[str, object] | None:
    issue = source.issue if isinstance(source, (Chosen, Issued)) else source
    version = source.version if isinstance(source, Chosen) else None
    basis = (
        safe_forecast_basis(
            issue,
            version=version,
            include_latest_production=include_latest_production,
            latest_production_cache=latest_production_cache,
        )
        if issue
        else None
    )
    return basis.as_dict() if basis else None


def forecast_basis_with_latest_production() -> Callable[
    [Chosen | Issued | MethodIssue | None], dict[str, object] | None
]:
    cache = LatestProductionCache()

    def read(source: Chosen | Issued | MethodIssue | None) -> dict[str, object] | None:
        return forecast_basis_payload(
            source,
            include_latest_production=True,
            latest_production_cache=cache,
        )

    return read


def forecast_basis_by_id(plant_id: int, ids: Collection[int]) -> dict[int, dict[str, object]]:
    return {
        pk: basis.as_dict()
        for pk, issue in issues_by_id(plant_id, ids).items()
        if (basis := safe_forecast_basis(issue)) is not None
    }


def forecast_basis_by_key(
    plant_id: int, keys: Collection[tuple[int, int | None]]
) -> dict[tuple[int, int | None], dict[str, object]]:
    if not keys:
        return {}
    issues = issues_by_id(plant_id, {issue_id for issue_id, _ in keys})
    versions = versions_by_id(plant_id, {ver_id for _, ver_id in keys if ver_id is not None})
    bases: dict[tuple[int, int | None], dict[str, object]] = {}
    for issue_id, ver_id in keys:
        issue = issues.get(issue_id)
        if issue is None:
            continue
        version = versions.get(ver_id) if ver_id is not None else None
        if ver_id is not None and (version is None or version.issue_id != issue_id):
            continue
        basis = safe_forecast_basis(issue, version=version)
        if basis is not None:
            bases[(issue_id, ver_id)] = basis.as_dict()
    return bases
