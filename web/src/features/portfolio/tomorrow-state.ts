import type { Forecast } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";

export const isRecomputing = (
    { data, error }: TurnRead<Forecast>,
    offline: boolean,
): boolean =>
    !offline &&
    !error &&
    data?.forecast_update?.state === "updating" &&
    !data.forecast_update.late;

/** Whether a plant's figures are still waited for, known to be superseded, or neither. */
export function tomorrowReadState(
    read: TurnRead<Forecast>,
    offline: boolean,
): "waiting" | "superseded" | "current" {
    const { data, error, outdated } = read;
    if (!data) return error ? "current" : "waiting";
    // Offline nothing new arrives, so nothing is worth waiting for.
    if (!error && !offline && (outdated || isRecomputing(read, offline)))
        return "waiting";
    const update = data.forecast_update?.state;
    return error || outdated || update === "updating" || update === "failed"
        ? "superseded"
        : "current";
}
