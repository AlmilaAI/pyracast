"use client";
import { useTranslations } from "next-intl";
import { cadence, useApiQuery } from "@/lib/api/query";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { Notice } from "@/ui/ui";

export function OwnPendingRequests({
    tenantId,
    plantId,
}: {
    tenantId: number;
    plantId: number;
}) {
    const t = useTranslations("ChangeRequests");
    const items = useApiQuery(
        "/api/tenants/{tenant_id}/change-requests/",
        {
            path: { tenant_id: tenantId },
            query: { scope: "pending", plant_id: plantId },
        },
        { poll: cadence.background },
    );
    const count = items.data?.count ?? 0;
    if (!count) return null;
    return (
        <Notice>
            <AppLink href={routes.inbox(tenantId)}>
                {t("pendingContext", { count })}
            </AppLink>
        </Notice>
    );
}
