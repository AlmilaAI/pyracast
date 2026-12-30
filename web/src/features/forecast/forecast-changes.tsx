"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import { roundedEnergy, scaleDecimal } from "@/lib/format/number";
import {
    fromPlantDay,
    plantDay,
    shiftDay,
    turkishClockLocative,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits, type DisplayUnits } from "@/ui/plant-units";
import type { ForecastInterval } from "./forecast-intervals";

type Deadlines = NonNullable<Forecast["plan_deadlines"]>;
type Reference = NonNullable<Forecast["reference"]>;
type Hour = Pick<ForecastInterval, "start" | "energy_mwh">;
type Difference = {
    previous: number | null;
    delta: number | null;
    changed: boolean;
};
export type HourChanges = {
    column: "sent" | "plan" | "morning" | null;
    differences: Map<number, Difference>;
    closedThrough: number;
};

function compare(hours: Hour[], reference: Reference, units: DisplayUnits) {
    const values = new Map(
        reference.hours.map((row) => [Date.parse(row.start), row]),
    );
    const differences = new Map<number, Difference>();
    let largest: { start: number; delta: number } | undefined;
    // Subtract whole display steps so floating-point noise cannot break ties or lot thresholds.
    const { scale, hourly_decimals: decimals } = units;
    const factor = 10 ** decimals;
    const steps = (mwh: number) =>
        Math.round(roundedEnergy(mwh, scale, decimals) * factor);
    let count = 0;
    let missing = false;
    for (const row of hours) {
        const start = Date.parse(row.start);
        const match = values.get(start);
        const previous = match?.energy_mwh ?? null;
        const delta =
            previous == null ||
            row.energy_mwh == null ||
            match?.delta_mwh == null
                ? null
                : (steps(row.energy_mwh) - steps(previous)) / (factor * scale);
        if (delta == null) missing = true;
        else if (delta) {
            count++;
            if (!largest || Math.abs(delta) > Math.abs(largest.delta))
                largest = { start, delta };
        }
        differences.set(start, { previous, delta, changed: false });
    }
    // Only de-emphasize small moves when a market lot or more changed elsewhere.
    const filterLots =
        units.scale === 1 && largest && Math.abs(largest.delta) >= 0.1;
    for (const item of differences.values()) {
        if (item.delta && (!filterLots || Math.abs(item.delta) >= 0.1)) {
            item.changed = true;
        }
    }
    return { differences, largest, count, missing };
}

function serverTimeNow({ asOf, sentAt }: { asOf: string; sentAt: number }) {
    const server = Date.parse(asOf);
    return Number.isFinite(server)
        ? server + Math.max(0, Date.now() - sentAt)
        : Date.now();
}

function useDeadlineClock(
    scopeKey: string,
    asOf: string,
    sentAt: number,
    gates: Deadlines | null | undefined,
    expires: number,
    refresh?: () => unknown,
) {
    // Include the whole request in elapsed time so a slow response cannot extend a deadline.
    // Keep the first request when polling returns the same snapshot.
    const [anchor, setAnchor] = useState({ asOf, sentAt });
    if (anchor.asOf !== asOf) setAnchor({ asOf, sentAt });
    const [now, setNow] = useState(() => serverTimeNow(anchor));
    const crossedPlan = useRef<string | null>(null);
    const lastTime = useEffectEvent(() => now);
    const reload = useEffectEvent(() => {
        void Promise.resolve(refresh?.()).catch(() => {});
    });
    useEffect(() => {
        const prior = lastTime();
        const initial = Math.max(prior, serverTimeNow(anchor));
        const started = performance.now();
        const read = () => initial + (performance.now() - started);
        if (!gates) {
            const delay = expires - initial;
            if (delay > 0) {
                const end = setTimeout(() => setNow(read()), Math.ceil(delay));
                return () => clearTimeout(end);
            }
            return;
        }
        const sale = Date.parse(gates.sale);
        const plan = Date.parse(gates.plan);
        const anchorMs = Date.parse(anchor.asOf);
        const day = Date.parse(gates.day_start);
        const hour = 3600000;
        const lead = gates.revision_minutes * 60000;
        const planKey = `${scopeKey}|${gates.plan}`;
        let timer: ReturnType<typeof setTimeout>;
        let previous = prior;
        function tick() {
            clearTimeout(timer);
            if (document.hidden) return;
            const current = read();
            setNow(current);
            if (
                previous < plan &&
                current >= plan &&
                anchorMs < plan &&
                crossedPlan.current !== planKey
            ) {
                crossedPlan.current = planKey;
                reload();
            }
            previous = current;
            const nextHour =
                day + (Math.floor((current + lead - day) / hour) + 1) * hour;
            const next = [
                sale,
                plan,
                day,
                nextHour - lead,
                day + 24 * hour,
            ].find((at) => at > current && at <= day + 24 * hour);
            if (next) timer = setTimeout(tick, next - current);
        }
        tick();
        document.addEventListener("visibilitychange", tick);
        return () => {
            clearTimeout(timer);
            document.removeEventListener("visibilitychange", tick);
        };
    }, [scopeKey, anchor, gates, expires]);
    return now;
}

