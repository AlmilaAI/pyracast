const DAY_MS = 86_400_000;
const HOUR_MS = 3_600_000;

export function dataIntervalRange<T>(
    rows: T[],
    hasData: (row: T) => boolean,
): T[] {
    const first = rows.findIndex(hasData);
    if (first === -1) return [];
    const last = rows.findLastIndex(hasData);
    return rows.slice(first, last + 1);
}

export function hourHasProduction<T>(
    rows: readonly T[],
    hasProduction: (row: T) => boolean,
): boolean {
    return rows.some(hasProduction);
}

function localDateOf(timeZone: string): (instantMs: number) => string {
    const formatter = new Intl.DateTimeFormat("en-CA", {
        timeZone,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
    });
    return (instantMs: number) => formatter.format(instantMs);
}

function dayEdge(
    dateOf: (instantMs: number) => string,
    date: string,
    low: number,
    high: number,
    start: boolean,
): number {
    let lo = low;
    let hi = high;
    while (hi - lo > 1) {
        const mid = Math.floor((hi + lo) / 2);
        if ((dateOf(mid) === date) === start) hi = mid;
        else lo = mid;
    }
    return hi;
}

export function localDayBoundsMs(
    date: string,
    timeZone: string,
    sampleMs?: number,
): readonly [number, number] {
    const dateOf = localDateOf(timeZone);
    const noon = Date.parse(`${date}T12:00:00Z`);
    let sample =
        sampleMs !== undefined &&
        Number.isFinite(sampleMs) &&
        dateOf(sampleMs) === date
            ? sampleMs
            : noon;
    if (dateOf(sample) !== date) {
        for (const offset of [-12, 12, -24, 24]) {
            const candidate = noon + offset * HOUR_MS;
            if (dateOf(candidate) === date) {
                sample = candidate;
                break;
            }
        }
    }
    const margin = 2 * DAY_MS;
    return [
        dayEdge(dateOf, date, sample - margin, sample, true),
        dayEdge(dateOf, date, sample, sample + margin, false),
    ];
}

export type ElapsedHourBucket<T> = {
    index: number;
    startMs: number;
    endMs: number;
    rows: T[];
};

export function groupByElapsedHour<T>(
    rows: readonly T[],
    {
        dayStartMs,
        dayEndMs,
        startOf,
        includeEmptyHours = false,
    }: {
        dayStartMs: number;
        dayEndMs?: number;
        startOf: (row: T) => number;
        includeEmptyHours?: boolean;
    },
): ElapsedHourBucket<T>[] {
    const buckets = new Map<number, T[]>();
    for (const row of rows) {
        const index = Math.floor((startOf(row) - dayStartMs) / HOUR_MS);
        const bucket = buckets.get(index);
        if (bucket) bucket.push(row);
        else buckets.set(index, [row]);
    }
    let indices: number[];
    if (includeEmptyHours && dayEndMs !== undefined && dayEndMs > dayStartMs) {
        const count = Math.ceil((dayEndMs - dayStartMs) / HOUR_MS);
        indices = Array.from({ length: count }, (_, idx) => idx);
    } else {
        indices = [...buckets.keys()].sort((a, b) => a - b);
    }
    return indices.map((index) => {
        const startMs = dayStartMs + index * HOUR_MS;
        const endMs =
            dayEndMs !== undefined
                ? Math.min(startMs + HOUR_MS, dayEndMs)
                : startMs + HOUR_MS;
        return {
            index,
            startMs,
            endMs,
            rows: buckets.get(index) ?? [],
        };
    });
}

export function sumCompleteHour<T>(
    rows: readonly T[],
    hourStartMs: number,
    hourEndMs: number,
    {
        startOf,
        endOf,
        valueOf,
        sum,
        expectedDurationMs,
    }: {
        startOf: (row: T) => number;
        endOf: (row: T) => number;
        valueOf: (row: T) => number | null;
        sum: (values: number[]) => number;
        expectedDurationMs?: number;
    },
): { total: number | null; complete: boolean } {
    const ordered = [...rows].sort((a, b) => startOf(a) - startOf(b));
    let cursor = hourStartMs;
    const values: number[] = [];
    for (const row of ordered) {
        const startMs = startOf(row);
        const endMs = endOf(row);
        const value = valueOf(row);
        if (
            startMs !== cursor ||
            endMs <= cursor ||
            endMs > hourEndMs ||
            (expectedDurationMs !== undefined &&
                endMs - startMs !== expectedDurationMs) ||
            value === null
        ) {
            return { total: null, complete: false };
        }
        values.push(value);
        cursor = endMs;
    }
    const complete = cursor === hourEndMs && values.length > 0;
    return { total: complete ? sum(values) : null, complete };
}
