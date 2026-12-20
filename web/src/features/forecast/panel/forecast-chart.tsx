"use client";
import { useTranslations } from "next-intl";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import type { ScenarioNames } from "./model";

export function ForecastChart({
    rows,
    outlined,
    quarter,
    names,
    time,
}: {
    rows: Interval[];
    outlined?: boolean;
    quarter?: boolean;
    names: ScenarioNames | null;
    time: (value: string) => string;
}) {
    const t = useTranslations("Forecast");
    const { summary } = useFormat();
    const units = usePlantUnits();
    const [firstRow] = rows;
    const lastRow = rows.at(-1);
    const unit = units.power;
    const title = t("power_across_the_day", { unit });
    const peak = Math.max(
        0,
        ...rows.flatMap((row) => [
            typeof row.mean_power_mw === "number" && row.mean_power_mw > 0
                ? row.mean_power_mw
                : 0,
            names &&
            typeof row.affected_mean_power_mw === "number" &&
            row.affected_mean_power_mw > 0
                ? row.affected_mean_power_mw
                : 0,
        ]),
    );
    const max = peak > 0 ? peak : 1;
    return (
        <>
            <div className="chart-title">
                <strong>{title}</strong>
            </div>
            {names && (
                <div className="chart-legend">
                    <span>
                        <i className="normal" aria-hidden="true" />
                        {names.without}
                    </span>
                    <span>
                        <i className="affected" aria-hidden="true" />
                        {names.with}
                    </span>
                </div>
            )}
            <div
                className={[
                    "chart",
                    outlined && "outlined",
                    quarter && "quarter",
                ]
                    .filter(Boolean)
                    .join(" ")}
                role="img"
                aria-label={title}
            >
                {rows.map((row, index) => (
                    <div
                        className={`chart-column ${row.mean_power_mw == null ? "missing" : ""}`}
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
                                      normal: summary(row.mean_power_mw, units),
                                      with: names.with,
                                      affected: summary(
                                          row.affected_mean_power_mw,
                                          units,
                                      ),
                                      unit,
                                  })
                                : t("interval_tooltip", {
                                      time: time(row.start),
                                      value: summary(row.mean_power_mw, units),
                                      unit,
                                  })
                        }
                    >
                        <div
                            className={
                                outlined && (row.mean_power_mw ?? 0) > 0
                                    ? "positive"
                                    : undefined
                            }
                            style={{
                                height: `${typeof row.mean_power_mw === "number" ? (row.mean_power_mw / max) * 100 : 0}%`,
                            }}
                        />
                        {names && (
                            <div
                                style={{
                                    height: `${typeof row.affected_mean_power_mw === "number" ? (row.affected_mean_power_mw / max) * 100 : 0}%`,
                                    background: "var(--blue-575)",
                                }}
                            />
                        )}
                    </div>
                ))}
            </div>
            <div className="chart-axis">
                <span>{firstRow && time(firstRow.start)}</span>
                <span>{t("local_time")}</span>
                <span>{lastRow && time(lastRow.end)}</span>
            </div>
        </>
    );
}
