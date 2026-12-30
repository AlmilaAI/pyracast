"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import type { ReactNode } from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { sectionUnavailable } from "@/lib/on-demand";
import { PlantUnits } from "@/ui/plant-units";
import { resourceState } from "@/ui/resource-state";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { useComparisonReason } from "./comparison-reason";
import {
    comparisonForecastTotal,
    type ComparisonDayData,
    type Performance,
} from "./comparison-figures";

const HourlyComparison = dynamic(
    () =>
        import("./hourly-comparison").then(
            (module) => module.HourlyComparison,
            sectionUnavailable,
        ),
    { loading: () => null },
);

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

export function usePastDayComparison(
    scope: PlantScope,
    date: string,
    forecastInterval: number,
    enabled: boolean,
    poll: number | false,
): Loaded<Performance> | undefined {
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: { start_date: date, end_date: date },
        },
        { enabled, poll, cacheKey: [forecastInterval] },
    );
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

export function PastDayHours({
    state,
    children,
}: {
    state: PastDayComparison;
    children?: ReactNode;
}) {
    const t = useTranslations("ForecastPerformance");
    const reason = useComparisonReason();
    switch (state.kind) {
        case "inactive":
            return children ?? null;
        case "loading":
            return <p role="status">{t("loading_performance")}</p>;
        case "failed":
            return (
                <>
                    <ReadFailed resource={state.resource} />
                    {children}
                </>
            );
        case "no_hours": {
            const reasonText = reason(state.reason);
            return (
                <>
                    {reasonText && <Notice>{reasonText}</Notice>}
                    {children}
                </>
            );
        }
        case "hours": {
            const reasonText = reason(state.reason);
            return (
                <PlantUnits value={state.data.display_units}>
                    <div className="comparison-results interval-section">
                        <RefreshFailed resource={state.resource} />
                        {reasonText && <Notice>{reasonText}</Notice>}
                        {state.day.provisional_production !== "none" && (
                            <p className="fine">
                                {t("provisional_production")}
                            </p>
                        )}
                        <HourlyComparison
                            key={state.day.date}
                            day={state.day}
                            beside={state.data.beside}
                            intervalMinutes={
                                state.data.comparison_interval_minutes
                            }
                            timezone={state.data.timezone}
                            headingLevel="h3"
                        />
                    </div>
                </PlantUnits>
            );
        }
    }
}
