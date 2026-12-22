import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import type { ComparisonDayData } from "./comparison-figures";
import { MissingCell } from "./comparison-scores";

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
    const format = useFormat();
    const units = usePlantUnits();
    const Heading = headingLevel;
    const rows = day.hours;
    const showPlanColumns =
        day.plan_state === "paired" || day.plan_state === "missing";
    const planMatch = day.plan_matches_forecast;
    const planMatchText =
        planMatch?.kind === "compared"
            ? t("plan_same_as_pyracast")
            : planMatch?.forecast_time &&
              t("plan_same_as_other_forecast", {
                  time: planMatch.forecast_time,
              });
    const hasSmallDifferences =
        showPlanColumns &&
        rows.some(
            (row) =>
                row.scored &&
                (row.forecast_error_mwh != null || row.plan_error_mwh != null),
        );
    const label = t(
        intervalMinutes === 15 ? "quarters_heading" : "hours_heading",
        { unit: units.energy },
    );
    const clock = format.intervals(
        timezone,
        rows.map(({ start, end }) => [start, end]),
    );

    const energy = (value: number | null) =>
        value == null ? <MissingCell /> : format.hourly(value, units);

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
            {planMatchText && (
                <p className="comparison-plan-match">{planMatchText}</p>
            )}
            {hasSmallDifferences && (
                <p className="fine">{t("small_numbers_note")}</p>
            )}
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
                                    {showPlanColumns && row.outage && (
                                        <span className="comparison-hour-difference">
                                            {t("outage")}
                                        </span>
                                    )}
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
