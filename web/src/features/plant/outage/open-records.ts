import type { OutageRow } from "./model";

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
