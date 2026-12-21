import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    headToHead,
    type ComparisonCloser,
    type ComparisonDayData,
} from "./comparison-figures";
import { CloserValue } from "./comparison-scores";

type ComparisonRow = {
    start: string;
    end: string;
    actual: number | null;
    forecast: number | null;
    forecastError: number | null;
    plan: number | null;
    planError: number | null;
    closer: ComparisonCloser | null;
    scored: boolean;
};

function intervalKey({ start, end }: Pick<ComparisonRow, "start" | "end">) {
    return `${Date.parse(start)}/${Date.parse(end)}`;
}

function dayRows(day: ComparisonDayData): ComparisonRow[] {
    return day.hours.map((hour) => {
        const scored = hour.scored !== false;
        return {
            start: hour.start,
            end: hour.end,
            actual: hour.measured_energy_mwh,
            forecast: hour.predicted_energy_mwh,
            forecastError: scored ? hour.error_mwh : null,
            plan: null,
            planError: null,
            closer: null,
            scored,
        };
    });
}

function planRows(day: ComparisonDayData): ComparisonRow[] {
    const compare = headToHead(day);
    return (day.plan_comparison?.hours ?? []).map((plan) => {
        const scored = plan.scored !== false;
        return {
            start: plan.start,
            end: plan.end,
            actual: plan.actual_energy_mwh,
            forecast: plan.forecast_energy_mwh,
            forecastError: scored ? plan.forecast_error_mwh : null,
            plan: plan.planned_energy_mwh,
            planError: scored ? plan.plan_error_mwh : null,
            closer: compare && scored ? plan.closer : null,
            scored,
        };
    });
}

function sortRows(rows: ComparisonRow[]) {
    return rows.sort((a, b) => Date.parse(a.start) - Date.parse(b.start));
}

function comparisonHours(day: ComparisonDayData): ComparisonRow[] {
    const hours = new Map<string, ComparisonRow>(
        dayRows(day).map((row) => [intervalKey(row), row]),
    );
    for (const plan of planRows(day)) {
        const key = intervalKey(plan);
        const hour = hours.get(key);
        const scored = (hour?.scored ?? true) && plan.scored;
        hours.set(key, {
            ...plan,
            scored,
            actual: hour?.actual ?? plan.actual,
            forecast: hour?.forecast ?? plan.forecast,
            forecastError: scored
                ? (hour?.forecastError ?? plan.forecastError)
                : null,
            planError: scored ? plan.planError : null,
            closer: scored ? plan.closer : null,
        });
    }
    return sortRows([...hours.values()]);
}