function referenceColumn(kind: Reference["kind"]): HourChanges["column"] {
    return kind === "confirmed" || kind === "published" ? "plan" : kind;
}

function resolveDeadlineLine(
    gates: Deadlines,
    hours: Hour[],
    now: number,
    closedThrough: number,
    clock: (at: string | number) => string,
    t: ReturnType<typeof useTranslations<"ForecastChanges">>,
): string | undefined {
    const lead = gates.revision_minutes * 60000;
    if (now < Date.parse(gates.sale))
        return t("sale", { time: clock(gates.sale) });
    if (now < Date.parse(gates.plan))
        return t("filing", { time: clock(gates.plan) });
    if (now >= Date.parse(gates.day_start)) {
        const first = hours.find(
            (row) => Date.parse(row.start) > closedThrough,
        );
        if (first) {
            return t("revision", {
                hour: clock(first.start),
                time: clock(Date.parse(first.start) - lead),
            });
        }
    }
    return undefined;
}

export function useForecastChanges(
    forecast: Forecast,
    sentAt: number,
    hours: Hour[],
    hasDaylightGap: boolean,
    refresh?: () => unknown,
) {
    const locale = useLocale();
    const t = useTranslations("ForecastChanges");
    const filedPlan = useTranslations("FiledPlan");
    const units = usePlantUnits();
    const format = useFormat();
    const gates = forecast.plan_deadlines;
    const zone = forecast.timezone;
    const expires =
        !gates && forecast.reference
            ? Date.parse(fromPlantDay(shiftDay(forecast.date, 1), zone) ?? "")
            : 0;
    const now = useDeadlineClock(
        `${forecast.plant_id ?? ""}|${forecast.date}`,
        forecast.as_of,
        sentAt,
        gates,
        expires,
        refresh,
    );
    const clock = (at: string | number) => format.clock(at, zone);
    const today = plantDay(zone, 0, new Date(now));
    const live =
        forecast.date >= today &&
        forecast.date <= plantDay(zone, 1, new Date(now));
    const reference =
        live && forecast.provisional_record_days == null
            ? forecast.reference
            : null;
    const table: HourChanges = {
        column: null,
        differences: new Map(),
        closedThrough: -Infinity,
    };
    let deadline: string | undefined;
    if (live && gates) {
        table.closedThrough = now + gates.revision_minutes * 60000;
        deadline = resolveDeadlineLine(
            gates,
            hours,
            now,
            table.closedThrough,
            clock,
            t,
        );
    }
    let summary: string | undefined;
    if (reference && hours.length) {
        const refKind = reference.kind;
        const { differences, largest, count, missing } = compare(
            hours,
            reference,
            units,
        );
        const time = clock(reference.at);
        if (largest) {
            table.column = referenceColumn(refKind);
            table.differences = differences;
            const amount = scaleDecimal(largest.delta, units.scale);
            const hour = clock(largest.start);
            const params = {
                time,
                count,
                hour:
                    locale === "tr" ? hour + turkishClockLocative(hour) : hour,
                delta:
                    (amount < 0 ? "−" : "+") +
                    format.recorded(Math.abs(amount)),
                unit: units.energy,
            };
            summary =
                refKind === "confirmed"
                    ? filedPlan("confirmedDiff", params)
                    : refKind === "published"
                      ? filedPlan("publishedDiff", params)
                      : t(`${refKind}Changed`, params);
        } else if (!missing && !hasDaylightGap) {
            summary =
                refKind === "confirmed"
                    ? filedPlan("confirmedEq")
                    : refKind === "published"
                      ? filedPlan("publishedEq")
                      : t(`${refKind}Same`, { time });
        }
    }
    const line = (summary || deadline) && (
        <div className="forecast-changes">
            {summary && <strong>{summary}</strong>}
            {deadline && <span>{deadline}</span>}
        </div>
    );
    return { line, table, live, today };
}
