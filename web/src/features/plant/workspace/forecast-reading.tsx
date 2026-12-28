"use client";
import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import type { Performance } from "@/features/forecast/comparison-figures";
import { ForecastPanel } from "@/features/forecast/forecast-panel";
import { LastMailNotice } from "@/features/forecast/last-mail-notice";
import { Resource } from "@/ui/resource";

export function PlantForecast({
    resource,
    comparison,
    productionFromFiles = false,
    afterTotal,
    onToggleAsIssued,
}: {
    resource?: Loaded<Forecast>;
    comparison?: Loaded<Performance>;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    onToggleAsIssued?: () => void;
}) {
    const t = useTranslations("PlantWorkspace");
    const loading = t("loadingGeneration");
    return (
        <section className="panel">
            {resource ? (
                <Resource resource={resource} loading={loading}>
                    {(forecast) => (
                        <>
                            <LastMailNotice lastMail={forecast.last_mail} />
                            <ForecastPanel
                                forecast={forecast}
                                retrying={Boolean(resource.retryAfter)}
                                refreshing={resource.refreshing}
                                readFailed={Boolean(resource.error)}
                                productionFromFiles={productionFromFiles}
                                afterTotal={afterTotal}
                                comparison={comparison}
                                onToggleAsIssued={onToggleAsIssued}
                                onRefresh={resource.retry}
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
