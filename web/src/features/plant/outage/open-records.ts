import type { Plant } from "@/lib/api";
import type { CapacityRow } from "../workspace/capacity-rows";
import type { OutageRow } from "./model";

const AC_MATCH_TOLERANCE = 1e-6;

const isOpen = (row: OutageRow, edited: number | undefined) =>
    row.status === "active" && !row.ends_at && row.id !== edited;

// When each station that an open record holds out went out; the rows come latest first, so the earliest stands.
export function openStationStarts(
    outages: readonly OutageRow[],
    edited?: number,
): ReadonlyMap<number, string> {
    return new Map(
        outages
            .filter(
                (row) => row.effect === "stations_out" && isOpen(row, edited),
            )
            .flatMap((row) =>
                row.stations_out.map(
                    (number) => [number, row.starts_at] as const,
                ),
            ),
    );
}

export function openStop(outages: readonly OutageRow[], edited?: number) {
    return outages.find(
        (row) => row.effect === "plant_stopped" && isOpen(row, edited),
    );
}

function stationWeights(capacity: CapacityRow): Map<number, number> {
    const count = capacity.inverter_station_count ?? 0;
    const weights = new Map<number, number>();
    const recorded = new Map<number, number>();
    for (const station of capacity.stations) {
        if (station.ac_capacity_mw !== null)
            recorded.set(station.number, station.ac_capacity_mw);
    }
    if (!recorded.size) {
        for (let number = 1; number <= count; number += 1)
            weights.set(number, 1);
        return weights;
    }
    let recordedSum = 0;
    for (const ac of recorded.values()) recordedSum += ac;
    const unrecorded = (capacity.inverter_capacity_mw ?? 0) - recordedSum;
    const each =
        recorded.size < count && unrecorded > AC_MATCH_TOLERANCE
            ? unrecorded / (count - recorded.size)
            : recordedSum / recorded.size;
    let min = Number.POSITIVE_INFINITY;
    let max = Number.NEGATIVE_INFINITY;
    for (let number = 1; number <= count; number += 1) {
        const weight = recorded.get(number) ?? each;
        weights.set(number, weight);
        if (weight < min) min = weight;
        if (weight > max) max = weight;
    }
    if (Math.abs(max - min) <= 1e-9 * Math.max(Math.abs(min), Math.abs(max))) {
        for (let number = 1; number <= count; number += 1)
            weights.set(number, 1);
    }
    return weights;
}

// Panel DC power left in service by other active partial outages on the current capacity row.
// Mirrors src/pyracast/incidents/capacity_timeline.py:CapacityInService.dc_mw.
export function inServiceDcMw(
    capacity: CapacityRow,
    outages: readonly OutageRow[],
    edited?: number,
): number | null {
    const active = outages.filter(
        (row) =>
            row.status === "active" &&
            row.id !== edited &&
            (row.effect === "stations_out" ||
                row.effect === "reduced_capacity"),
    );
    if (!active.length) return null;
    const count = capacity.inverter_station_count ?? 0;
    const stationsOut = new Set<number>();
    for (const row of active) {
        if (row.effect !== "stations_out") continue;
        for (const number of row.stations_out) {
            if (number >= 1 && number <= count) stationsOut.add(number);
        }
    }
    let dcMw = capacity.dc_capacity_mw;
    if (stationsOut.size && count > 0) {
        const weights = stationWeights(capacity);
        let left = 0;
        let total = 0;
        for (const [number, weight] of weights) {
            total += weight;
            if (!stationsOut.has(number)) left += weight;
        }
        if (total > 0) dcMw = (capacity.dc_capacity_mw * left) / total;
    }
    for (const row of active) {
        if (
            row.effect === "reduced_capacity" &&
            typeof row.available_dc_mw === "number" &&
            Number.isFinite(row.available_dc_mw)
        ) {
            dcMw = Math.min(dcMw, row.available_dc_mw);
        }
    }
    if (!(dcMw > 0) || dcMw >= capacity.dc_capacity_mw - 1e-9) return null;
    return dcMw;
}

// Whether the plant is known to earn a fixed price (or cannot trade on the market) on `day`.
// Unknown regime (null) returns false so low-price stops remain available until regime is declared.
export function hasFixedPrice(
    regime: Plant["regime"] | undefined,
    day: string,
): boolean {
    const rows = regime?.rows;
    if (!rows?.length) return false;
    const row = rows.find((item) => item.first_day <= day) ?? rows.at(-1);
    if (!row) return false;
    if (row.licence_kind !== "licensed") return true;
    if (row.scheme === "yekdem" || row.scheme === "yeka") {
        return row.scheme_ends_on === null || day <= row.scheme_ends_on;
    }
    return false;
}
