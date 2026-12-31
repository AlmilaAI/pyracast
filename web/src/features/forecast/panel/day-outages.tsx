"use client";
import { useLocale, useTranslations } from "next-intl";
import {
    formatClock,
    shiftDay,
    formatShortDay,
    plantDay,
    turkishClockDative,
    turkishClockLocative,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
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
        today,
        planOpen,
        units,
        locale,
        format,
    }: {
        date: string;
        timezone: string;
        today: string;
        /** Whether the day's KGÜP can still be changed. */
        planOpen: boolean;
        units: Units;
        locale: string;
        format: Format;
    },
): string[] {
    if (!outages.length) return [];
    const tomorrow = shiftDay(today, 1);
    const yesterday = shiftDay(today, -1);
    const isTr = locale.startsWith("tr");
    const dayWord = (day: string) =>
        day === today
            ? t("dayTodayWord")
            : day === tomorrow
              ? t("dayTomorrowWord")
              : day === yesterday
                ? t("dayYesterdayWord")
                : formatShortDay(locale, day, today, "long");

    const lowPriceStop =
        date < today ? "dayOutageLowPrice" : "dayOutageLowPriceAhead";
    const lines = new Set<string>();
    for (const item of outages) {
        const subject =
            item.effect === "plant_stopped"
                ? t(item.low_price ? lowPriceStop : "dayOutageFull")
                : item.effect === "stations_out"
                  ? t("dayOutageStations", {
                        count: item.stations_out.length,
                        numbers: formatStationNumbers(
                            item.stations_out,
                            locale,
                        ),
                    })
                  : item.effect === "grid_limit"
                    ? item.grid_limit_mw === 0
                        ? t("noExport")
                        : t("gridLimit", {
                              power: format.recordedQuantityScaled(
                                  item.grid_limit_mw,
                                  units.ac_power,
                                  units.scale,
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
        const startDay = plantDay(timezone, 0, new Date(item.starts_at));
        const startClock = formatClock(item.starts_at, timezone);
        let when: string;
        if (!item.ends_at) {
            const since = `${dayWord(startDay)} ${startClock}${isTr ? `${turkishClockLocative(startClock)}n` : ""}`;
            when = t("dayOutageOpen", { since });
        } else {
            const endDay = plantDay(timezone, 0, new Date(item.ends_at));
            const endClock = formatClock(item.ends_at, timezone);
            if (startClock === "00:00" && endClock === "00:00") {
                when =
                    endDay === shiftDay(startDay, 1)
                        ? dayWord(startDay)
                        : `${dayWord(startDay)} – ${dayWord(shiftDay(endDay, -1))}`;
            } else if (startDay === endDay) {
                when = `${dayWord(startDay)} ${startClock}–${endClock}`;
            } else if (startDay < date && endClock !== "00:00") {
                const until = `${dayWord(endDay)} ${endClock}${isTr ? turkishClockDative(endClock) : ""}`;
                when = t("dayOutageUntil", { until });
            } else {
                when = `${dayWord(startDay)} ${startClock} – ${dayWord(endDay)} ${endClock}`;
            }
        }
        lines.add(`${subject}: ${when}`);
    }
    if (planOpen && outages.some((item) => item.effect === "grid_limit"))
        lines.add(t("gridCheck"));
    return [...lines];
}

export function DayOutages({
    outages,
    date,
    timezone,
    today,
    planOpen,
}: {
    outages: readonly DayOutageItem[];
    date: string;
    timezone: string;
    today: string;
    planOpen: boolean;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const lines = formatDayOutageLines(outages, t, {
        date,
        timezone,
        today,
        planOpen,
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
