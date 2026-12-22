from pyracast.forecasts.faults import DamagedStoredDataError, decoding, log_fault
from pyracast.plants.models import ForecastSeries, MethodIssue, MethodIssueVersion

SETTLED_RECORD_DAYS = 14


def forecast_record_days(
    issue: MethodIssue, version: MethodIssueVersion | None = None
) -> int | None:
    """Days of the plant's own production behind the shown figures, where the forecast method
    can issue from a short record."""
    if issue.version != ForecastSeries.OPEN_BLEND_V5:
        return None
    diagnostics = issue.diagnostics if version is None else version.diagnostics
    try:
        with decoding("method_issue", issue.pk):
            days = diagnostics["method"]["record_days"]
            if type(days) is not int or days < 0:
                raise ValueError("A stored forecast needs a count of record days.")
            return days
    except DamagedStoredDataError as damage:
        log_fault("plant", issue.plant_id, issue.target_date, "record_days", damage)
        return None


def is_provisional(record_days: int | None) -> bool:
    return record_days is not None and record_days < SETTLED_RECORD_DAYS
