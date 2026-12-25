import { plantDay } from "@/lib/format/time";
import type { components } from "@/lib/schema";

export type Capacity = components["schemas"]["CapacityOutput"];
export type CapacityRow = components["schemas"]["CapacityRowOutput"];

export function capacityOn(rows: readonly CapacityRow[], day: string) {
    return rows.find((row) => row.first_day <= day);
}

function endsBefore(day: string): string {
    return plantDay("UTC", -1, new Date(day));
}

export function capacityEnd(rows: readonly CapacityRow[], row: CapacityRow) {
    const next = rows[rows.indexOf(row) - 1];
    return next && endsBefore(next.first_day);
}

export function stationsHoldAc(row: CapacityRow | undefined): boolean {
    return (
        row !== undefined &&
        row.stations.some((station) => station.ac_capacity_mw !== null)
    );
}

// The count of the period next to one that lacks it, the later one first.
export function nearestStationCount(
    rows: readonly CapacityRow[],
    row: CapacityRow,
): CapacityRow | undefined {
    const counted = (other: CapacityRow) =>
        other.inverter_station_count !== null;
    const index = rows.indexOf(row);
    return (
        rows.slice(0, index).findLast(counted) ??
        rows.slice(index + 1).find(counted)
    );
}

const mostStations = 100;

// Blank is not declared (null); undefined is text that is not a whole number from 1 to 100.
export function stationCount(text: string): number | null | undefined {
    const value = text.trim();
    if (!value) return null;
    const count = /^\d+$/.test(value) ? Number(value) : 0;
    return count >= 1 && count <= mostStations ? count : undefined;
}

function sameData(left: unknown, right: unknown): boolean {
    if (left === right) return true;
    if (
        typeof left !== "object" ||
        typeof right !== "object" ||
        left === null ||
        right === null
    ) {
        return false;
    }
    if (Array.isArray(left) || Array.isArray(right)) {
        return (
            Array.isArray(left) &&
            Array.isArray(right) &&
            left.length === right.length &&
            left.every((item, index) => sameData(item, right[index]))
        );
    }
    const leftEntries = Object.entries(left);
    const rightRecord = right as Record<string, unknown>;
    return (
        leftEntries.length === Object.keys(rightRecord).length &&
        leftEntries.every(
            ([key, value]) =>
                Object.hasOwn(rightRecord, key) &&
                sameData(value, rightRecord[key]),
        )
    );
}

function sameValues(left: CapacityRow, right: CapacityRow) {
    return (
        left.export_limit_mw === right.export_limit_mw &&
        left.dc_capacity_mw === right.dc_capacity_mw &&
        left.inverter_capacity_mw === right.inverter_capacity_mw &&
        left.inverter_station_count === right.inverter_station_count &&
        sameData(left.arrays, right.arrays) &&
        sameData(left.stations, right.stations) &&
        sameData(left.storage, right.storage) &&
        sameData(left.other_generation, right.other_generation) &&
        sameData(left.field_sources, right.field_sources)
    );
}

export function sameCapacity(left: CapacityRow, right: CapacityRow) {
    return left.first_day === right.first_day && sameValues(left, right);
}

function around(rows: readonly CapacityRow[], row: CapacityRow) {
    const index = rows.indexOf(row);
    return [rows[index - 1], row, rows[index + 1]];
}

export function sameDeletion(
    shownRows: readonly CapacityRow[],
    shown: CapacityRow,
    rows: readonly CapacityRow[],
    row: CapacityRow,
) {
    const current = around(rows, row);
    return around(shownRows, shown).every((before, index) => {
        const after = current[index];
        return before && after
            ? before.entry === after.entry && sameCapacity(before, after)
            : before === after;
    });
}

export function canDeleteCapacity(
    rows: readonly CapacityRow[],
    row: CapacityRow,
) {
    return row.state !== "current" || rows.at(-1)?.entry !== row.entry;
}

export function capacityDeleteResult(
    rows: readonly CapacityRow[],
    row: CapacityRow,
) {
    const index = rows.indexOf(row);
    const previous = rows[index + 1];
    const next = rows[index - 1];
    if (!previous) {
        return {
            kind: "gap",
            firstDay: row.first_day,
            lastDay: endsBefore(next!.first_day),
        } as const;
    }
    const merged = next && sameValues(next, previous);
    return {
        kind: "continues",
        firstDay: row.first_day,
        exportLimit: previous.export_limit_mw,
        panelCapacity: previous.dc_capacity_mw,
        stations: previous.inverter_station_count,
        ...(merged && { mergedDay: next.first_day }),
    } as const;
}
