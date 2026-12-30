"use client";
import dynamic from "next/dynamic";
import { useState, type ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { sectionUnavailable } from "@/lib/on-demand";
import type { Performance } from "@/features/forecast/comparison-figures";
import { ForecastPanel } from "@/features/forecast/forecast-panel";
import { Resource } from "@/ui/resource";

const LastMailNotice = dynamic(
    () =>
        import("@/features/forecast/last-mail-notice").then(
            (module) => module.LastMailNotice,
            sectionUnavailable,
        ),
    { loading: () => null },
);

function forecastViewKey(forecast: Forecast) {
    return `${forecast.plant_id}|${forecast.date}|${forecast.selection?.mode ?? ""}|${forecast.selection?.forecast_id ?? ""}|${forecast.result?.resolution_minutes ?? ""}`;
}

function FreshForecastPanel({
    forecast,
    sentAt,
    retrying,
    refreshing,
    readFailed,
    productionFromFiles,
    afterTotal,
    comparison,
    onRefresh,
    onOpenExport,
}: {
    forecast: Forecast;
    sentAt: number;
    retrying: boolean;
    refreshing: boolean;
    readFailed: boolean;
    productionFromFiles: boolean;
    afterTotal?: ReactNode;
    comparison?: Loaded<Performance>;
    onRefresh?: () => void;
    onOpenExport?: () => void;
}) {
    // Stale polls with an older server as_of cannot overwrite newer state or reopen gates.
    const key = forecastViewKey(forecast);
    const [latest, setLatest] = useState<{
        key: string;
        forecast: Forecast;
        sentAt: number;
    }>({ key, forecast, sentAt });
    const incomingMs = Date.parse(forecast.as_of);
    const storedMs = Date.parse(latest.forecast.as_of);
    const shouldReplace =
        latest.key !== key ||
        !Number.isFinite(storedMs) ||
        !Number.isFinite(incomingMs) ||
        incomingMs >= storedMs;
    if (shouldReplace && latest.forecast !== forecast) {
        setLatest({ key, forecast, sentAt });
    }
    const shown = shouldReplace ? forecast : latest.forecast;
    const shownSentAt = shouldReplace ? sentAt : latest.sentAt;

    return (
        <>
            {shown.last_mail && <LastMailNotice lastMail={shown.last_mail} />}
            <ForecastPanel
                forecast={shown}
                sentAt={shownSentAt}
                retrying={retrying}
                refreshing={refreshing}
                readFailed={readFailed}
                productionFromFiles={productionFromFiles}
                afterTotal={afterTotal}
                comparison={comparison}
                onRefresh={onRefresh}
                onOpenExport={onOpenExport}
            />
        </>
    );
}

export function PlantForecast({
    resource,
    comparison,
    productionFromFiles = false,
    afterTotal,
    onOpenExport,
}: {
    resource?: Loaded<Forecast>;
    comparison?: Loaded<Performance>;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    onOpenExport?: () => void;
}) {
    const t = useTranslations("PlantWorkspace");
    const loading = t("loadingGeneration");
    return (
        <section className="panel">
            {resource ? (
                <Resource resource={resource} loading={loading}>
                    {(forecast) => (
                        <FreshForecastPanel
                            forecast={forecast}
                            sentAt={resource.sentAt ?? resource.updatedAt}
                            retrying={Boolean(resource.retryAfter)}
                            refreshing={resource.refreshing}
                            readFailed={Boolean(resource.error)}
                            productionFromFiles={productionFromFiles}
                            afterTotal={afterTotal}
                            comparison={comparison}
                            onRefresh={resource.retry}
                            onOpenExport={onOpenExport}
                        />
                    )}
                </Resource>
            ) : (
                <p role="status">{loading}</p>
            )}
        </section>
    );
}
