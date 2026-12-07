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

export function sameCapacity(left: CapacityRow, right: CapacityRow) {
    return (
        left.first_day === right.first_day &&
        left.export_limit_mw === right.export_limit_mw &&
        left.dc_capacity_mw === right.dc_capacity_mw
    );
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
    const merged =
        next &&
        next.dc_capacity_mw === previous.dc_capacity_mw &&
        next.export_limit_mw === previous.export_limit_mw;
    return {
        kind: "continues",
        firstDay: row.first_day,
        exportLimit: previous.export_limit_mw,
        panelCapacity: previous.dc_capacity_mw,
        ...(merged && { mergedDay: next.first_day }),
    } as const;
}
