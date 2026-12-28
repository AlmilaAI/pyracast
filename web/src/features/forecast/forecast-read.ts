"use client";
import type { Forecast, PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded, type PollCadence } from "@/lib/api/query";

export const FORECAST =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/";

export type ForecastRequest = {
    scope: PlantScope;
    date: string;
    forecastInterval: number;
    forecastId?: number;
    best?: boolean;
};

export type ForecastQuery = ForecastRequest & { poll: PollCadence<Forecast> };

export function forecastRequest({
    scope,
    date,
    forecastInterval,
    forecastId,
    best,
}: ForecastRequest) {
    return {
        options: {
            path: scope,
            query: {
                date,
                forecast_id: forecastId,
                selection_mode: best ? ("best" as const) : undefined,
            },
        },
        cacheKey: [forecastInterval],
    };
}

export function useForecastRead(
    { poll, ...request }: ForecastQuery,
    enabled = true,
): Loaded<Forecast> {
    const { options, cacheKey } = forecastRequest(request);
    return useApiQuery(FORECAST, options, { poll, enabled, cacheKey });
}
