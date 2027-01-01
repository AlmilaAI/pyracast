"use client";
import { useTranslations } from "next-intl";
import { cadence, useApiQuery } from "@/lib/api/query";
import type { components } from "@/lib/schema";

export type UnreachableCard = components["schemas"]["UnreachableCardOutput"];

// Only administrators may read it.
export function useUnreachable(tenantId: number) {
    return useApiQuery(
        "/api/tenants/{tenant_id}/unreachable-addresses/",
        { path: { tenant_id: tenantId } },
        { poll: cadence.slow },
    );
}

export function useUnreachableTitle() {
    const t = useTranslations("UnreachableAddresses");
    return ({ kind, address }: UnreachableCard) =>
        t(kind === "domain" ? "domainTitle" : "title", { address });
}
