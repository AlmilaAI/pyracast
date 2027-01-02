import { useLocale, useTranslations } from "next-intl";
import type { Site } from "@/lib/api";
import { useOffline } from "@/lib/connection";
import { formatClock, formatDay, plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { AppLink } from "./app-link";
import { Notice } from "./ui";
import { useWorkspaceCapabilities } from "./workspace-access";

type Link = NonNullable<Site["link"]>;
const zone = "Europe/Istanbul";

export function inverterProblem(link: Site["link"]) {
    return !!(link?.idle || link?.missing || link?.unassigned);
}

export function hasDataProblem(site: Site) {
    return (
        inverterProblem(site.link) ||
        site.link?.state === "denied" ||
        site.link?.state === "silent" ||
        site.link?.state === "lost"
    );
}

export function useDataTime(timezone = zone) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const today = plantDay(timezone);
    const yesterday = plantDay(timezone, -1);
    return (last: string | null) => {
        const date = last && plantDay(timezone, 0, new Date(last));
        const clock = formatClock(last, timezone);
        return !date || date === today
            ? clock
            : date === yesterday
              ? t("yesterday", { time: clock })
              : `${formatDay(locale, date, "short")} ${clock}`;
    };
}

export function LinkLine({
    link,
    both = false,
}: {
    link: Link;
    both?: boolean;
}) {
    const t = useTranslations("Connections");
    const stamp = useDataTime();
    const offline = useOffline();
    const { state, last, idle, missing } = link;
    const time = stamp(last);
    if (inverterProblem(link) && !offline) {
        const line = (
            kind: "idleCount" | "missingCount" | "checkCount",
            count: number,
            at?: string | null,
        ) => (
            <span className="plant-row-problem">
                <span aria-hidden="true">▲ </span>
                {link.excess && t("beyondOutage") + " "}
                {t(kind, { count })}
                {at && ` · ${t("last", { time: stamp(at) })}`}
            </span>
        );
        return (
            <>
                {!!link.unassigned && line("checkCount", link.unassigned)}
                {!!missing && line("missingCount", missing, link.missing_last)}
                {!!idle &&
                    (!missing || both) &&
                    line("idleCount", idle, link.idle_last)}
            </>
        );
    }
    const marked = state === "silent" || state === "denied";
    return (
        <span className={marked ? "plant-row-problem" : "fine"}>
            {marked && <span aria-hidden="true">▲ </span>}
            {state === "latest" ? t("latest", { time }) : t(state)}
            {state !== "latest" && last && ` · ${t("last", { time })}`}
        </span>
    );
}

export function AccountWarnings({
    sites,
    tenant,
}: {
    sites: Site[];
    tenant: number;
}) {
    const t = useTranslations("Connections");
    const locale = useLocale();
    const { manage, keep } = useWorkspaceCapabilities();
    const accounts = Map.groupBy(
        sites.flatMap((s) => (s.link ? [s.link] : [])),
        (l) => l.account,
    );
    return Array.from(accounts, ([id, group]) => {
        const deadline = group[0]?.deadline ?? "";
        const lost = group.filter((l) => l.state === "lost").length;
        const denied = group.filter((l) => l.state === "denied").length;
        const broken = lost || (denied >= 2 ? denied : 0);
        if (!broken && (!deadline || deadline > plantDay(zone, 14)))
            return null;
        return (
            <Notice key={id} warning={!!broken}>
                <div className="button-group">
                    <strong>
                        {broken ? (
                            <>
                                <span aria-hidden="true">▲ </span>
                                {t(lost ? "lost" : "denied")}
                            </>
                        ) : (
                            t("ends", {
                                date: formatDay(locale, deadline),
                            })
                        )}
                    </strong>
                    {t("plants", { count: broken || group.length })}
                    {manage && keep && (
                        <AppLink href={routes.settings(tenant, id)}>
                            {t(broken ? "reconnect" : "extend")}
                        </AppLink>
                    )}
                </div>
            </Notice>
        );
    });
}

export function PlantDataNotice({
    region,
    onOutages,
    onInverters,
    tenant,
}: {
    region: Site;
    tenant: number;
    onOutages: boolean;
    onInverters: boolean;
}) {
    const { manage, write, keep } = useWorkspaceCapabilities();
    const t = useTranslations("Connections");
    const offline = useOffline();
    const workspace = useTranslations("PlantWorkspace");
    const link = region.link;
    const silent = link?.state === "silent";
    if (!link || !hasDataProblem(region) || (silent && region.open_question))
        return null;
    if (inverterProblem(link)) {
        if (offline) return null;
        const report =
            write && keep && region.plant?.current_configuration && !onOutages;
        return (
            <Notice warning>
                <div className="button-group">
                    <LinkLine link={link} both />
                    {!onInverters && (
                        <AppLink
                            href={routes.plant(
                                tenant,
                                region.id,
                                "production",
                                { view: "inverters" },
                            )}
                        >
                            {workspace("inverters")}
                        </AppLink>
                    )}
                </div>
                {report && (
                    <div className="button-group">
                        {t("prolonged")}
                        <AppLink
                            className="text-button inverter-report"
                            href={
                                routes.plant(tenant, region.id, "outages") +
                                "#inverters"
                            }
                        >
                            {t("outage")}
                        </AppLink>
                    </div>
                )}
            </Notice>
        );
    }
    return (
        <Notice warning>
            <div className="button-group">
                <LinkLine link={link} />
                {silent && t("stopped")}
                {manage && keep && (
                    <AppLink
                        href={
                            silent
                                ? routes.plant(tenant, region.id, "outages")
                                : routes.settings(tenant, link.account)
                        }
                    >
                        {t(silent ? "outage" : "reconnect")}
                    </AppLink>
                )}
                {manage && keep && (
                    <AppLink
                        href={
                            routes.settings(tenant, link.account) +
                            "&installer=" +
                            region.id
                        }
                    >
                        {t("installer")}
                    </AppLink>
                )}
            </div>
        </Notice>
    );
}

export function PlantDataCard({
    region,
    tenant,
}: {
    region: Site;
    tenant: number;
}) {
    const t = useTranslations("Connections");
    const link = region.link;
    const { keep } = useWorkspaceCapabilities();
    if (!keep || link === undefined) return null;
    return (
        <section className="panel">
            <h2>{t("link")}</h2>
            <div className="button-group">
                {link && (
                    <>
                        <strong>Huawei FusionSolar</strong>
                        <LinkLine link={link} />
                        <span className="fine">{t("unused")}</span>
                    </>
                )}
                <AppLink
                    className="button secondary"
                    href={routes.settings(tenant, link?.account ?? "new")}
                >
                    {t(link ? "manage" : "start")}
                </AppLink>
            </div>
        </section>
    );
}
