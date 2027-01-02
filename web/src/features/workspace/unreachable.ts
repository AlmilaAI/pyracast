"use client";
import { useTranslations } from "next-intl";
import { createElement } from "react";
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
        t.rich(kind === "domain" ? "domainTitle" : "title", {
            address,
            // A narrow heading breaks no line inside "e-posta".
            word: (text) => createElement("span", { className: "whole" }, text),
        });
}
