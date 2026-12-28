import { useTranslations } from "next-intl";
import { dayTotal } from "@/features/forecast/day-forecast";
import type { Site } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { questionLink } from "@/lib/outages";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import { siteName } from "./portfolio-search";
import type { TomorrowReads } from "./tomorrow";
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

export function PlantList({
    tenant,
    sites,
    tomorrow,
}: {
    tenant: number;
    sites: Site[];
    tomorrow: TomorrowReads;
}) {
    const t = useTranslations("Dashboard");
    const format = useFormat();
    const problemOf = useProblem();
    const rows = sites.map((site) => ({ site, problem: problemOf(site) }));
    const needsAttention = ({ site, problem }: (typeof rows)[number]) =>
        problem !== null || site.status === "rejected";
    const ordered = [
        ...rows.filter(needsAttention),
        ...rows.filter((row) => !needsAttention(row)),
    ];
    return (
        <ul className="plant-list">
            {ordered.map(({ site, problem }) => {
                const current = site.plant?.capacity.rows.find(
                    (row) => row.state === "current",
                );
                const read = tomorrow.get(site.id);
                const forecast = read?.data;
                const total = forecast ? dayTotal(forecast) : null;
                const standsStill =
                    Boolean(forecast?.outage_scenario) &&
                    total?.kind === "total" &&
                    total.energy === 0;
                const state =
                    total && total.kind !== "none" && !standsStill
                        ? forecast?.assumed_state
                        : null;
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
                    <li key={site.id}>
                        <AppLink
                            className="plant-row"
                            href={routes.plant(tenant, site.id)}
                        >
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
                            {read && site.plant && (
                                <>
                                    {" "}
                                    <span className="plant-row-tomorrow">
                                        <TomorrowLine
                                            read={read}
                                            units={site.plant.display_units}
                                        />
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
                        </AppLink>
                        <PlantQuestion tenant={tenant} site={site} />
                    </li>
                );
            })}
        </ul>
    );
}
