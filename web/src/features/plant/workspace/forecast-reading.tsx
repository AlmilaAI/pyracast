"use client";
import dynamic from "next/dynamic";
import { useState, type ComponentProps, type ReactNode } from "react";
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

/** An answer the server gave before the shown one never takes its place. */
function useNewestAnswer(forecast: Forecast, sentAt: number) {
    const [newest, setNewest] = useState({ forecast, sentAt });
    if (
        Date.parse(forecast.answered_at) <
        Date.parse(newest.forecast.answered_at)
    )
        return newest;
    if (newest.forecast !== forecast) setNewest({ forecast, sentAt });
    return { forecast, sentAt };
}

function NewestForecast({
    forecast,
    sentAt,
    ...panel
}: ComponentProps<typeof ForecastPanel>) {
    const shown = useNewestAnswer(forecast, sentAt);
    const { last_mail: lastMail } = shown.forecast;
    return (
        <>
            {lastMail && <LastMailNotice lastMail={lastMail} />}
            <ForecastPanel {...shown} {...panel} />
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
                        <NewestForecast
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
