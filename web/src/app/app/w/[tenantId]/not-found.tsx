"use client";

import { useTranslations } from "next-intl";
import { useWorkspace } from "@/features/workspace/workspace-shell";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";

export default function WorkspaceNotFound() {
    const t = useTranslations("Dashboard");
    const { tenant } = useWorkspace();
    return (
        <>
            <h1>{t("pageNotFound")}</h1>
            <AppLink className="button" href={routes.portfolio(tenant.id)}>
                {t("plants")}
            </AppLink>
        </>
    );
}
