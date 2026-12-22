import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import type { Instant } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    comparedQuarterHours,
    type ComparisonDayData,
    type ComparisonInterval,
} from "./comparison-figures";
import { MissingCell } from "./comparison-scores";
import { HourToggle } from "./hour-toggle";

type Clock = (value: Instant) => string;

function Interval({ row, clock }: { row: ComparisonInterval; clock: Clock }) {
    return (
        <>
            <time dateTime={row.start}>{clock(row.start)}</time>–
            <time dateTime={row.end}>{clock(row.end)}</time>
        </>
    );
}

function Energy({ value }: { value: number | null }) {
    const format = useFormat();
    const units = usePlantUnits();
    return value == null ? <MissingCell /> : format.hourly(value, units);
}

function SmallDifference({
    value,
    marked,
}: {
    value: number | null;
    marked: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (value == null) return null;
    const formatted = format.signedHourly(value, units);
    return (
        <span className="comparison-hour-difference">
            {marked ? (
                <strong>
                    {formatted}
                    <span className="sr-only"> {t("lower_error")}</span>
                </strong>
            ) : (
                formatted
            )}
        </span>
    );
}

function PlanCells({ row }: { row: ComparisonInterval }) {
    return (
        <>
            <td>
                <Energy value={row.actual_energy_mwh} />
            </td>
            <td>
                <Energy value={row.forecast_energy_mwh} />
                <SmallDifference
                    value={row.scored ? row.forecast_error_mwh : null}
                    marked={row.lower_error === "forecast"}
                />
            </td>
            <td>
                <Energy value={row.planned_energy_mwh} />
                <SmallDifference
                    value={row.scored ? row.plan_error_mwh : null}
                    marked={row.lower_error === "plan"}
                />
            </td>
        </>
    );
}

function ForecastCells({ row }: { row: ComparisonInterval }) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    return (
        <>
            <td>
                <Energy value={row.actual_energy_mwh} />
            </td>
            <td>
                <Energy value={row.forecast_energy_mwh} />
            </td>
            <td>
                {row.outage ? (
                    <span className="fine">{t("outage")}</span>
                ) : row.scored && row.forecast_error_mwh != null ? (
                    format.signedHourly(row.forecast_error_mwh, units)
                ) : (
                    <MissingCell />
                )}
            </td>
        </>
    );
}

function QuarterHourRows({
    hour,
    quarters,
    clock,
}: {
    hour: ComparisonInterval;
    quarters: ComparisonInterval[];
    clock: Clock;
}) {
    const id = useId();
    const [open, setOpen] = useState(false);
    const rowIds = quarters.map((_, index) => `${id}-q${index}`);
    return (
        <>
            <tr className="forecast-hour-row">
                <th scope="row" className="comparison-interval">
                    <HourToggle
                        open={open}
                        rowIds={rowIds}
                        onToggle={() => setOpen(!open)}
                    >
                        <Interval row={hour} clock={clock} />
                    </HourToggle>
                </th>
                <ForecastCells row={hour} />
            </tr>
            {open &&
                quarters.map((row, index) => (
                    <tr
                        key={row.start}
                        id={rowIds[index]}
                        className="forecast-quarter-row"
                    >
                        <th scope="row" className="comparison-interval">
                            <Interval row={row} clock={clock} />
                        </th>
                        <ForecastCells row={row} />
                    </tr>
                ))}
        </>
    );
}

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
    const hasDifferences = rows.some(
        (row) =>
            row.scored &&
            (row.forecast_error_mwh != null || row.plan_error_mwh != null),
    );
    const label = t("hours_heading", { unit: units.energy });
    const clock = format.intervals(
        timezone,
        rows.map(({ start, end }) => [start, end]),
    );

    return (
        <section className="comparison-hours-section">
            <Heading>{label}</Heading>
            {planMatchText && (
                <p className="comparison-plan-match">{planMatchText}</p>
            )}
            {hasDifferences && (
                <p className="fine">
                    {t(
                        showPlanColumns
                            ? "small_numbers_note"
                            : "difference_note",
                    )}
                </p>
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
                        {intervalMinutes === 15
                            ? comparedQuarterHours(day, timezone).map(
                                  ({ hour, quarters }) => (
                                      <QuarterHourRows
                                          key={hour.start}
                                          hour={hour}
                                          quarters={quarters}
                                          clock={clock}
                                      />
                                  ),
                              )
                            : rows.map((row) => (
                                  <tr key={`${row.start}/${row.end}`}>
                                      <th
                                          scope="row"
                                          className="comparison-interval"
                                      >
                                          <Interval row={row} clock={clock} />
                                          {showPlanColumns && row.outage && (
                                              <span className="comparison-hour-difference">
                                                  {t("outage")}
                                              </span>
                                          )}
                                      </th>
                                      {showPlanColumns ? (
                                          <PlanCells row={row} />
                                      ) : (
                                          <ForecastCells row={row} />
                                      )}
                                  </tr>
                              ))}
                    </tbody>
                </table>
            </ScrollRegion>
        </section>
    );
}
