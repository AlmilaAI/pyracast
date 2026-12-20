import type {
    HourlyPolicy,
    SummaryPolicy,
    UnitScale,
} from "@/lib/format/number";
import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];

export type Closer =
    { kind: "equal" } | { kind: "forecast" | "plan"; margin: number };

function mwhDecimalsOf(scale: UnitScale, decimals: number): number {
    return decimals + (scale === 1000 ? 3 : 0);
}

function exactTickLimit(mwhDecimals: number): number {
    return 1e15 / 10 ** mwhDecimals;
}

function decimalTicks(value: number, mwhDecimals: number): number {
    if (value === 0) return 0;
    const [mantissa = "0", exponent = "0"] = value.toExponential().split("e");
    return Math.round(Number(`${mantissa}e${Number(exponent) + mwhDecimals}`));
}

function fromTicks(ticks: number, mwhDecimals: number): number {
    if (ticks === 0) return 0;
    const [mantissa = "0", exponent = "0"] = ticks.toExponential().split("e");
    return Number(`${mantissa}e${Number(exponent) - mwhDecimals}`);
}

function closerAt(
    forecast: number | null,
    plan: number | null,
    scale: UnitScale,
    decimals: number,
): Closer | null {
    if (forecast == null || plan == null) return null;
    const gap = difference(Math.abs(forecast), Math.abs(plan), scale, decimals);
    if (gap === 0) return { kind: "equal" };
    return {
        kind: gap < 0 ? "forecast" : "plan",
        margin: Math.abs(gap),
    };
}

export function closer(
    forecast: number,
    plan: number,
    units: SummaryPolicy,
): Closer;
export function closer(
    forecast: number | null,
    plan: number | null,
    units: SummaryPolicy,
): Closer | null;
export function closer(
    forecast: number | null,
    plan: number | null,
    units: SummaryPolicy,
): Closer | null {
    return closerAt(forecast, plan, units.scale, units.summary_decimals);
}

export function hourlyCloser(
    forecast: number | null,
    plan: number | null,
    units: HourlyPolicy,
): Closer | null {
    return closerAt(forecast, plan, units.scale, units.hourly_decimals);
}

export function hourlyErrorShare(
    margin: number,
    forecast: number,
    plan: number,
    units: SummaryPolicy,
) {
    const mwhDecimals = mwhDecimalsOf(units.scale, units.summary_decimals);
    const larger = Math.max(forecast, plan);
    if (larger >= exactTickLimit(mwhDecimals))
        return Math.round((margin / larger) * 100);
    const denominator = BigInt(decimalTicks(larger, mwhDecimals));
    if (denominator === 0n) return 0;
    return Number(
        (BigInt(decimalTicks(margin, mwhDecimals)) * 100n + denominator / 2n) /
            denominator,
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

function difference(
    value: number,
    actual: number,
    scale: UnitScale,
    decimals: number,
) {
    const mwhDecimals = mwhDecimalsOf(scale, decimals);
    if (
        Math.max(Math.abs(value), Math.abs(actual)) >=
        exactTickLimit(mwhDecimals)
    )
        return value - actual;
    return fromTicks(
        decimalTicks(value, mwhDecimals) - decimalTicks(actual, mwhDecimals),
        mwhDecimals,
    );
}

export function fromActual(
    value: number | null,
    actual: number | null,
    units: HourlyPolicy,
) {
    return value == null || actual == null
        ? null
        : difference(value, actual, units.scale, units.hourly_decimals);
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
