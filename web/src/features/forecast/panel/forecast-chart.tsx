"use client";
import { useTranslations } from "next-intl";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";

export function ForecastChart({
    rows,
    outlined,
    scenario,
    fullOutage,
    scenarioLabel,
    time,
}: {
    rows: Interval[];
    outlined?: boolean;
    scenario: boolean;
    fullOutage: boolean;
    scenarioLabel: string;
    time: (value: string) => string;
}) {
    const t = useTranslations("Forecast");
    const { rounded } = useFormat();
    const [firstRow] = rows;
    const lastRow = rows.at(-1);
    const title = t("power_across_the_day");
    const unit = "MW";
    const max = Math.max(
        1,
        ...rows.map((row) =>
            typeof row.mean_power_mw === "number" ? row.mean_power_mw : 0,
        ),
    );
    return (
        <>
            <div className="chart-title">
                <strong>{title}</strong>
            </div>
            {scenario && (
                <div className="chart-legend">
                    <span>
                        <i className="normal" aria-hidden="true" />
                        {t(
                            fullOutage
                                ? "without_full_outage"
                                : "normal_capacity",
                        )}
                    </span>
                    <span>
                        <i className="affected" aria-hidden="true" />
                        {scenarioLabel}
                    </span>
                </div>
            )}
            <div
                className={outlined ? "chart outlined" : "chart"}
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
                            scenario
                                ? t(
                                      fullOutage
                                          ? "full_outage_tooltip"
                                          : "scenario_tooltip",
                                      {
                                          time: time(row.start),
                                          normal: rounded(
                                              row.mean_power_mw,
                                              unit,
                                          ),
                                          affected: rounded(
                                              row.affected_mean_power_mw,
                                              unit,
                                          ),
                                          unit,
                                      },
                                  )
                                : t("interval_tooltip", {
                                      time: time(row.start),
                                      value: rounded(row.mean_power_mw, unit),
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
                        {scenario && (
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
