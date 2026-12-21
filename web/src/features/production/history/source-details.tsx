"use client";
import { useTranslations } from "next-intl";
import type { PlantScope } from "@/lib/api";
import { useApiQuery } from "@/lib/api/query";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";

export function ProductionSourceDetails({ scope }: { scope: PlantScope }) {
    const t = useTranslations("ProductionHistory");
    const connection = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production-source/",
        { path: scope },
    );
    const failed = Boolean(connection.data?.update_failed);
    if (!failed && !connection.error) return null;
    return (
        <div className="production-source">
            {connection.data === undefined ? (
                <ReadFailed resource={connection} />
            ) : (
                <>
                    <RefreshFailed resource={connection} />
                    {failed && (
                        <Notice error>{t("epias_update_failed")}</Notice>
                    )}
                </>
            )}
        </div>
    );
}
