import { isAhead } from "@/lib/outage-days";
import type { OutageRow } from "./model";

const isRunning = (row: OutageRow, edited: number | undefined) =>
    row.status === "active" &&
    (!row.ends_at || isAhead(row.ends_at)) &&
    row.id !== edited;

// The running record that holds each station out; the rows come latest first, so the earliest stands.
export function runningStationRecords(
    outages: readonly OutageRow[],
    edited?: number,
): ReadonlyMap<number, OutageRow> {
    return new Map(
        outages
            .filter(
                (row) =>
                    row.effect === "stations_out" && isRunning(row, edited),
            )
            .flatMap((row) =>
                row.stations_out.map((number) => [number, row] as const),
            ),
    );
}

export function runningStop(outages: readonly OutageRow[], edited?: number) {
    return outages.find(
        (row) => row.effect === "plant_stopped" && isRunning(row, edited),
    );
}
