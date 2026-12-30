"use client";
import { useTranslations } from "next-intl";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { scaleDecimal } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { chartScale } from "./model";

export function ForecastChart({
    missing,
    trial,
    rows,
    outlined,
    quarter,
    otherName,
    time,
    timezone,
}: {
    rows: Interval[];
    missing?: ReadonlySet<number>;
    trial?: boolean;
    outlined?: boolean;
    quarter?: boolean;
    otherName: string | null;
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
                shown(row.other_energy_mwh),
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
                {!!missing?.size && (
                    <span className="fine gap-key">
                        <i aria-hidden="true" />
                        {t(trial ? "missingTrial" : "missingForecast")}
                    </span>
                )}
            </div>
            {otherName && (
                <div className="chart-legend">
                    <span>
                        <i className="shown" aria-hidden="true" />
                        {t("forecast")}
                    </span>
                    <span>
                        <i className="other" aria-hidden="true" />
                        {otherName}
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
                            className={`chart-column ${row.energy_mwh == null || (trial && row.other_energy_mwh == null) ? "missing" : ""}`}
                            key={index}
                            style={{
                                flexGrow:
                                    Date.parse(row.end) - Date.parse(row.start),
                            }}
                            title={
                                otherName
                                    ? t("other_tooltip", {
                                          time: time(row.start),
                                          value: format.hourly(
                                              row.energy_mwh,
                                              units,
                                          ),
                                          name: otherName,
                                          other: format.hourly(
                                              row.other_energy_mwh,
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
                            <div
                                className={
                                    outlined && (row.energy_mwh ?? 0) > 0
                                        ? "positive"
                                        : undefined
                                }
                                style={{ height: height(row.energy_mwh) }}
                            />
                            {otherName && (
                                <div
                                    className={
                                        (row.other_energy_mwh ?? 0) >
                                        (row.energy_mwh ?? 0)
                                            ? "other higher"
                                            : "other"
                                    }
                                    style={{
                                        height: height(row.other_energy_mwh),
                                    }}
                                />
                            )}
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
