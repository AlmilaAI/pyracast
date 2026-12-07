"use client";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { useApiQuery } from "@/lib/api/query";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";

export function ProductionSourceDetails({ scope }: { scope: PlantScope }) {
    const t = useTranslations("ProductionHistory");
    const connection = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production-source/",
        { path: scope },
    );
    return (
        <div className="production-source">
            <Resource resource={connection} loading={t("loading_source")}>
                {(source) => (
                    <>
                        <p>
                            {source.connected
                                ? t("connected")
                                : t("not_connected")}
                        </p>
                        {!source.connected && <p>{t("source_disconnected")}</p>}
                        {source.update_failed && (
                            <Notice error>{t("update_failed")}</Notice>
                        )}
                    </>
                )}
            </Resource>
            <details>
                <summary>{t("source_details")}</summary>
                <p className="fine">{t("correction_policy")}</p>
            </details>
        </div>
    );
}
