import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];
export type ComparisonVerdict =
    components["schemas"]["ComparisonVerdictOutput"];
export type ComparisonCloser = components["schemas"]["ComparisonCloserEnum"];

export function rangeTotals(data: Performance) {
    const plan = data.plan_comparison;
    if (
        !plan ||
        plan.compared_hour_days < 2 ||
        plan.forecast_hourly_mae_mwh == null ||
        plan.plan_hourly_mae_mwh == null ||
        plan.forecast_hourly_error_sum_mwh == null ||
        plan.plan_hourly_error_sum_mwh == null
    )
        return null;
    return {
        forecast: {
            average: plan.forecast_hourly_mae_mwh,
            total: plan.forecast_hourly_error_sum_mwh,
        },
        plan: {
            average: plan.plan_hourly_mae_mwh,
            total: plan.plan_hourly_error_sum_mwh,
        },
        averageVerdict: plan.hourly_verdict,
        totalVerdict: plan.hourly_total_verdict,
        hours: plan.matched_hours,
        days: plan.compared_hour_days,
        requested: data.days.length,
    };
}

export function rangeCoverage(hours: number, days: number, requested: number) {
    return {
        hours,
        days,
        requested,
        coverage: days < requested ? "partial" : "all",
    };
}

export function planDayCoverage(data: Performance) {
    const count = data.plan_comparison?.compared_plan_days ?? 0;
    const total = data.days.filter(
        (day) => day.plan_comparison?.planned_energy_mwh != null,
    ).length;
    return count > 0 && count < total ? { count, total } : null;
}

export function headToHead(day: ComparisonDayData) {
    return (
        !!day.plan_comparison?.measurement_basis_matches &&
        day.plan_comparison.forecast_slot_at != null
    );
}

export function hourlyScores(day: ComparisonDayData) {
    const plan = day.plan_comparison;
    if (headToHead(day) && plan?.forecast_hourly_mae_mwh != null) {
        return {
            forecast: plan.forecast_hourly_mae_mwh,
            plan: plan.plan_hourly_mae_mwh,
            hours: plan.matched_hours,
            verdict: plan.hourly_verdict,
        };
    }
    return {
        forecast: day.interval_mae_mw,
        plan: null,
        hours: day.matched_intervals,
        verdict: null,
    };
}

export function hasComparisonValues(day: ComparisonDayData) {
    return (
        day.measured_energy_mwh != null ||
        day.predicted_energy_mwh != null ||
        day.plan_comparison?.planned_energy_mwh != null ||
        day.counted_forecasts?.sale.energy_mwh != null ||
        day.counted_forecasts?.plan.energy_mwh != null ||
        day.hours.some(
            (hour) =>
                hour.measured_energy_mwh != null ||
                hour.predicted_energy_mwh != null,
        ) ||
        !!day.plan_comparison?.hours.length
    );
}
