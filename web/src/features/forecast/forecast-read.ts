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
};

export type ForecastQuery = ForecastRequest & {
    poll: PollCadence<Forecast>;
    staleTime?: number;
};

export function forecastRequest({
    scope,
    date,
    forecastInterval,
    forecastId,
}: ForecastRequest) {
    return {
        options: {
            path: scope,
            query: {
                date,
                forecast_id: forecastId,
            },
        },
        cacheKey: [forecastInterval],
    };
}

export function useForecastRead(
    { poll, staleTime, ...request }: ForecastQuery,
    enabled = true,
): Loaded<Forecast> {
    const { options, cacheKey } = forecastRequest(request);
    return useApiQuery(FORECAST, options, {
        poll,
        enabled,
        staleTime,
        cacheKey,
    });
}
