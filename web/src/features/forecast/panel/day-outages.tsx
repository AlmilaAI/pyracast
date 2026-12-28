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
import { localDayBoundsMs } from "@/lib/intervals";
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

function overlapsScope(a: DayOutageItem, b: DayOutageItem): boolean {
    if (a.effect === "plant_stopped" || b.effect === "plant_stopped")
        return true;
    if (a.effect === "reduced_capacity" || b.effect === "reduced_capacity")
        return true;
    const set = new Set(a.stations_out);
    return b.stations_out.some((station) => set.has(station));
}

function heldAtEnd(
    item: DayOutageItem,
    index: number,
    all: readonly DayOutageItem[],
    endMs: number,
): boolean {
    return all.some((other, otherIndex) => {
        if (otherIndex === index || !overlapsScope(item, other)) return false;
        const otherStart = Date.parse(other.starts_at);
        const otherEnd = other.ends_at ? Date.parse(other.ends_at) : Infinity;
        return otherStart <= endMs && otherEnd > endMs;
    });
}

function relativeDay(
    day: string,
    today: string,
    tomorrow: string,
    yesterday: string,
    locale: string,
    t: ForecastTranslator,
): { text: string; isRelative: boolean } {
    if (day === today) return { text: t("dayTodayWord"), isRelative: true };
    if (day === tomorrow)
        return { text: t("dayTomorrowWord"), isRelative: true };
    if (day === yesterday)
        return { text: t("dayYesterdayWord"), isRelative: true };
    return {
        text: formatShortDay(locale, day, today, "short"),
        isRelative: false,
    };
}

function formatWhen(
    iso: string,
    mode: "at" | "until",
    ctx: {
        timezone: string;
        today: string;
        tomorrow: string;
        yesterday: string;
        locale: string;
        t: ForecastTranslator;
    },
): string {
    const day = plantDay(ctx.timezone, 0, new Date(iso));
    const clock = formatClock(iso, ctx.timezone);
    const { text, isRelative } = relativeDay(
        day,
        ctx.today,
        ctx.tomorrow,
        ctx.yesterday,
        ctx.locale,
        ctx.t,
    );
    if (ctx.locale.startsWith("tr")) {
        const suffix =
            mode === "at"
                ? turkishClockLocative(clock)
                : turkishClockDative(clock);
        return `${text} ${clock}${suffix}`;
    }
    if (mode === "at") {
        return isRelative ? `${text} at ${clock}` : `on ${text} at ${clock}`;
    }
    return `${text} ${clock}`;
}

function formatSpan(
    startIso: string,
    endIso: string,
    ctx: {
        timezone: string;
        today: string;
        tomorrow: string;
        yesterday: string;
        locale: string;
        t: ForecastTranslator;
    },
): string {
    const startDay = plantDay(ctx.timezone, 0, new Date(startIso));
    const endDay = plantDay(ctx.timezone, 0, new Date(endIso));
    const startClock = formatClock(startIso, ctx.timezone);
    const endClock = formatClock(endIso, ctx.timezone);
    const startLabel = relativeDay(
        startDay,
        ctx.today,
        ctx.tomorrow,
        ctx.yesterday,
        ctx.locale,
        ctx.t,
    ).text;
    if (startDay === endDay) return `${startLabel} ${startClock}–${endClock}`;
    const endLabel = relativeDay(
        endDay,
        ctx.today,
        ctx.tomorrow,
        ctx.yesterday,
        ctx.locale,
        ctx.t,
    ).text;
    return `${startLabel} ${startClock} – ${endLabel} ${endClock}`;
}

type OutageFormatCtx = {
    timezone: string;
    today: string;
    tomorrow: string;
    yesterday: string;
    locale: string;
    t: ForecastTranslator;
    dayWord: string;
    dayStartMs: number;
    dayEndMs: number;
    nowMs: number;
    units: Units;
    format: Format;
};

function formatEndedOutage(
    item: DayOutageItem,
    subject: string,
    panels: string,
    isWholeShownDay: boolean,
    ctx: OutageFormatCtx,
): string {
    const count = item.stations_out.length;
    if (isWholeShownDay) {
        if (item.effect === "plant_stopped")
            return ctx.t("dayOutageEndedFullAllDay", { day: ctx.dayWord });
        if (item.effect === "stations_out")
            return ctx.t("dayOutageEndedStationsAllDay", {
                subject,
                count,
                day: ctx.dayWord,
            });
        return ctx.t("dayOutageEndedPanelsAllDay", {
            panels,
            day: ctx.dayWord,
        });
    }
    const period = formatSpan(item.starts_at, item.ends_at!, ctx);
    if (item.effect === "plant_stopped")
        return ctx.t("dayOutageEndedFull", { period });
    if (item.effect === "stations_out")
        return ctx.t("dayOutageEndedStations", { subject, count, period });
    return ctx.t("dayOutageEndedPanels", { panels, period });
}

