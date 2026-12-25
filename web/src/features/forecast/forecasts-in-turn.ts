"use client";
import type { Forecast } from "@/lib/api";
import { useReadsInTurn, type TurnRead } from "@/lib/api/reads-in-turn";
import {
    FORECAST,
    forecastRequest,
    type ForecastRequest,
} from "./forecast-read";

const isUpdating = ({ forecast_update }: Forecast) =>
    forecast_update?.state === "updating" ||
    forecast_update?.state === "failed";

/** One day of several plants, each under the key of its own Forecast page. */
export function useForecastsInTurn(
    requests: readonly ForecastRequest[],
    beat: number,
): TurnRead<Forecast>[] {
    return useReadsInTurn(
        FORECAST,
        requests.map(forecastRequest),
        beat,
        isUpdating,
    );
}
