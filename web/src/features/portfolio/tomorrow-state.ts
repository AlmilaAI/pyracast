import { dayTotal } from "@/features/forecast/day-forecast";
import type { Forecast } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";

export const isRecomputing = (
    { data, error }: TurnRead<Forecast>,
    stalled: boolean,
): boolean =>
    !stalled &&
    !error &&
    data?.forecast_update?.state === "updating" &&
    !data.forecast_update.late;

/**
 * Whether a plant's figures are still waited for or known to be superseded. `stalled`: nothing is read
 * again, offline or while the plant list cannot be read, so nothing is worth waiting for.
 */
export function tomorrowReadState(
    read: TurnRead<Forecast>,
    stalled: boolean,
): "waiting" | "superseded" | "settled" {
    const { data, error, outdated } = read;
    if (!data) return error ? "settled" : "waiting";
    if (!error && !stalled && (outdated || isRecomputing(read, stalled)))
        return "waiting";
    const update = data.forecast_update?.state;
    return error || outdated || update === "updating" || update === "failed"
        ? "superseded"
        : "settled";
}

/** Whether the file of all plants holds figures for this plant that are known to be superseded. */
export const hasPreviousForecast = (
    read: TurnRead<Forecast> | undefined,
    stalled: boolean,
): boolean =>
    !!read?.data &&
    dayTotal(read.data).kind !== "none" &&
    tomorrowReadState(read, stalled) === "superseded";
