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
