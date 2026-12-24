import { localHourBounds } from "./format/time";
import { sumCompleteHour } from "./intervals";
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
export type ProductionSource =
    "settlement" | "provisional" | "manual" | "uploaded";

export type Bounds = Pick<Interval, "starts_at" | "ends_at">;
const QUARTER_MS = 15 * 60_000;

export function intervalKey(row: Bounds) {
    return `${row.starts_at}/${row.ends_at}`;
}

export function distinctIntervals<T extends Bounds>(
    intervals: readonly T[],
): T[] {
    const first = new Map<string, T>();
    for (const interval of intervals) {
        const key = intervalKey(interval);
        if (!first.has(key)) first.set(key, interval);
    }
    return [...first.values()];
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

export type LocalHour = Bounds & { startMs: number; endMs: number };

export function groupByLocalHour<T extends Bounds>(
    items: readonly T[],
    timeZone: string,
): { key: string; hour: LocalHour; items: T[] }[] {
    const byHour = new Map<
        string,
        { key: string; hour: LocalHour; items: T[] }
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

/** Sums in whole watt-hours, so that shown energies add up without binary remainders. */
export function sumMwh(values: readonly number[]): number {
    return (
        values.reduce(
            (totalWh, value) => totalWh + Math.round(value * 1e6),
            0,
        ) / 1e6
    );
}

export function hourTotalMwh(
    hourStartMs: number,
    hourEndMs: number,
    slices: readonly TiledReading[],
): number | null {
    return sumCompleteHour(slices, hourStartMs, hourEndMs, {
        startOf: (slice) => Date.parse(slice.starts_at),
        endOf: (slice) => Date.parse(slice.ends_at),
        valueOf: (slice) =>
            slice.energy_mwh == null || slice.quality === "invalid"
                ? null
                : slice.energy_mwh,
        sum: sumMwh,
    }).total;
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

// What reverting several intervals of one hour restores together.
export function mergedRevertOutcome(
    outcomes: readonly RevertOutcomeValue[],
    hour: Bounds,
): RevertOutcome | null {
    const intervals = distinctIntervals(
        outcomes.flatMap((outcome) => outcome.intervals),
    ).sort((a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at));
    return revertOutcome({ intervals, token: "" }, hour);
}

type SourcedReading = Pick<Interval, "observation" | "effective">;

// The source saved with an entered value; one from before the plant's market code has no entry to correct.
export function storedSource({
    observation,
    effective,
}: SourcedReading): string | undefined {
    if (observation != null) return observation.source;
    return effective?.source_kind === "manual" && !effective.aggregated
        ? effective.source
        : undefined;
}

export function productionSource(row: SourcedReading): ProductionSource {
    const stored = storedSource(row);
    if (stored !== undefined)
        return stored === "operator" ? "manual" : "uploaded";
    if (row.effective?.source_kind === "settlement_injection")
        return "settlement";
    if (row.effective?.source_kind === "realtime_generation")
        return "provisional";
    return "manual";
}
