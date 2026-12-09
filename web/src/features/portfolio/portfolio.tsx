"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState } from "react";
import { cadence, useApiList, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { PlantIcon } from "./plant-icon";
import { PlantOnboarding } from "./plant-onboarding";
import { matchesSearch, siteName } from "./portfolio-search";
import { Field, Select } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Empty, Notice, RefreshFailed } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useWorkspace } from "@/features/workspace/workspace-shell";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { DeletedNotice } from "@/features/trash/recent-deletion";

type ReminderSummary = components["schemas"]["ReminderSummaryOutput"];
type SiteStatus = components["schemas"]["RegionStatusEnum"];

const unsent = new Set(["failed", "skipped", "cancelled"]);

function ForecastEmailLine({
    reminder,
    status,
}: {
    reminder: ReminderSummary;
    status: SiteStatus;
}) {
    const t = useTranslations("Dashboard");
    const label = useLabel();
    const { state } = reminder;
    const last = reminder.last_delivery;
    // A slot recorded after a restore may have gone out from the older database.
    const outcome =
        last?.last_error === "restored" ? "uncertain" : last?.status;
    const text = (): string | null => {
        if (status === "rejected" || status === "suspended") return null;
        if (state === "paused_by_user") return t("forecastEmailOff");
        if (state === "waiting_for_approval" && status !== "pending")
            return null;
        if (state !== "sending")
            return t("forecastEmail", { state: label("ReminderState", state) });
        if (outcome === "uncertain")
            return t("forecastEmail", {
                state: label("NotificationDeliveryStatus", outcome),
            });
        return outcome && unsent.has(outcome)
            ? t("forecastEmail", {
                  state: label("NotificationDeliveryStatus", "failed"),
              })
            : null;
    };
    const line = text();
    return line && <p className="fine">{line}</p>;
}

