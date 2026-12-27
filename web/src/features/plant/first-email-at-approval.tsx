"use client";
import { useTranslations } from "next-intl";
import type { RegionScope } from "@/lib/api";
import { useApiQuery } from "@/lib/api/query";

export const STARTS_WITH_APPROVAL = {
    creator: "startsWithApproval",
    administrator: "startsWithApprovalAdministrator",
} as const;

/** Nothing where the approval would switch the email on for nobody. */
export function FirstEmailAtApproval({ scope }: { scope: RegionScope }) {
    const t = useTranslations("Reminders");
    const { data } = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/reminders/",
        { path: scope },
    );
    const to = data?.first_email_to;
    return to ? ` ${t(STARTS_WITH_APPROVAL[to])}` : null;
}
