import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    fromActual,
    headToHead,
    hourlyCloser,
    type ComparisonDayData,
} from "./comparison-figures";
import { CloserValue } from "./comparison-scores";

type Hour = {
    start: string;
    end: string;
    actual: number | null;
    forecast: number | null;
    plan: number | null;
    paired: boolean;
};

function intervalKey({ start, end }: Pick<Hour, "start" | "end">) {
    return `${Date.parse(start)}/${Date.parse(end)}`;
}

function comparisonHours(day: ComparisonDayData) {
    const hours = new Map<string, Hour>(
        day.hours.map((hour) => [
            intervalKey(hour),
            {
                start: hour.start,
                end: hour.end,
                actual: hour.measured_energy_mwh,
                forecast: hour.predicted_energy_mwh,
                plan: null,
                paired: false,
            },
        ]),
    );
    for (const plan of day.plan_comparison?.hours ?? []) {
        const key = intervalKey(plan);
        const hour = hours.get(key);
        hours.set(key, {
            start: plan.start,
            end: plan.end,
            actual: hour?.actual ?? plan.actual_energy_mwh,
            forecast: hour?.forecast ?? plan.forecast_energy_mwh ?? null,
            plan: plan.planned_energy_mwh,
            paired:
                plan.forecast_energy_mwh != null &&
                plan.actual_energy_mwh != null,
        });
    }
    return [...hours.values()].sort(
        (a, b) => Date.parse(a.start) - Date.parse(b.start),
    );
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
    const hasPlan = day.plan_comparison != null;
    const hours = comparisonHours(day);
    const clock = format.intervals(
        timezone,
        hours.map(({ start, end }) => [start, end]),
    );
    const missing = hours.some(
        (hour) =>
            hour.actual == null ||
            hour.forecast == null ||
            (hasPlan && hour.plan == null),
    );
    const label = t("hourly_comparison", { unit: units.energy });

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
    return (
        <details open>
            <summary>{label}</summary>
            <ScrollRegion label={label}>
                <table className="comparison-values comparison-hours">
                    <caption className="sr-only">
                        <time dateTime={day.date}>{format.day(day.date)}</time>
                    </caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("hour")}</th>
                            <th scope="col">{t("actual")}</th>
                            <th scope="col">{t("daily_forecast")}</th>
                            {hasPlan && (
                                <th scope="col">{t("plant_plan_short")}</th>
                            )}
                        </tr>
                    </thead>
                    <tbody>
                        {hours.map((hour) => {
                            const forecast = fromActual(
                                hour.forecast,
                                hour.actual,
                                units,
                            );
                            const plan = day.plan_comparison
                                ?.measurement_basis_matches
                                ? fromActual(hour.plan, hour.actual, units)
                                : null;
                            const outcome =
                                headToHead(day) && hour.paired
                                    ? hourlyCloser(forecast, plan, units)
                                    : null;
                            return (
                                <tr key={intervalKey(hour)}>
                                    <th
                                        scope="row"
                                        className="comparison-interval"
                                    >
                                        <time dateTime={hour.start}>
                                            {clock(hour.start)}
                                        </time>
                                        –
                                        <time dateTime={hour.end}>
                                            {clock(hour.end)}
                                        </time>
                                    </th>
                                    <td>{energy(hour.actual)}</td>
                                    {valueCell(
                                        hour.forecast,
                                        forecast,
                                        outcome?.kind === "forecast",
                                    )}
                                    {hasPlan &&
                                        valueCell(
                                            hour.plan,
                                            plan,
                                            outcome?.kind === "plan",
                                        )}
                                </tr>
                            );
                        })}
                    </tbody>
                </table>
            </ScrollRegion>
            {missing && (
                <p className="fine">{interval("_data_unavailable_not_zero")}</p>
            )}
        </details>
    );
}
