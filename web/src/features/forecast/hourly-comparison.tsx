import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import type { ComparisonDayData } from "./comparison-figures";

export function HourlyComparison({
    day,
    intervalMinutes,
    timezone,
    headingLevel,
}: {
    day: ComparisonDayData;
    intervalMinutes: number;
    timezone: string;
    headingLevel: "h3" | "h4";
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    const Heading = headingLevel;
    const rows = day.hours;
    const showPlanColumns =
        day.plan_state === "paired" || day.plan_state === "missing";
    const label = t(
        intervalMinutes === 15 ? "quarters_heading" : "hours_heading",
        { unit: units.energy },
    );
    const clock = format.intervals(
        timezone,
        rows.map(({ start, end }) => [start, end]),
    );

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

    function differenceText(value: number, marked: boolean) {
        const formatted = format.signedHourly(value, units);
        return marked ? (
            <strong>
                {formatted}
                <span className="sr-only"> {t("lower_error")}</span>
            </strong>
        ) : (
            formatted
        );
    }

    return (
        <section className="comparison-hours-section">
            <Heading>{label}</Heading>
            <ScrollRegion label={label}>
                <table className="comparison-values comparison-hours">
                    <caption className="sr-only">
                        <time dateTime={day.date}>{format.day(day.date)}</time>
                    </caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("hour")}</th>
                            <th scope="col">{t("actual")}</th>
                            <th scope="col">{t("pyracast")}</th>
                            <th scope="col">
                                {showPlanColumns ? t("kgup") : t("difference")}
                            </th>
                        </tr>
                    </thead>
                    <tbody>
                        {rows.map((row) => (
                            <tr key={`${row.start}/${row.end}`}>
                                <th scope="row" className="comparison-interval">
                                    <time dateTime={row.start}>
                                        {clock(row.start)}
                                    </time>
                                    –
                                    <time dateTime={row.end}>
                                        {clock(row.end)}
                                    </time>
                                    {showPlanColumns &&
                                        (row.outage ? (
                                            <span className="comparison-hour-difference">
                                                {t("outage")}
                                            </span>
                                        ) : (
                                            row.scored && (
                                                <span className="comparison-hour-difference">
                                                    {t("difference")}
                                                </span>
                                            )
                                        ))}
                                </th>
                                <td>{energy(row.actual_energy_mwh)}</td>
                                <td>
                                    {energy(row.forecast_energy_mwh)}
                                    {showPlanColumns &&
                                        row.scored &&
                                        row.forecast_error_mwh != null && (
                                            <span className="comparison-hour-difference">
                                                {differenceText(
                                                    row.forecast_error_mwh,
                                                    row.lower_error ===
                                                        "forecast",
                                                )}
                                            </span>
                                        )}
                                </td>
                                {showPlanColumns ? (
                                    <td>
                                        {energy(row.planned_energy_mwh)}
                                        {row.scored &&
                                            row.plan_error_mwh != null && (
                                                <span className="comparison-hour-difference">
                                                    {differenceText(
                                                        row.plan_error_mwh,
                                                        row.lower_error ===
                                                            "plan",
                                                    )}
                                                </span>
                                            )}
                                    </td>
                                ) : (
                                    <td>
                                        {row.outage ? (
                                            <span className="fine">
                                                {t("outage")}
                                            </span>
                                        ) : row.scored &&
                                          row.forecast_error_mwh != null ? (
                                            format.signedHourly(
                                                row.forecast_error_mwh,
                                                units,
                                            )
                                        ) : (
                                            energy(null)
                                        )}
                                    </td>
                                )}
                            </tr>
                        ))}
                    </tbody>
                </table>
            </ScrollRegion>
        </section>
    );
}
