import { roundedEnergy, type HourlyPolicy } from "./format/number";
import type { ExportBasis } from "./export-file";

type Contributor = {
    measurementBasis: ExportBasis | null;
    period?: readonly [number, number];
    dayTotalMwh?: number | null;
};

// Hourly sums compare instants. A daily sum also needs identical delivery bounds.
export function forecastGroups<T extends Contributor>(plants: readonly T[]) {
    const bases = (["net_export", "ac_generation"] as const).filter((basis) =>
        plants.some((item) => item.measurementBasis === basis),
    );
    const unknown = plants.some(
        (item) =>
            !item.measurementBasis || !bases.includes(item.measurementBasis),
    );
    const mixed = bases.length > 1;
    const indexed = plants.map((item, index) => ({ item, index }));
    const groups = (mixed ? bases : [null]).map((basis) => {
        const entries = basis
            ? indexed.filter(({ item }) => item.measurementBasis === basis)
            : indexed;
        const daily =
            !unknown &&
            entries.every(
                ({ item }) =>
                    item.period?.[0] === entries[0]!.item.period?.[0] &&
                    item.period?.[1] === entries[0]!.item.period?.[1] &&
                    item.dayTotalMwh != null,
            );
        return { basis, entries, daily };
    });
    return {
        groups,
        unknown,
        mixed,
        showPlantBasis: mixed || (unknown && bases.length > 0),
    };
}

export function keepForecastEdge(
    before: number | null | undefined,
    { scale, hourly_decimals }: HourlyPolicy,
) {
    if (before == null || !Number.isFinite(before)) return true;
    return before !== 0 && roundedEnergy(before, scale, hourly_decimals) !== 0;
}

// Suppress zero edges only when every forecast was zero before recorded stops.
// The list uses unsorted instants. The workbook supplies its sorted rows.
export function listedForecastHours<T>(
    hours: T[],
    startOf: (hour: T) => number,
    keep: (hour: T) => boolean,
): T[] {
    let first = Infinity;
    let last = -Infinity;
    for (const hour of hours) {
        if (!keep(hour)) continue;
        const at = startOf(hour);
        first = Math.min(first, at);
        last = Math.max(last, at);
    }
    return first > last
        ? hours
        : hours.filter((hour) => {
              const at = startOf(hour);
              return first <= at && at <= last;
          });
}
