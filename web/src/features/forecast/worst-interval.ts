import type { ComparisonInterval } from "./comparison-figures";

export type QuarterHourGroup = {
    hour: ComparisonInterval;
    quarters: ComparisonInterval[];
};

export type WorstInterval = {
    row: ComparisonInterval;
    hourStart: string | null;
    ties: number;
};

function isScoredWithError(
    row: ComparisonInterval,
): row is ComparisonInterval & { forecast_error_mwh: number } {
    return (
        row.scored &&
        !row.curtailed &&
        row.actual_energy_mwh != null &&
        row.forecast_energy_mwh != null &&
        row.forecast_error_mwh != null &&
        Number.isFinite(row.forecast_error_mwh)
    );
}

/** Largest absolute scored forecast miss in whole watt-hours, picking the earliest start on ties. */
export function worstScoredInterval(
    rows: readonly ComparisonInterval[],
    groups?: readonly QuarterHourGroup[],
): WorstInterval | null {
    let best: ComparisonInterval | null = null;
    let bestStartMs = Number.POSITIVE_INFINITY;
    let bestHourStart: string | null = null;
    let bestWh = 0;
    let ties = 0;

    const consider = (row: ComparisonInterval, hourStart: string | null) => {
        if (!isScoredWithError(row)) return;
        const absWh = Math.round(Math.abs(row.forecast_error_mwh) * 1e6);
        if (absWh <= 0) return;
        const startMs = Date.parse(row.start);
        if (absWh > bestWh) {
            best = row;
            bestStartMs = startMs;
            bestHourStart = hourStart;
            bestWh = absWh;
            ties = 0;
        } else if (absWh === bestWh) {
            ties += 1;
            if (startMs < bestStartMs) {
                best = row;
                bestStartMs = startMs;
                bestHourStart = hourStart;
            }
        }
    };

    if (groups) {
        for (const group of groups) {
            for (const quarter of group.quarters) {
                consider(quarter, group.hour.start);
            }
        }
    } else {
        for (const row of rows) {
            consider(row, null);
        }
    }

    return best ? { row: best, hourStart: bestHourStart, ties } : null;
}
