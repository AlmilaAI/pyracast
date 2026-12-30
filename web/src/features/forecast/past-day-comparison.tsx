"use client";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiQuery, type Loaded } from "@/lib/api/query";
import { resourceState } from "@/ui/resource-state";
import {
    comparisonForecastTotal,
    type ComparisonDayData,
    type Performance,
} from "./comparison-figures";

export type PastDayComparison =
    | { kind: "inactive" }
    | { kind: "loading" }
    | {
          kind: "hours";
          data: Performance;
          day: ComparisonDayData;
          forecastTotal: number | null;
          reason: ComparisonDayData["reason"];
          resource: Loaded<Performance>;
      }
    | {
          kind: "no_hours";
          reason: ComparisonDayData["reason"];
      }
    | {
          kind: "failed";
          resource: Pick<Loaded<Performance>, "error" | "retry">;
      };

export const PERFORMANCE =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/";

export function pastDayRequest(
    scope: PlantScope,
    date: string,
    forecastInterval: number,
) {
    return {
        options: { path: scope, query: { start_date: date, end_date: date } },
        cacheKey: [forecastInterval],
    };
}

export function usePastDayComparison(
    scope: PlantScope,
    date: string,
    forecastInterval: number,
    enabled: boolean,
    poll: number | false,
): Loaded<Performance> | undefined {
    const { options, cacheKey } = pastDayRequest(scope, date, forecastInterval);
    const resource = useApiQuery(PERFORMANCE, options, {
        enabled,
        poll,
        staleTime: cadence.steady,
        cacheKey,
    });
    // A disabled query still hands out its stored answer; a chosen version must not be given it.
    return enabled ? resource : undefined;
}

export function resolvePastDayComparison(
    resource: Loaded<Performance> | undefined,
    date: string,
): PastDayComparison {
    if (!resource) return { kind: "inactive" };
    const state = resourceState(resource);
    if (state.status === "loading") return { kind: "loading" };
    if (state.status === "failed") return { kind: "failed", resource };
    const day = state.data.days.find((entry) => entry.date === date);
    if (day && day.hours.length > 0) {
        return {
            kind: "hours",
            data: state.data,
            day,
            forecastTotal: comparisonForecastTotal(day.hours),
            reason: day.compared_intervals === 0 ? day.reason : null,
            resource,
        };
    }
    return {
        kind: "no_hours",
        reason: day?.reason ?? null,
    };
}
