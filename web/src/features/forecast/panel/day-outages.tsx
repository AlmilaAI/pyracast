"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    formatClock,
    formatShortDay,
    plantDay,
    turkishClockDative,
    turkishClockLocative,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { addDays, dayAfter } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import { usePlantUnits } from "@/ui/plant-units";
import styles from "./day-outages.module.css";

export type DayOutageItem = components["schemas"]["DayOutageOutput"];
type ForecastTranslator = ReturnType<typeof useTranslations<"Forecast">>;
type Format = ReturnType<typeof useFormat>;
type Units = ReturnType<typeof usePlantUnits>;

function formatStationNumbers(
    stations: readonly number[],
    locale: string,
): string {
    const sorted = [...new Set(stations)].sort((a, b) => a - b);
    if (sorted.length <= 1) return String(sorted[0] ?? "");
    if (sorted.length > 6) {
        const runs: number[][] = [];
        for (const num of sorted) {
            const last = runs.at(-1);
            if (last && num === last.at(-1)! + 1) last.push(num);
            else runs.push([num]);
        }
        return runs
            .map((run) =>
                run.length > 2 ? `${run[0]}–${run.at(-1)}` : run.join(", "),
            )
            .join(", ");
    }
    const conj = locale.startsWith("tr") ? " ve " : " and ";
    return `${sorted.slice(0, -1).join(", ")}${conj}${sorted.at(-1)}`;
}

export function formatDayOutageLines(
    outages: readonly DayOutageItem[],
    t: ForecastTranslator,
    {
        date,
        timezone,
        asOf,
        units,
        locale,
        format,
    }: {
        date: string;
        timezone: string;
        asOf: string;
        units: Units;
        locale: string;
        format: Format;
    },
): string[] {
    if (!outages.length) return [];
    const today = plantDay(timezone, 0, new Date(asOf));
    const isTr = locale.startsWith("tr");
    const dayWord = (day: string) =>
        day === today
            ? t("dayTodayWord")
            : day === dayAfter(today)
              ? t("dayTomorrowWord")
              : day === addDays(today, -1)
                ? t("dayYesterdayWord")
                : formatShortDay(locale, day, today, "long");

    return [
        ...new Set(
            outages.map((item) => {
                const subject =
                    item.effect === "plant_stopped"
                        ? t("dayOutageFull")
                        : item.effect === "stations_out"
                          ? t("dayOutageStations", {
                                count: item.stations_out.length,
                                numbers: formatStationNumbers(
                                    item.stations_out,
                                    locale,
                                ),
                            })
                          : t("dayOutagePanels", {
                                panels:
                                    item.available_dc_mw != null
                                        ? format.panelPower(
                                              item.available_dc_mw,
                                              units,
                                          )
                                        : "",
                            });
                const startDay = plantDay(
                    timezone,
                    0,
                    new Date(item.starts_at),
                );
                const startClock = formatClock(item.starts_at, timezone);
                let when: string;
                if (!item.ends_at) {
                    const since = `${dayWord(startDay)} ${startClock}${isTr ? `${turkishClockLocative(startClock)}n` : ""}`;
                    when = t("dayOutageOpen", { since });
                } else {
                    const endDay = plantDay(
                        timezone,
                        0,
                        new Date(item.ends_at),
                    );
                    const endClock = formatClock(item.ends_at, timezone);
                    if (startClock === "00:00" && endClock === "00:00") {
                        when =
                            endDay === dayAfter(startDay)
                                ? dayWord(startDay)
                                : `${dayWord(startDay)} – ${dayWord(addDays(endDay, -1))}`;
                    } else if (startDay === endDay) {
                        when = `${dayWord(startDay)} ${startClock}–${endClock}`;
                    } else if (startDay < date && endClock !== "00:00") {
                        const until = `${dayWord(endDay)} ${endClock}${isTr ? turkishClockDative(endClock) : ""}`;
                        when = t("dayOutageUntil", { until });
                    } else {
                        when = `${dayWord(startDay)} ${startClock} – ${dayWord(endDay)} ${endClock}`;
                    }
                }
                return `${subject}: ${when}`;
            }),
        ),
    ];
}

export function DayOutages({
    outages,
    date,
    timezone,
    asOf,
}: {
    outages: readonly DayOutageItem[];
    date: string;
    timezone: string;
    asOf?: string;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const lines = formatDayOutageLines(outages, t, {
        date,
        timezone,
        asOf: asOf ?? new Date().toISOString(),
        units,
        locale,
        format,
    });
    if (!lines.length) return null;
    return (
        <ul className={styles.list} aria-label={t("dayOutagesLabel")}>
            {lines.map((line) => (
                <li key={line}>{line}</li>
            ))}
        </ul>
    );
}