export function HourlyComparison({
    day,
    timezone,
}: {
    day: ComparisonDayData;
    timezone: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();

    function energy(value: number | null) {
        return value == null ? (
            <>
                <span aria-hidden="true">{MISSING}</span>
                <span className="sr-only">{interval("data_unavailable")}</span>
            </>
        ) : (
            format.hourly(value, units)
        );
    }

    function valueCell(
        value: number | null,
        difference: number | null,
        marked: boolean,
    ) {
        return (
            <td>
                <CloserValue marked={marked}>{energy(value)}</CloserValue>
                {difference != null && (
                    <span className="comparison-hour-difference">
                        <span className="sr-only">{t("from_actual")} </span>
                        {format.signedHourly(difference, units)}
                    </span>
                )}
            </td>
        );
    }

    function renderTable(
        rows: ComparisonRow[],
        label: string,
        timeHeader: string,
        hasPlan: boolean,
        forecastHeader = t("daily_forecast"),
        planHeader = t("plant_plan_short"),
    ) {
        const clock = format.intervals(
            timezone,
            rows.map(({ start, end }) => [start, end]),
        );
        const missing = rows.some(
            (row) =>
                row.actual == null ||
                row.forecast == null ||
                (hasPlan && row.plan == null),
        );
        const hasFullOutage =
            day.reason !== "outage_impact_unknown" &&
            rows.some((row) => !row.scored);
        return (
            <>
                <p className="fine">{t("difference_caption")}</p>
                <ScrollRegion label={label}>
                    <table className="comparison-values comparison-hours">
                        <caption className="sr-only">
                            <time dateTime={day.date}>
                                {format.day(day.date)}
                            </time>
                        </caption>
                        <thead>
                            <tr>
                                <th scope="col">{timeHeader}</th>
                                <th scope="col">{t("actual")}</th>
                                <th scope="col">{forecastHeader}</th>
                                {hasPlan && <th scope="col">{planHeader}</th>}
                            </tr>
                        </thead>
                        <tbody>
                            {rows.map((row) => (
                                <tr key={intervalKey(row)}>
                                    <th
                                        scope="row"
                                        className="comparison-interval"
                                    >
                                        <time dateTime={row.start}>
                                            {clock(row.start)}
                                        </time>
                                        –
                                        <time dateTime={row.end}>
                                            {clock(row.end)}
                                        </time>
                                    </th>
                                    <td>{energy(row.actual)}</td>
                                    {valueCell(
                                        row.forecast,
                                        row.scored ? row.forecastError : null,
                                        row.scored && row.closer === "forecast",
                                    )}
                                    {hasPlan &&
                                        valueCell(
                                            row.plan,
                                            row.scored ? row.planError : null,
                                            row.scored && row.closer === "plan",
                                        )}
                                </tr>
                            ))}
                        </tbody>
                    </table>
                </ScrollRegion>
                {missing && (
                    <p className="fine">
                        {interval("_data_unavailable_not_zero")}
                    </p>
                )}
                {hasFullOutage && (
                    <p className="fine">{t("full_outage_unscored")}</p>
                )}
            </>
        );
    }

    const hourlyLabel = t("hourly_comparison", { unit: units.energy });
    if (day.counted_forecasts != null) {
        const isQuarter = day.comparison_interval_minutes === 15;
        const plans = sortRows(planRows(day));
        const ordinary = sortRows(dayRows(day));
        const planLabel = t("gates.planHourlyHeading", { unit: units.energy });
        const ordinaryLabel = isQuarter
            ? t("quarter_comparison", { unit: units.energy })
            : hourlyLabel;
        const ordinaryTimeHeader = isQuarter
            ? interval("time_interval")
            : t("hour");
        return (
            <>
                {plans.length > 0 && (
                    <section className="comparison-plan-hours">
                        <h4>{planLabel}</h4>
                        {renderTable(
                            plans,
                            planLabel,
                            t("hour"),
                            true,
                            t("gates.planGate"),
                            t("gates.firstPlan"),
                        )}
                    </section>
                )}
                {ordinary.length > 0 && (
                    <details open>
                        <summary>{ordinaryLabel}</summary>
                        {renderTable(
                            ordinary,
                            ordinaryLabel,
                            ordinaryTimeHeader,
                            false,
                        )}
                    </details>
                )}
            </>
        );
    }
    if (day.comparison_interval_minutes === 15) {
        const quarters = sortRows(dayRows(day));
        const plans = sortRows(planRows(day));
        const quarterLabel = t("quarter_comparison", { unit: units.energy });
        return (
            <>
                {plans.length > 0 && (
                    <section className="comparison-plan-hours">
                        <h4>{hourlyLabel}</h4>
                        {renderTable(plans, hourlyLabel, t("hour"), true)}
                    </section>
                )}
                {quarters.length > 0 && (
                    <details open>
                        <summary>{quarterLabel}</summary>
                        {renderTable(
                            quarters,
                            quarterLabel,
                            interval("time_interval"),
                            false,
                        )}
                    </details>
                )}
            </>
        );
    }
    return (
        <details open>
            <summary>{hourlyLabel}</summary>
            {renderTable(
                comparisonHours(day),
                hourlyLabel,
                t("hour"),
                day.plan_comparison != null,
            )}
        </details>
    );
}
