from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from pyracast.method_forecasts.other_figure import Assumption
from pyracast.notifications.presentation import ForecastReport, OtherDay, ReportDay, ReportInterval
from pyracast.plants.display_units import display_units_for

TODAY, TOMORROW = date(2026, 10, 26), date(2026, 10, 27)


def report_interval(hour: int, energy: float | None, outage: float | None = None) -> ReportInterval:
    start = datetime(2026, 10, 26, hour, tzinfo=UTC)
    return ReportInterval(
        start=start,
        end=start + timedelta(hours=1),
        energy=energy,
        outage_energy=outage,
        complete=energy is not None,
        outage_complete=outage is not None,
    )


def report_day(
    day: date,
    total: float | None = 12.5,
    *,
    coverage: float = 1.0,
    outage_total: float | None = None,
    outage: bool = False,
    status: str | None = None,
    intervals: tuple[ReportInterval, ...] = (),
) -> ReportDay:
    shown = ReportDay(
        day=day,
        slot_at=datetime(2026, 10, 26, 13, 2, tzinfo=UTC),
        total=total,
        partial=0.0,
        coverage=coverage,
        outage_total=outage_total,
        outage_partial=0.0,
        outage_coverage=1.0 if outage_total is not None else 0.0,
        has_outage=outage,
        intervals=intervals,
        outage_status=status,
    )
    if outage_total is None or status == "unknown_impact":
        return shown
    return replace(shown, other=OtherDay(Assumption.NO_OUTAGE, shown))


def forecast_report(*days: ReportDay, stale: bool = False) -> ForecastReport:
    return ForecastReport(
        tenant_id=3,
        region_id=9,
        workspace_name="Delta",
        show_plant_id=False,
        plant_name="=unsafe\x01",
        timezone="Europe/Berlin",
        prepared_at=datetime(2026, 10, 26, 13, 5, tzinfo=UTC),
        days=days
        or (
            report_day(TODAY, intervals=(report_interval(10, 0.5), report_interval(11, None))),
            report_day(TOMORROW),
        ),
        display_units=display_units_for(None, None),
        stale=stale,
    )
