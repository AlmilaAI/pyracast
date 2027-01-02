import {
    isErrorCostAvailable,
    isNeverApprovedPlant,
    latestPlant,
} from "@/features/plant/latest-plant";
import type { Plant, Site, Tenant } from "@/lib/api";
import { workspaceLabel } from "@/lib/identity";
import { plantSections, routes, type PlantSection } from "@/lib/routes";

export type QuickPlantSection = PlantSection | "comparison" | "error-cost";

export type QuickGroup = "plants" | "sections" | "workspaces" | "pages";

export type QuickItem = {
    id: string;
    group: QuickGroup;
    label: string;
    meta?: string;
    keywords: string;
    href: string;
};

const DIACRITICS = /\p{Diacritic}/gu;

function foldSearch(value: string): string {
    return value
        .toLocaleLowerCase("tr")
        .replaceAll("ı", "i")
        .normalize("NFKD")
        .replace(DIACRITICS, "")
        .trim();
}

function activeSiteIdFromPath(pathname: string): number | undefined {
    const match = /^\/app\/w\/\d+\/plants\/([1-9]\d*)(?:\/|$)/.exec(pathname);
    return match ? Number(match[1]) : undefined;
}

export function buildQuickItems({
    tenant,
    tenants,
    sites,
    activePlant,
    pathname,
    canManage,
    visit,
    labels,
}: {
    tenant?: Tenant;
    tenants: readonly Tenant[];
    sites: readonly Site[];
    activePlant?: { siteId: number; plant: Plant } | null;
    pathname: string;
    canManage: boolean;
    visit: boolean;
    labels: {
        workspaceFallback: string;
        overview: string;
        inbox: string;
        members: string;
        account: string;
        section: (section: QuickPlantSection) => string;
    };
}): QuickItem[] {
    const items: QuickItem[] = [];

    if (tenant) {
        for (const site of sites) {
            const name = site.plant?.name ?? site.name;
            const code = site.plant?.market_code?.code ?? undefined;
            items.push({
                id: `plant-${site.id}`,
                group: "plants",
                label: name,
                meta: code,
                keywords: `${name} ${site.name} ${code ?? ""}`,
                href: routes.plant(tenant.id, site.id, "forecast"),
            });
        }

        const currentSiteId = activeSiteIdFromPath(pathname);
        if (currentSiteId !== undefined) {
            for (const section of plantSections) {
                const label = labels.section(section);
                items.push({
                    id: `section-${section}`,
                    group: "sections",
                    label,
                    keywords: `${label} ${section}`,
                    href: routes.plant(tenant.id, currentSiteId, section),
                });
            }
            const activeSite = sites.find((site) => site.id === currentSiteId);
            const activeSitePlant =
                activeSite?.plant && activePlant?.siteId === currentSiteId
                    ? latestPlant(activeSite.plant, activePlant.plant)
                    : activeSite?.plant;
            if (
                activeSite &&
                activeSitePlant &&
                !isNeverApprovedPlant(activeSite.status, activeSitePlant)
            ) {
                const views: ("comparison" | "error-cost")[] =
                    isErrorCostAvailable(activeSite.timezone, activeSitePlant)
                        ? ["comparison", "error-cost"]
                        : ["comparison"];
                for (const view of views) {
                    const label = labels.section(view);
                    items.push({
                        id: `section-${view}`,
                        group: "sections",
                        label,
                        keywords: `${label} ${view}`,
                        href: routes.plant(
                            tenant.id,
                            currentSiteId,
                            "production",
                            { view },
                        ),
                    });
                }
            }
        }

        items.push({
            id: "page-overview",
            group: "pages",
            label: labels.overview,
            keywords: labels.overview,
            href: routes.portfolio(tenant.id),
        });
        items.push({
            id: "page-inbox",
            group: "pages",
            label: labels.inbox,
            keywords: labels.inbox,
            href: routes.inbox(tenant.id),
        });
        if (canManage) {
            items.push({
                id: "page-members",
                group: "pages",
                label: labels.members,
                keywords: labels.members,
                href: tenant.plant_links
                    ? routes.settings(tenant.id)
                    : routes.members(tenant.id),
            });
        }
    }

    if (!visit) {
        items.push({
            id: "page-account",
            group: "pages",
            label: labels.account,
            keywords: labels.account,
            href: routes.account(),
        });
    }

    for (const row of tenants) {
        if (row.id === tenant?.id) continue;
        const name = workspaceLabel(tenants, row, labels.workspaceFallback);
        items.push({
            id: `workspace-${row.id}`,
            group: "workspaces",
            label: name,
            keywords: `${name} ${row.name}`,
            href: routes.portfolio(row.id),
        });
    }

    return items;
}

export function filterQuickItems(
    items: readonly QuickItem[],
    query: string,
): QuickItem[] {
    const folded = foldSearch(query);
    if (!folded) return [...items];
    const terms = folded.split(/\s+/);
    return items.filter((item) => {
        const haystack = foldSearch(
            `${item.label} ${item.meta ?? ""} ${item.keywords}`,
        );
        return terms.every((term) => haystack.includes(term));
    });
}
