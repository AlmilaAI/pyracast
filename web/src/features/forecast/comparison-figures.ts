import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];

export type Closer =
    { kind: "equal" } | { kind: "forecast" | "plan"; margin: number };

const exactHundredthsLimit = 1e13;

export function closer(forecast: number, plan: number): Closer;
export function closer(
    forecast: number | null,
    plan: number | null,
): Closer | null;
export function closer(
    forecast: number | null,
    plan: number | null,
): Closer | null {
    if (forecast == null || plan == null) return null;
    const gap = difference(Math.abs(forecast), Math.abs(plan));
    if (gap === 0) return { kind: "equal" };
    return {
        kind: gap < 0 ? "forecast" : "plan",
        margin: Math.abs(gap),
    };
}

function hundredths(value: number) {
    return Math.round(value * 100);
}

export function hourlyErrorShare(
    margin: number,
    forecast: number,
    plan: number,
) {
    const larger = Math.max(forecast, plan);
    if (larger >= exactHundredthsLimit)
        return Math.round((margin / larger) * 100);
    const denominator = BigInt(hundredths(larger));
    return Number(
        (BigInt(hundredths(margin)) * 100n + denominator / 2n) / denominator,
    );
}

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

function difference(value: number, actual: number) {
    if (Math.max(Math.abs(value), Math.abs(actual)) >= exactHundredthsLimit)
        return value - actual;
    return (hundredths(value) - hundredths(actual)) / 100;
}

export function fromActual(value: number | null, actual: number | null) {
    return value == null || actual == null ? null : difference(value, actual);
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
        };
    }
    return {
        forecast: day.hourly_mae_mwh,
        plan: null,
        hours: day.matched_hours,
    };
}

export function hasComparisonValues(day: ComparisonDayData) {
    return (
        day.measured_energy_mwh != null ||
        day.predicted_energy_mwh != null ||
        day.plan_comparison?.planned_energy_mwh != null ||
        day.hours.some(
            (hour) =>
                hour.measured_energy_mwh != null ||
                hour.predicted_energy_mwh != null,
        ) ||
        !!day.plan_comparison?.hours.length
    );
}
