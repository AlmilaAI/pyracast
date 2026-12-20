import { localHourBounds } from "./format/time";
import type { components } from "./schema";
export const QUALITIES = ["valid", "outage", "curtailed", "invalid"] as const;
export type Quality = (typeof QUALITIES)[number];
export function qualityOf(value: string | null | undefined): Quality {
    if (value === null || value === undefined) return "valid";
    const selected = QUALITIES.find((quality) => quality === value);
    if (selected === undefined)
        throw new Error("Unrecognized production quality.");
    return selected;
}

type Interval = components["schemas"]["ProductionIntervalOutput"];
export type RevertInterval = components["schemas"]["RevertIntervalOutput"];
type RevertOutcomeValue = components["schemas"]["RevertOutcomeOutput"];
export type ProductionSource = "settlement" | "provisional" | "manual";

type Bounds = Pick<Interval, "starts_at" | "ends_at">;
const QUARTER_MS = 15 * 60_000;

export function intervalKey(row: Bounds) {
    return `${row.starts_at}/${row.ends_at}`;
}

export function isQuarterInterval(row: Bounds): boolean {
    return Date.parse(row.ends_at) - Date.parse(row.starts_at) === QUARTER_MS;
}

type TiledReading = {
    starts_at: string;
    ends_at: string;
    energy_mwh: number | null;
    quality?: string | null;
};

export function groupByLocalHour<T extends Bounds>(
    items: readonly T[],
    timeZone: string,
): {
    key: string;
    hour: {
        starts_at: string;
        ends_at: string;
        startMs: number;
        endMs: number;
    };
    items: T[];
}[] {
    const byHour = new Map<
        string,
        {
            key: string;
            hour: {
                starts_at: string;
                ends_at: string;
                startMs: number;
                endMs: number;
            };
            items: T[];
        }
    >();
    for (const item of items) {
        const hour = localHourBounds(item.starts_at, timeZone) ?? {
            starts_at: item.starts_at,
            ends_at: item.ends_at,
            startMs: Date.parse(item.starts_at),
            endMs: Date.parse(item.ends_at),
        };
        const key = intervalKey(hour);
        const bucket = byHour.get(key);
        if (bucket) bucket.items.push(item);
        else byHour.set(key, { key, hour, items: [item] });
    }
    return [...byHour.values()]
        .map((group) => ({
            ...group,
            items: [...group.items].sort(
                (a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at),
            ),
        }))
        .sort((a, b) => a.hour.startMs - b.hour.startMs);
}

export function hourTotalMwh(
    hourStartMs: number,
    hourEndMs: number,
    slices: readonly TiledReading[],
): number | null {
    const ordered = [...slices].sort(
        (a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at),
    );
    let cursor = hourStartMs;
    let totalWh = 0;
    for (const slice of ordered) {
        const startMs = Date.parse(slice.starts_at);
        const endMs = Date.parse(slice.ends_at);
        if (
            startMs !== cursor ||
            endMs <= cursor ||
            endMs > hourEndMs ||
            slice.energy_mwh == null ||
            slice.quality === "invalid"
        ) {
            return null;
        }
        totalWh += Math.round(slice.energy_mwh * 1e6);
        cursor = endMs;
    }
    return cursor === hourEndMs ? totalWh / 1e6 : null;
}

export type RevertOutcome =
    | { kind: "earlier_entered"; energy: number }
    | { kind: "meter"; energy: number }
    | { kind: "bounded"; entry: RevertInterval }
    | { kind: "multiple"; entries: readonly RevertInterval[] }
    | { kind: "none" };

export function revertOutcome(
    value: RevertOutcomeValue | null | undefined,
    bounds: Pick<Interval, "starts_at" | "ends_at">,
    fallback?: Pick<
        NonNullable<Interval["effective"]>,
        "energy_mwh" | "source_kind" | "aggregated"
    > | null,
): RevertOutcome | null {
    if (value == null) {
        if (fallback && !fallback.aggregated) {
            return fallback.source_kind === "manual"
                ? { kind: "earlier_entered", energy: fallback.energy_mwh }
                : { kind: "meter", energy: fallback.energy_mwh };
        }
        return null;
    }
    const intervals = value.intervals;
    if (intervals.length === 0) return { kind: "none" };
    if (intervals.length === 1) {
        const [entry] = intervals;
        if (entry) {
            if (
                Date.parse(entry.starts_at) === Date.parse(bounds.starts_at) &&
                Date.parse(entry.ends_at) === Date.parse(bounds.ends_at)
            )
                return entry.source_kind === "earlier_entered"
                    ? { kind: "earlier_entered", energy: entry.energy_mwh }
                    : { kind: "meter", energy: entry.energy_mwh };
            return { kind: "bounded", entry };
        }
    }
    return { kind: "multiple", entries: intervals };
}

export function productionSource(
    row: Pick<Interval, "observation" | "effective">,
): ProductionSource {
    if (row.observation != null || row.effective?.aggregated === true)
        return "manual";
    if (row.effective?.source_kind === "settlement_injection")
        return "settlement";
    if (row.effective?.source_kind === "realtime_generation")
        return "provisional";
    return "manual";
}
