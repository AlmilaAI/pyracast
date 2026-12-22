"use client";
import { useTranslations } from "next-intl";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { scaleDecimal } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { chartScale, type ScenarioNames } from "./model";

export function ForecastChart({
    rows,
    outlined,
    quarter,
    names,
    time,
    timezone,
}: {
    rows: Interval[];
    outlined?: boolean;
    quarter?: boolean;
    names: ScenarioNames | null;
    time: (value: string) => string;
    timezone: string;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const unit = units.energy;
    const title = t(quarter ? "quarter_production" : "hourly_production", {
        unit,
    });
    const shown = (energy: number | null | undefined) =>
        scaleDecimal(energy ?? 0, units.scale);
    const { top, values, decimals } = chartScale(
        Math.max(
            0,
            ...rows.flatMap((row) => [
                shown(row.energy_mwh),
                names ? shown(row.affected_energy_mwh) : 0,
            ]),
        ),
    );
    const height = (energy: number | null | undefined) =>
        `${(shown(energy) / top) * 100}%`;
    const rowsPerHour = quarter ? 4 : 1;
    const labelledHours = rows.length / rowsPerHour > 16 ? 4 : 2;
    return (
        <>
            <div className="chart-title">
                <strong>{title}</strong>
            </div>
            {names && (
                <div className="chart-legend">
                    <span>
                        <i className="affected" aria-hidden="true" />
                        {names.with}
                    </span>
                    <span>
                        <i className="normal" aria-hidden="true" />
                        {names.without}
                    </span>
                </div>
            )}
            <div className="chart-frame">
                <div className="chart-values" aria-hidden="true">
                    {values.toReversed().map((value) => (
                        <span key={value}>
                            {format.summary(value, {
                                scale: 1,
                                summary_decimals: decimals,
                            })}
                        </span>
                    ))}
                </div>
                <div
                    className={[
                        "chart",
                        outlined && "outlined",
                        quarter && "quarter",
                    ]
                        .filter(Boolean)
                        .join(" ")}
                    style={{
                        backgroundSize: `100% ${100 / Math.max(1, values.length)}%`,
                    }}
                    role="img"
                    aria-label={title}
                >
                    {rows.map((row, index) => (
                        <div
                            className={`chart-column ${row.energy_mwh == null ? "missing" : ""}`}
                            key={index}
                            style={{
                                flexGrow:
                                    Date.parse(row.end) - Date.parse(row.start),
                            }}
                            title={
                                names
                                    ? t("scenario_tooltip", {
                                          time: time(row.start),
                                          without: names.without,
                                          normal: format.hourly(
                                              row.energy_mwh,
                                              units,
                                          ),
                                          with: names.with,
                                          affected: format.hourly(
                                              row.affected_energy_mwh,
                                              units,
                                          ),
                                          unit,
                                      })
                                    : t("interval_tooltip", {
                                          time: time(row.start),
                                          value: format.hourly(
                                              row.energy_mwh,
                                              units,
                                          ),
                                          unit,
                                      })
                            }
                        >
                            {names && (
                                <div
                                    className="affected"
                                    style={{
                                        height: height(row.affected_energy_mwh),
                                        background: "var(--blue-575)",
                                    }}
                                />
                            )}
                            <div
                                className={
                                    outlined && (row.energy_mwh ?? 0) > 0
                                        ? "positive"
                                        : undefined
                                }
                                style={{ height: height(row.energy_mwh) }}
                            />
                        </div>
                    ))}
                </div>
                <div className="chart-axis" aria-hidden="true">
                    {rows.map((row, index) => (
                        <span
                            key={index}
                            style={{
                                flexGrow:
                                    Date.parse(row.end) - Date.parse(row.start),
                            }}
                        >
                            {index % (rowsPerHour * labelledHours) === 0 &&
                                format.clock(row.start, timezone)}
                        </span>
                    ))}
                </div>
            </div>
        </>
    );
}