function formatPlannedOutage(
    item: DayOutageItem,
    subject: string,
    panels: string,
    isWholeShownDay: boolean,
    ctx: OutageFormatCtx,
): string {
    if (isWholeShownDay) {
        if (item.effect === "plant_stopped")
            return ctx.t("dayOutagePlannedFullAllDay", { day: ctx.dayWord });
        if (item.effect === "stations_out")
            return ctx.t("dayOutagePlannedStationsAllDay", {
                subject,
                day: ctx.dayWord,
            });
        return ctx.t("dayOutagePlannedPanelsAllDay", {
            panels,
            day: ctx.dayWord,
        });
    }
    const period = formatSpan(item.starts_at, item.ends_at!, ctx);
    if (item.effect === "plant_stopped")
        return ctx.t("dayOutagePlannedFull", { period });
    if (item.effect === "stations_out")
        return ctx.t("dayOutagePlannedStations", { subject, period });
    return ctx.t("dayOutagePlannedPanels", { panels, period });
}

function formatOneOutage(
    item: DayOutageItem,
    index: number,
    outages: readonly DayOutageItem[],
    ctx: OutageFormatCtx,
): string {
    const startMs = Date.parse(item.starts_at);
    const endMs = item.ends_at ? Date.parse(item.ends_at) : null;
    const panels =
        item.available_dc_mw != null
            ? ctx.format.panelPower(item.available_dc_mw, ctx.units)
            : "";
    const stationCount = item.stations_out.length;
    const subject =
        item.effect === "stations_out"
            ? ctx.t("dayOutageStations", {
                  count: stationCount,
                  numbers: formatStationNumbers(item.stations_out, ctx.locale),
              })
            : ctx.t("dayOutageFull");
    const isWholeShownDay =
        endMs !== null && startMs === ctx.dayStartMs && endMs === ctx.dayEndMs;

    if (endMs !== null && endMs <= ctx.nowMs) {
        return formatEndedOutage(item, subject, panels, isWholeShownDay, ctx);
    }
    if (startMs > ctx.nowMs && item.ends_at !== null) {
        return formatPlannedOutage(item, subject, panels, isWholeShownDay, ctx);
    }
    if (item.ends_at === null || endMs === null) {
        if (item.effect === "plant_stopped") return ctx.t("dayOutageFullOpen");
        if (item.effect === "stations_out")
            return ctx.t("dayOutageOpen", { subject, count: stationCount });
        return ctx.t("dayOutagePanelsOpen", { panels });
    }
    if (
        item.effect === "reduced_capacity" ||
        heldAtEnd(item, index, outages, endMs)
    ) {
        const when = formatWhen(item.ends_at, "until", ctx);
        if (item.effect === "plant_stopped")
            return ctx.t("dayOutageFullUntil", { when });
        if (item.effect === "stations_out")
            return ctx.t("dayOutageUntil", {
                subject,
                count: stationCount,
                when,
            });
        return ctx.t("dayOutagePanelsUntil", { panels, when });
    }
    const when = formatWhen(item.ends_at, "at", ctx);
    return ctx.t("dayOutageReturns", {
        subject,
        count: item.effect === "plant_stopped" ? 1 : stationCount,
        when,
    });
}

export function formatDayOutageLines(
    outages: readonly DayOutageItem[],
    {
        date,
        timezone,
        asOf,
        units,
        locale,
        t,
        format,
    }: {
        date: string;
        timezone: string;
        asOf: string;
        units: Units;
        locale: string;
        t: ForecastTranslator;
        format: Format;
    },
): string[] {
    if (!outages.length) return [];
    const nowDate = new Date(asOf);
    const nowMs = nowDate.getTime();
    const today = plantDay(timezone, 0, nowDate);
    const tomorrow = plantDay(timezone, 1, nowDate);
    const yesterday = plantDay(timezone, -1, nowDate);
    const [dayStartMs, dayEndMs] = localDayBoundsMs(date, timezone);
    const dayWord = relativeDay(
        date,
        today,
        tomorrow,
        yesterday,
        locale,
        t,
    ).text;
    const ctx: OutageFormatCtx = {
        timezone,
        today,
        tomorrow,
        yesterday,
        locale,
        t,
        dayWord,
        dayStartMs,
        dayEndMs,
        nowMs,
        units,
        format,
    };

    const lines: string[] = [];
    const seen = new Set<string>();
    for (let index = 0; index < outages.length; index++) {
        const line = formatOneOutage(outages[index]!, index, outages, ctx);
        if (!seen.has(line)) {
            seen.add(line);
            lines.push(line);
        }
    }
    return lines;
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
    const lines = formatDayOutageLines(outages, {
        date,
        timezone,
        asOf: asOf ?? new Date().toISOString(),
        units,
        locale,
        t,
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
