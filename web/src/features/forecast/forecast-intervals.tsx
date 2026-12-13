"use client";
import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import type { ScenarioNames } from "./panel/model";

export type ForecastInterval = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    quality_flags?: string[];
    affected_mean_power_mw?: number | null;
    affected_energy_mwh?: number | null;
    affected_quality_flags?: string[];
};

function IntervalValue({
    value,
    power,
}: {
    value: number | null | undefined;
    power?: number | null;
}) {
    const t = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();

    return (
        <>
            <span className="interval-value">
                {value == null ? MISSING : format.hourly(value, units)}
            </span>
            {value == null && (
                <span className="sr-only">{t("data_unavailable")}</span>
            )}
            <span className="sr-only">
                {power == null
                    ? t("_average_power_unavailable")
                    : t("average_power", {
                          power: format.summary(power, units),
                          unit: units.power,
                      })}
            </span>
        </>
    );
}

export function ForecastIntervals({
    rows,
    names,
    valueLabel,
    label,
    formatTime,
}: {
    rows: ForecastInterval[];
    names?: ScenarioNames | null;
    valueLabel?: string;
    label: string;
    formatTime: (value: string) => string;
}) {
    const t = useTranslations("ForecastIntervals");
    const units = usePlantUnits();

    const missing = rows.some(
        (row) =>
            row.energy_mwh == null ||
            (names && row.affected_energy_mwh == null),
    );
    return (
        <details className="interval-details" open>
            <summary>{label}</summary>
            <ScrollRegion label={label}>
                <table className="forecast-interval-table">
                    <caption className="sr-only">{label}</caption>
                    <thead>
                        <tr>
                            <th scope="col">{t("time_interval")}</th>
                            <th scope="col">
                                {names?.without ?? valueLabel ?? t("forecast")}{" "}
                                <span className="interval-unit">
                                    ({units.energy})
                                </span>
                            </th>
                            {names && (
                                <th scope="col">
                                    {names.with}{" "}
                                    <span className="interval-unit">
                                        ({units.energy})
                                    </span>
                                </th>
                            )}
                        </tr>
                    </thead>
                    <tbody>
                        {rows.map((row) => (
                            <tr key={row.start}>
                                <td>
                                    <time dateTime={row.start}>
                                        {formatTime(row.start)}
                                    </time>
                                    {"–"}
                                    <time dateTime={row.end}>
                                        {formatTime(row.end)}
                                    </time>
                                </td>
                                <td>
                                    <IntervalValue
                                        value={row.energy_mwh}
                                        power={row.mean_power_mw}
                                    />
                                </td>
                                {names && (
                                    <td>
                                        <IntervalValue
                                            value={row.affected_energy_mwh}
                                            power={row.affected_mean_power_mw}
                                        />
                                    </td>
                                )}
                            </tr>
                        ))}
                    </tbody>
                </table>
            </ScrollRegion>
            {missing && (
                <p className="fine">{t("_data_unavailable_not_zero")}</p>
            )}
        </details>
    );
}
