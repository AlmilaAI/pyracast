"use client";
import { notifyManager, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { usePathname, useSearchParams } from "next/navigation";
import {
    Suspense,
    useCallback,
    useEffect,
    useSyncExternalStore,
    type ReactNode,
} from "react";
import { keys } from "@/lib/api/keys";
import { cadence, useApiList, useOwner, useRefresh } from "@/lib/api/query";
import { useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import { plantAddress, plantSectionOf, routes } from "@/lib/routes";
import { PlantWorkspace, prepareSection } from "./plant-workspace";
import { ReviewNotice } from "./review-notice";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { useWorkspace } from "@/features/workspace/workspace-shell";

const PlantOnboarding = dynamic(() =>
    import("@/features/portfolio/plant-onboarding").then(
        (module) => module.PlantOnboarding,
        sectionUnavailable,
    ),
);

export function PlantSite({
    siteId,
    credits,
    children,
}: {
    siteId: number;
    credits: ReactNode;
    children: ReactNode;
}) {
    const t = useTranslations("RegionWorkspace");
    const navigate = useNavigate();
    const refresh = useRefresh();
    const canManage = useCanManageWorkspace();
    const label = useLabel();
    const { tenant } = useWorkspace();
    const section = plantSectionOf(usePathname());
    useEffect(() => prepareSection(section), [section]);
    const searchParams = useSearchParams();
    const address = plantAddress(section, searchParams);
    const approvalLanding =
        section === "forecast" && searchParams.get("from") === "approval";
    const client = useQueryClient();
    const owner = useOwner();
    const sites = useApiList(
        "/api/tenants/{tenant_id}/sites/",
        { path: { tenant_id: tenant.id } },
        { poll: cadence.background },
    );
    const subscribeSitesUpdates = useCallback(
        (onStoreChange: () => void) => {
            const sitesKey = keys.request(
                owner,
                "/api/tenants/{tenant_id}/sites/",
                { path: { tenant_id: tenant.id } },
            );
            const notify = notifyManager.batchCalls(onStoreChange);
            return client.getQueryCache().subscribe((event) => {
                if (
                    event.type === "updated" &&
                    event.action.type === "success" &&
                    event.query ===
                        client
                            .getQueryCache()
                            .find({ queryKey: sitesKey, exact: true })
                )
                    notify();
            });
        },
        [client, owner, tenant.id],
    );
    const readSitesUpdates = () =>
        client.getQueryState(
            keys.request(owner, "/api/tenants/{tenant_id}/sites/", {
                path: { tenant_id: tenant.id },
            }),
        )?.dataUpdateCount ?? 0;
    const sitesUpdates = useSyncExternalStore(
        subscribeSitesUpdates,
        readSitesUpdates,
        () => 0,
    );
    const site = sites.data?.results.find((row) => row.id === siteId);
    const back = () => navigate(routes.portfolio(tenant.id));
    if (site?.plant)
        return (
            <>
                <RefreshFailed resource={sites} />
                <PlantWorkspace
                    key={site.plant.id}
                    plant={site.plant}
                    sitesUpdates={sitesUpdates}
                    scope={{
                        tenant_id: tenant.id,
                        region_id: site.id,
                        plant_id: site.plant.id,
                    }}
                    region={site}
                    timezone={site.timezone}
                    section={section}
                    address={address}
                    approvalLanding={approvalLanding}
                />
                {children}
                {section !== "settings" && credits}
            </>
        );
    return (
        <>
            <button className="back-button" onClick={back}>
                {t("allPlants")}
            </button>
            <RefreshFailed resource={sites} />
            {sites.loading ? (
                <p role="status">{t("loadingPlant")}</p>
            ) : !sites.data ? (
                <ReadFailed resource={sites} />
            ) : !site ? (
                <Notice>{t("siteUnavailable")}</Notice>
            ) : canManage && site.edit_blocked_reason ? (
                <Notice>
                    {label("PlantEditBlock", site.edit_blocked_reason)}
                </Notice>
            ) : canManage ? (
                <Suspense fallback={null}>
                    <PlantOnboarding
                        existing={site}
                        tenant={tenant.id}
                        onCancel={back}
                        onCreated={() => void refresh.workspace(tenant.id)}
                        onOpen={(id) => navigate(routes.plant(tenant.id, id))}
                    />
                </Suspense>
            ) : site.status === "rejected" || site.status === "suspended" ? (
                <ReviewNotice
                    region={site}
                    scope={{ tenant_id: tenant.id, region_id: site.id }}
                />
            ) : (
                <Notice>{t("plantUnavailable")}</Notice>
            )}
            {children}
        </>
    );
}
