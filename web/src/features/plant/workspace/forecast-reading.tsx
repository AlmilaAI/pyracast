"use client";
import dynamic from "next/dynamic";
import type { ReactNode } from "react";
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

export function PlantForecast({
    resource,
    comparison,
    productionFromFiles = false,
    afterTotal,
}: {
    resource?: Loaded<Forecast>;
    comparison?: Loaded<Performance>;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
}) {
    const t = useTranslations("PlantWorkspace");
    const loading = t("loadingGeneration");
    return (
        <section className="panel">
            {resource ? (
                <Resource resource={resource} loading={loading}>
                    {(forecast) => (
                        <>
                            {forecast.last_mail && (
                                <LastMailNotice lastMail={forecast.last_mail} />
                            )}
                            <ForecastPanel
                                forecast={forecast}
                                sentAt={resource.sentAt ?? resource.updatedAt}
                                retrying={Boolean(resource.retryAfter)}
                                refreshing={resource.refreshing}
                                readFailed={Boolean(resource.error)}
                                productionFromFiles={productionFromFiles}
                                afterTotal={afterTotal}
                                comparison={comparison}
                                onRefresh={resource.retry}
                                onReloadForecast={resource.reload}
                            />
                        </>
                    )}
                </Resource>
            ) : (
                <p role="status">{loading}</p>
            )}
        </section>
    );
}