export function Portfolio() {
    const t = useTranslations("Dashboard");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const navigate = useNavigate();
    const refresh = useRefresh();
    const { tenant } = useWorkspace();
    usePageTitle(`${t("plants")} · ${tenant.name}`);
    const { manage: canManage } = useWorkspaceCapabilities();
    const [creating, setCreating] = useState(false);
    const [search, setSearch] = useState("");
    const [status, setStatus] = useState("all");
    const sites = useApiList(
        "/api/tenants/{tenant_id}/sites/",
        { path: { tenant_id: tenant.id } },
        { poll: cadence.live },
    );
    const rows = sites.data?.results ?? [];
    const offerCreate = canManage && !creating && !!sites.data;
    const open = (site: number) => navigate(routes.plant(tenant.id, site));
    const filtered = rows.filter(
        (site) =>
            (status === "all" || site.status === status) &&
            matchesSearch(site, search, locale),
    );
    const narrowed = filtered.length !== rows.length;
    const attention = rows.filter((site) => site.attention).length;
    return (
        <>
            <div className="page-heading">
                <div>
                    <p className="eyebrow name">{tenant.name}</p>
                    <h1>
                        {t("plants")}{" "}
                        {sites.data && (
                            <span className="count" aria-hidden="true">
                                {format.recorded(rows.length)}
                            </span>
                        )}
                    </h1>
                </div>
                {offerCreate && rows.length > 0 && (
                    <button
                        className="button"
                        onClick={() => setCreating(true)}
                    >
                        {t("addPlant")}
                    </button>
                )}
            </div>
            <DeletedNotice tenant={tenant.id} />
            {canManage && creating && (
                <PlantOnboarding
                    tenant={tenant.id}
                    onCancel={() => setCreating(false)}
                    onOpen={open}
                    onCreated={(site) =>
                        void (async () => {
                            await refresh.workspace(tenant.id);
                            open(site.id);
                        })()
                    }
                />
            )}
            <section className="panel" aria-label={t("plants")}>
                {rows.length > 0 && (
                    <div className="portfolio-toolbar">
                        <Field
                            label={t("searchPlants")}
                            name="search"
                            type="search"
                            value={search}
                            onChange={(event) => setSearch(event.target.value)}
                            placeholder={t("searchPlaceholder")}
                        />
                        <Select
                            label={t("approvalStatus")}
                            value={status}
                            onChange={(event) => setStatus(event.target.value)}
                        >
                            <option value="all">{t("allStatuses")}</option>
                            {(
                                [
                                    "pending",
                                    "approved",
                                    "rejected",
                                    "suspended",
                                ] as const
                            ).map((value) => (
                                <option key={value} value={value}>
                                    {label("RegionStatus", value)}
                                </option>
                            ))}
                        </Select>
                    </div>
                )}
                <p className="fine" role="status">
                    {narrowed &&
                        t("shownOf", {
                            shown: filtered.length,
                            total: rows.length,
                        })}
                </p>
                {attention > 0 && (
                    <p className="fine">{t("needAttention", { attention })}</p>
                )}
                <RefreshFailed resource={sites} />
                {sites.error && !sites.data && (
                    <>
                        <Notice error>{sites.error}</Notice>
                        <button
                            className="button secondary"
                            onClick={sites.retry}
                        >
                            {t("retry")}
                        </button>
                    </>
                )}
                {sites.loading ? (
                    <p role="status">{t("loadingPlants")}</p>
                ) : !sites.data ? null : filtered.length ? (
                    <div className="region-grid">
                        {filtered.map((site) => {
                            const current = site.plant?.capacity.rows.find(
                                (row) => row.state === "current",
                            );
                            return (
                                <button
                                    className="region-card"
                                    key={site.id}
                                    onClick={() => open(site.id)}
                                >
                                    <div className="region-card-top">
                                        <span
                                            className="location-icon"
                                            aria-hidden="true"
                                        >
                                            <PlantIcon />
                                        </span>
                                        <StatusTag
                                            group="RegionStatus"
                                            value={site.status}
                                        />
                                    </div>
                                    <h2>{siteName(site)}</h2>
                                    {current && (
                                        <p>
                                            {format.recordedQuantity(
                                                current.dc_capacity_mw,
                                                "MWp",
                                            )}
                                        </p>
                                    )}
                                    {site.attention && (
                                        <p className="attention">
                                            {t("attentionReason", {
                                                reason: label(
                                                    "SiteAttention",
                                                    site.attention,
                                                ),
                                            })}
                                        </p>
                                    )}
                                    {site.reminder && (
                                        <ForecastEmailLine
                                            reminder={site.reminder}
                                            status={site.status}
                                        />
                                    )}
                                    <div className="region-card-bottom">
                                        <span>
                                            {site.plant ||
                                            site.edit_blocked_reason
                                                ? t("openPlant")
                                                : canManage
                                                  ? t("completeSetup")
                                                  : t("awaitingSetup")}
                                        </span>
                                        <PlantIcon arrow />
                                    </div>
                                </button>
                            );
                        })}
                    </div>
                ) : (
                    <>
                        {rows.length ? (
                            <Empty title={t("noMatches")}>
                                {t("differentSearch")}
                            </Empty>
                        ) : offerCreate ? (
                            <>
                                <Empty title={t("firstPlant")}>
                                    {t("addDetails")}
                                </Empty>
                                <div className="empty-action">
                                    <button
                                        className="button"
                                        onClick={() => setCreating(true)}
                                    >
                                        {t("addPlant")}
                                    </button>
                                </div>
                            </>
                        ) : (
                            !canManage && <Empty title={t("noPlants")} />
                        )}
                    </>
                )}
                {canManage && (
                    <div className="portfolio-footer">
                        <button
                            className="text-button"
                            onClick={() => navigate(routes.trash(tenant.id))}
                        >
                            {t("recycleBin")}
                        </button>
                    </div>
                )}
                {tenant.support_changed_at && (
                    <p className="fine">
                        {t("supportChanged", {
                            time: format.deviceTime(tenant.support_changed_at),
                        })}
                    </p>
                )}
            </section>
        </>
    );
}
