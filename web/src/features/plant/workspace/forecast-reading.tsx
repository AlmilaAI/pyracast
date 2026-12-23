"use client";
import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { Forecast, PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { ForecastPanel } from "@/features/forecast/forecast-panel";
import { Resource } from "@/ui/resource";

export type ForecastQuery = {
    scope: PlantScope;
    date: string;
    forecastInterval: number;
    forecastId?: number;
    best?: boolean;
    asIssued?: boolean;
    // Keeps the answers for different issues of one day apart.
    issueKey?: string;
    poll: number | false;
};

export function useForecastRead(
    {
        scope,
        date,
        forecastInterval,
        forecastId,
        best,
        asIssued,
        issueKey,
        poll,
    }: ForecastQuery,
    enabled = true,
): Loaded<Forecast> {
    return useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/",
        {
            path: scope,
            query: {
                date,
                forecast_id: forecastId,
                selection_mode: best ? "best" : undefined,
                as_issued: asIssued ? true : undefined,
            },
        },
        { poll, enabled, cacheKey: [forecastInterval, issueKey] },
    );
}

export function PlantForecast({
    resource,
    productionFromFiles = false,
    afterTotal,
    afterHours,
    onToggleAsIssued,
}: {
    resource?: Loaded<Forecast>;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    afterHours?: ReactNode;
    onToggleAsIssued?: () => void;
}) {
    const t = useTranslations("PlantWorkspace");
    const loading = t("loadingGeneration");
    return (
        <section className="panel">
            {resource ? (
                <Resource resource={resource} loading={loading}>
                    {(forecast) => (
                        <ForecastPanel
                            forecast={forecast}
                            retrying={Boolean(resource.retryAfter)}
                            productionFromFiles={productionFromFiles}
                            afterTotal={afterTotal}
                            afterHours={afterHours}
                            onToggleAsIssued={onToggleAsIssued}
                        />
                    )}
                </Resource>
            ) : (
                <p role="status">{loading}</p>
            )}
        </section>
    );
}
