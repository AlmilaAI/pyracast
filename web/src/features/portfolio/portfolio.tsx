"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { Suspense, useEffect, useRef, useState } from "react";
import { cadence, useApiList, useRefresh } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { useSessionState } from "@/lib/session-client";
import { useKeptFiguresPreference } from "@/features/saved/saved-figures";
import { PlantIcon } from "./plant-icon";
import { matchesSearch, siteName } from "./portfolio-search";
import {
    clearDraft,
    readDraft,
    writeDraft,
    type DraftPolicy,
    type DraftScope,
    type StoredDraft,
} from "./registration-draft";

const PlantOnboarding = dynamic(() =>
    import("./plant-onboarding").then(
        (module) => module.PlantOnboarding,
        sectionUnavailable,
    ),
);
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
const SEARCH_THRESHOLD = 8;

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
        if (state === "paused_by_user" || state === "waiting_for_approval")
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
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const navigate = useNavigate();
    const refresh = useRefresh();
    const { tenant, tenantLabel } = useWorkspace();
    usePageTitle(`${t("plants")} · ${tenantLabel}`);
    const { manage: canManage, keep } = useWorkspaceCapabilities();
    const { session, supportVisit } = useSessionState();
    const keptPref = useKeptFiguresPreference();
    const [creating, setCreating] = useState(false);
    const [draftVersion, setDraftVersion] = useState(0);
    const [discardedDraft, setDiscardedDraft] = useState<StoredDraft | null>(
        null,
    );
    const [search, setSearch] = useState("");
    const [status, setStatus] = useState("all");
    const draftPolicy: DraftPolicy = {
        isPlatformAccount: Boolean(session?.user?.is_platform_account),
        keepAllowed: keep,
        deviceStorageOff: keptPref !== undefined && !keptPref.kept,
    };
    const draftScope: DraftScope | null = session?.user
        ? { userId: session.user.id, tenantId: tenant.id }
        : null;
    const savedDraft =
        canManage &&
        !creating &&
        draftScope &&
        session?.session_tag &&
        draftVersion >= 0
            ? readDraft(draftScope, {
                  sessionTag: session.session_tag,
                  policy: draftPolicy,
              })
            : null;
    const sites = useApiList(
        "/api/tenants/{tenant_id}/sites/",
        { path: { tenant_id: tenant.id } },
        { poll: cadence.live },
    );
    const rows = sites.data?.results ?? [];
    const offerCreate = canManage && !creating && !savedDraft && !!sites.data;
    const openRef = useRef(true);
    useEffect(() => {
        openRef.current = true;
        return () => {
            openRef.current = false;
        };
    }, []);
    const open = (site: number) => navigate(routes.plant(tenant.id, site));
    const showSearch = rows.length > SEARCH_THRESHOLD;
    const showStatusFilter = new Set(rows.map((site) => site.status)).size > 1;
    const activeSearch = showSearch ? search : "";
    const activeStatus = showStatusFilter ? status : "all";
    const filtered = rows.filter(
        (site) =>
            (activeStatus === "all" || site.status === activeStatus) &&
            matchesSearch(site, activeSearch, locale),
    );
    const narrowed = filtered.length !== rows.length;
    return (
        <>
            <div className="page-heading">
                <div>
                    {supportVisit && <p className="eyebrow">{tenant.name}</p>}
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
                        onClick={() => {
                            setDiscardedDraft(null);
                            setCreating(true);
                        }}
                    >
                        {t("addPlant")}
                    </button>
                )}
            </div>
            <DeletedNotice tenant={tenant.id} />
            {!creating && !savedDraft && discardedDraft && (
                <Notice>
                    <p>{onboarding("draftCleared")}</p>
                    <div className="button-group">
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                if (draftScope) {
                                    writeDraft(draftScope, discardedDraft, {
                                        policy: draftPolicy,
                                    });
                                }
                                setDiscardedDraft(null);
                                setDraftVersion((n) => n + 1);
                            }}
                        >
                            {onboarding("undo")}
                        </button>
                    </div>
                </Notice>
            )}
            {savedDraft && (
                <Notice>
                    <p>
                        {savedDraft.answers.name.trim()
                            ? onboarding("draftBannerNamed", {
                                  name: savedDraft.answers.name.trim(),
                              })
                            : onboarding("draftBannerUnnamed")}
                    </p>
                    <div className="button-group">
                        <button
                            type="button"
                            className="button"
                            onClick={() => {
                                setDiscardedDraft(null);
                                setCreating(true);
                            }}
                        >
                            {onboarding("continue")}
                        </button>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                setDiscardedDraft(savedDraft);
                                if (draftScope) clearDraft(draftScope);
                                setDraftVersion((n) => n + 1);
                            }}
                        >
                            {onboarding("discardDraft")}
                        </button>
                    </div>
                </Notice>
            )}
            {canManage && creating && (
                <Suspense fallback={null}>
                    <PlantOnboarding
                        tenant={tenant.id}
                        onCancel={() => {
                            setCreating(false);
                            setDraftVersion((n) => n + 1);
                        }}
                        onOpen={open}
                        onCreated={(site) =>
                            void (async () => {
                                await refresh.workspace(tenant.id);
                                if (openRef.current) open(site.id);
                            })()
                        }
                    />
                </Suspense>
            )}
            {(creating || Boolean(savedDraft)) && rows.length === 0 ? (
                <>
                    <RefreshFailed resource={sites} />
                    {canManage && (
                        <div className="portfolio-footer">
                            <button
                                className="text-button"
                                onClick={() =>
                                    navigate(routes.trash(tenant.id))
                                }
                            >
                                {t("recycleBin")}
                            </button>
                        </div>
                    )}
                </>
            ) : (
                <section className="panel" aria-label={t("plants")}>
                    {(showSearch || showStatusFilter) && (
                        <div className="portfolio-toolbar">
                            {showSearch && (
                                <Field
                                    label={t("searchPlants")}
                                    name="search"
                                    type="search"
                                    value={search}
                                    onChange={(event) =>
                                        setSearch(event.target.value)
                                    }
                                    placeholder={t("searchPlaceholder")}
                                />
                            )}
                            {showStatusFilter && (
                                <Select
                                    label={t("approvalStatus")}
                                    value={status}
                                    onChange={(event) =>
                                        setStatus(event.target.value)
                                    }
                                >
                                    <option value="all">
                                        {t("allStatuses")}
                                    </option>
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
                            )}
                        </div>
                    )}
                    <p className="fine" role="status">
                        {narrowed &&
                            t("shownOf", {
                                shown: filtered.length,
                                total: rows.length,
                            })}
                    </p>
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
                                            {site.status !== "approved" && (
                                                <StatusTag
                                                    group="RegionStatus"
                                                    value={site.status}
                                                />
                                            )}
                                        </div>
                                        <h2>{siteName(site)}</h2>
                                        {current && site.plant && (
                                            <p>
                                                {format.recordedQuantityScaled(
                                                    current.dc_capacity_mw,
                                                    site.plant.display_units
                                                        .dc_power,
                                                    site.plant.display_units
                                                        .scale,
                                                )}
                                            </p>
                                        )}
                                        {site.attention &&
                                            site.attention !==
                                                "setup_incomplete" && (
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
                                onClick={() =>
                                    navigate(routes.trash(tenant.id))
                                }
                            >
                                {t("recycleBin")}
                            </button>
                        </div>
                    )}
                    {tenant.support_changed_at && (
                        <p className="fine">
                            {t("supportChanged", {
                                time: format.deviceTime(
                                    tenant.support_changed_at,
                                ),
                            })}
                        </p>
                    )}
                </section>
            )}
        </>
    );
}
