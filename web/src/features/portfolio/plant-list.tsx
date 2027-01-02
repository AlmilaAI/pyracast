import { useTranslations } from "next-intl";
import type { Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { questionLink } from "@/lib/outages";
import { routes } from "@/lib/routes";
import { inverterProblem, LinkLine } from "@/ui/plant-link";
import { AppLink } from "@/ui/app-link";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { siteName } from "./portfolio-search";
import type { TomorrowSnapshot } from "./tomorrow-state";
import { TomorrowLine } from "./tomorrow-line";
import "./plant-list.css";

const unsent = new Set(["failed", "skipped", "cancelled"]);

function useEmailProblem() {
    const t = useTranslations("Dashboard");
    const label = useLabel();
    return ({ reminder, status }: Site): string | null => {
        if (!reminder || status === "rejected" || status === "suspended")
            return null;
        const { state, last_delivery: last } = reminder;
        if (state === "paused_by_user" || state === "waiting_for_approval")
            return null;
        if (state !== "sending")
            return t("forecastEmail", { state: label("ReminderState", state) });
        if (!last || last.last_error === "provisional_forecast") return null;
        // A slot recorded after a restore may have gone out from the older database.
        const outcome =
            last.last_error === "restored" ? "uncertain" : last.status;
        if (outcome !== "uncertain" && !unsent.has(outcome)) return null;
        return t("forecastEmail", {
            state: label(
                "NotificationDeliveryStatus",
                outcome === "uncertain" ? outcome : "failed",
            ),
        });
    };
}

function useProblem() {
    const t = useTranslations("Dashboard");
    const label = useLabel();
    const canManage = useCanManageWorkspace();
    const emailProblem = useEmailProblem();
    return (site: Site): string | null => {
        if (
            site.attention === "suspended" ||
            site.attention === "forecasts_off"
        )
            return label("SiteAttention", site.attention);
        if (!site.plant && !site.edit_blocked_reason)
            return t(canManage ? "completeSetup" : "awaitingSetup");
        return emailProblem(site);
    };
}

function PlantQuestion({ tenant, site }: { tenant: number; site: Site }) {
    const t = useTranslations("Dashboard");
    const losses = useTranslations("OpenLosses");
    const question = site.open_question;
    if (!question) return null;
    const text = () => {
        if (question.kind === "candidate") return t("wasOutage");
        if (question.effect === "grid_limit") return t("gridLimitLifted");
        if (question.effect === "stations_out") return t("stationsBack");
        if (question.effect === "reduced_capacity") return t("panelsBack");
        return losses("resumedQuestion");
    };
    return (
        <AppLink
            className="plant-question"
            href={questionLink(tenant, site.id, question)}
        >
            {text()} <span className="sr-only">{siteName(site)}</span>
        </AppLink>
    );
}

function workingState(item: TomorrowSnapshot["plants"][number] | undefined) {
    const forecast = item?.read?.data;
    if (
        !item ||
        item.total.kind === "none" ||
        (forecast?.outage_scenario && item.dayTotalMwh === 0)
    )
        return null;
    return forecast?.assumed_state;
}

function TomorrowRetry({
    item,
    stalled,
}: {
    item: TomorrowSnapshot["plants"][number] | undefined;
    stalled: boolean;
}) {
    const common = useTranslations("Common");
    const read = item?.read;
    if (
        !read ||
        (!read.retrying && (item.kind !== "unreadable" || !read.retry))
    )
        return null;
    return (
        <button
            className="text-button"
            type="button"
            disabled={stalled || read.retrying || read.retryHeld}
            onClick={read.retry}
        >
            {common("retry")}
        </button>
    );
}

export function PlantList({
    tenant,
    sites,
    tomorrow,
    connected,
}: {
    tenant: number;
    sites: Site[];
    tomorrow: TomorrowSnapshot;
    connected: boolean;
}) {
    const t = useTranslations("Dashboard");
    const format = useFormat();
    const problemOf = useProblem();
    const rows = sites.map((site) => {
        const problem = problemOf(site);
        const href =
            inverterProblem(site.link) && !problem && !site.open_question
                ? routes.plant(tenant, site.id, "production", {
                      view: "inverters",
                  })
                : routes.plant(tenant, site.id);
        return { site, problem, href };
    });
    const needsAttention = ({ site, problem }: (typeof rows)[number]) =>
        problem !== null || site.status === "rejected";
    const remaining = rows.filter((row) => !needsAttention(row));
    const marked = ({ site }: (typeof rows)[number]) =>
        inverterProblem(site.link) ||
        site.link?.state === "silent" ||
        site.link?.state === "denied";
    const links = useTranslations("Connections");
    const ordered = [
        ...rows.filter(needsAttention),
        ...remaining.filter(marked),
        ...remaining.filter((row) => !marked(row)),
    ];
    return (
        <ul
            className="plant-list"
            onClickCapture={(event) => {
                // A fast recovery can move the next link under the second click on Retry.
                if (event.detail > 1) event.preventDefault();
            }}
        >
            {ordered.map(({ site, problem, href }) => {
                const current = site.plant?.capacity.rows.find(
                    (row) => row.state === "current",
                );
                const item = tomorrow.bySite.get(site.id);
                const read = item?.read;
                const state = workingState(item);
                const marks: string[] = [];
                if (state && !state.whole_plant && site.plant) {
                    if (
                        state.stations_in_service !== null &&
                        state.station_count !== null &&
                        state.stations_in_service < state.station_count
                    ) {
                        marks.push(
                            t("stationsInService", {
                                working: state.stations_in_service,
                                count: state.station_count,
                            }),
                        );
                    } else {
                        marks.push(
                            t("panelsInService", {
                                panels: format.panelPower(
                                    state.panels_mwp,
                                    site.plant.display_units,
                                ),
                            }),
                        );
                    }
                }
                return (
                    <li key={site.id} id={`tomorrow-${site.id}`} tabIndex={-1}>
                        <AppLink className="plant-row" href={href}>
                            <span className="plant-row-name">
                                <strong>{siteName(site)}</strong>{" "}
                                {current && site.plant && (
                                    <span className="fine">
                                        {format.plantSize(
                                            current.dc_capacity_mw,
                                        )}
                                    </span>
                                )}
                            </span>{" "}
                            {site.status !== "approved" && (
                                <StatusTag
                                    group="RegionStatus"
                                    value={site.status}
                                />
                            )}
                            <span
                                className="capacity-chevron"
                                aria-hidden="true"
                            />
                            {read && item && site.plant && (
                                <>
                                    {" "}
                                    <span className="plant-row-tomorrow">
                                        <TomorrowLine
                                            read={read}
                                            total={item.total}
                                            units={site.plant.display_units}
                                        />
                                    </span>
                                </>
                            )}
                            {item?.previous &&
                                read?.data?.freshness !== "stale" && (
                                    <>
                                        {" "}
                                        <span className="plant-row-marks">
                                            {t("tomorrowPrevious")}
                                        </span>
                                    </>
                                )}
                            {item?.kind === "none" && !read && (
                                <>
                                    {" "}
                                    <span className="plant-row-marks">
                                        {t("tomorrowNone")}
                                    </span>
                                </>
                            )}
                            {marks.length > 0 && (
                                <>
                                    {" "}
                                    <span className="plant-row-marks">
                                        {marks.join(" · ")}
                                    </span>
                                </>
                            )}
                            {problem && (
                                <>
                                    {" "}
                                    <span className="plant-row-problem">
                                        {problem}
                                    </span>
                                </>
                            )}
                            {site.link !== undefined && connected && (
                                <span className="plant-data-line">
                                    {site.link ? (
                                        <LinkLine link={site.link} />
                                    ) : (
                                        <span className="fine">
                                            {links("unlinked")}
                                        </span>
                                    )}
                                </span>
                            )}
                        </AppLink>
                        <TomorrowRetry item={item} stalled={tomorrow.stalled} />
                        <PlantQuestion tenant={tenant} site={site} />
                    </li>
                );
            })}
        </ul>
    );
}
