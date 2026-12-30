from datetime import date, datetime
from decimal import Decimal

from pyracast.plants.display_units import DisplayUnits, display_units_for
from pyracast.plants.performance import ComparedDay, ComparedInterval, ComparisonResult
from tests.support.domain import NOW


def synthetic_result(
    *,
    day: date,
    timezone_name: str,
    plant_name: str = "Hill",
    interval_minutes: int = 60,
    hours: tuple[ComparedInterval, ...],
    forecast_slot_at: datetime | None,
    units: DisplayUnits | None = None,
) -> ComparisonResult:
    display = units or display_units_for(20.0, "licensed")
    scored = [h for h in hours if h.scored and h.forecast_error_mwh is not None]
    fc_total = (
        sum(
            (abs(h.forecast_error_mwh) for h in scored if h.forecast_error_mwh is not None),
            Decimal(0),
        )
        if scored
        else None
    )
    fc_avg = (fc_total / Decimal(len(scored))) if fc_total is not None else None
    compared_day = ComparedDay(
        date=day,
        forecast_name="forecast",
        reason=None,
        forecast_slot_at=forecast_slot_at,
        forecast_updated_at=None,
        forecast_calculated_afterwards=False,
        assumed_state=None,
        provisional_production="none",
        production_sources=frozenset(),
        provisional_record_days=None,
        plan_state="none",
        daylight_intervals=len(hours),
        compared_intervals=len(scored),
        forecast_error_total_mwh=fc_total,
        forecast_error_average_mwh=fc_avg,
        forecast_error_share=None,
        plan_error_share=None,
        plan_error_total_mwh=None,
        plan_error_average_mwh=None,
        lower_error=None,
        score_intervals=len(scored),
        compared_production_mwh=sum((h.actual_energy_mwh or Decimal(0) for h in scored), Decimal(0))
        if scored
        else None,
        exposure_mwh=Decimal(0),
        positive_plan_hours=0,
        plan_matches_forecast=None,
        hours=hours,
    )
    return ComparisonResult(
        tenant_id=1,
        workspace_name="Delta",
        region_id=11,
        plant_id=11,
        plant_name=plant_name,
        configuration_id=1,
        timezone=timezone_name,
        start_date=day,
        end_date=day,
        first_forecast_date=day,
        first_daily_forecast_date=day,
        evaluated_at=NOW,
        gate=None,
        gates=(),
        beside=None,
        comparison_interval_minutes=interval_minutes,
        requested_days=1,
        counted_days=(compared_day,) if scored else (),
        daylight_intervals=len(hours),
        compared_intervals=len(scored),
        forecast_name="forecast",
        plan_state="none",
        all_provisional=False,
        forecast_error_total_mwh=fc_total,
        forecast_error_average_mwh=fc_avg,
        forecast_error_share=None,
        plan_error_share=None,
        plan_error_total_mwh=None,
        plan_error_average_mwh=None,
        lower_error=None,
        display_units=display,
        days=(compared_day,),
    )
