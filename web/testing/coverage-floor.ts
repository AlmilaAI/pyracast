const counters = {
    lines: ["LF", "LH"],
    branches: ["BRF", "BRH"],
    functions: ["FNF", "FNH"],
} as const;

type Metric = keyof typeof counters;
export type Floor = Record<Metric, number>;
type Totals = Record<Metric, { found: number; hit: number }>;

const metrics = Object.keys(counters) as Metric[];
export const frontendSourcePrefix = "web/src/";

export function lcovUnder(lcov: string, prefix: string): string {
    const records = lcov.split(/^end_of_record(?:\r?\n|$)/m);
    if (records.pop()?.trim())
        throw new Error("LCOV report ends inside a record");
    return records
        .filter((record) => /^SF:(.+)$/m.exec(record)?.[1]?.startsWith(prefix))
        .map((record) => `${record}end_of_record\n`)
        .join("");
}

export function lcovTotals(lcov: string): Totals {
    const sums = new Map<string, number>();
    for (const [, key, value] of lcov.matchAll(/^([A-Z]+):(\d+)$/gm))
        sums.set(key!, (sums.get(key!) ?? 0) + Number(value));
    return Object.fromEntries(
        metrics.map((metric) => {
            const [found, hit] = counters[metric];
            return [
                metric,
                { found: sums.get(found) ?? 0, hit: sums.get(hit) ?? 0 },
            ];
        }),
    ) as Totals;
}

// Percentages with one decimal, rounded down, so a floor copied from a report is met by it.
export function coverageFigures(lcov: string): Floor {
    const totals = lcovTotals(lcov);
    return Object.fromEntries(
        metrics.map((metric) => {
            const { found, hit } = totals[metric];
            return [metric, found ? Math.floor((hit * 1000) / found) / 10 : 0];
        }),
    ) as Floor;
}

export function coverageShortfalls(lcov: string, floor: Floor): string[] {
    const figures = coverageFigures(lcovUnder(lcov, frontendSourcePrefix));
    return metrics.flatMap((metric) =>
        figures[metric] < floor[metric]
            ? [
                  `${metric} ${figures[metric]}% is below the floor of ${floor[metric]}%`,
              ]
            : [],
    );
}
