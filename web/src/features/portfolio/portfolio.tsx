"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { Suspense, useEffect, useId, useRef, useState } from "react";
import { cadence, useApiList, useRefresh } from "@/lib/api/query";
import { takeChosenPlant } from "@/lib/chosen-plant";
import { useOffline } from "@/lib/connection";
import { useFormat } from "@/lib/format/use-format";
import { useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import { useSearchParams } from "next/navigation";
import { api } from "@/lib/api/client";
import { AppLink } from "@/ui/app-link";
import { routes, routeId } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { useSessionState } from "@/lib/session-client";
import { useKeptFiguresPreference } from "@/features/saved/saved-figures";
import { AccountWarnings, hasDataProblem } from "@/ui/plant-link";
import { PlantList } from "./plant-list";
import { PendingOutagesStrip } from "./pending-outages";
import { matchesSearch } from "./portfolio-search";
import { useTomorrow } from "./tomorrow";
import { UnreachableLine } from "./unreachable-line";

import "./portfolio-exports.css";
import {
    clearDraft,
    holdsDraft,
    readDraft,
    writeDraft,
    type DraftPolicy,
    type DraftScope,
    type StoredDraft,
} from "./registration-draft";

const TomorrowFile = dynamic(
    () =>
        import("./tomorrow-file").then(
            (module) => module.TomorrowFile,
            sectionUnavailable,
        ),
    // Without a fallback of its own the whole page would wait for this code.
    { loading: () => null },
);
const PlantOnboarding = dynamic(() =>
    import("./plant-onboarding").then(
        (module) => module.PlantOnboarding,
        sectionUnavailable,
    ),
);
const PortfolioExportPanel = dynamic(
    () =>
        import("./portfolio-export-panel").then(
            (module) => module.PortfolioExportPanel,
            sectionUnavailable,
        ),
    {
        loading: () => <SkeletonRows variant="outage-row" count={2} />,
    },
);
import { Field, Select } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { SkeletonRows } from "@/ui/skeleton";
import { Empty, Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    useWorkspace,
    useWorkspaceMembership,
} from "@/features/workspace/workspace-shell";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { DeletedNotice } from "@/features/trash/recent-deletion";

type SiteStatus = components["schemas"]["RegionStatusEnum"];
type Creation =
    { kind: "closed" } | { kind: "manual" } | { kind: "chosen"; eic: string };

const FILTER_THRESHOLD = 8;
const SITE_STATUSES: readonly SiteStatus[] = [
    "pending",
    "approved",
    "rejected",
    "suspended",
];

type Station = components["schemas"]["StationOutput"];

function AddFromStation({
    index,
    tenant,
    account,
    revision,
}: {
    tenant: number;
    account: number;
    revision: number;
    index: number;
}) {
    const t = useTranslations("Connections");
    const navigate = useNavigate();
    const refresh = useRefresh();
    const back = routes.settings(tenant, account);
    const [state, setState] = useState<
        | { kind: "loading" | "failed" }
        | { kind: "ready"; station: Station }
        | { kind: "saved"; name: string }
    >({ kind: "loading" });
    useEffect(() => {
        let current = true;
        void api
            .get("/api/tenants/{tenant_id}/links/", {
                path: { tenant_id: tenant },
                query: { account },
            })
            .then(
                (data) => {
                    if (!current) return;
                    const row = data.accounts.find(
                        (a) => a.id === account && a.revision === revision,
                    );
                    const station = row?.stations[index - 1];
                    setState(
                        station
                            ? { kind: "ready", station }
                            : { kind: "failed" },
                    );
                },
                () => {
                    if (current) setState({ kind: "failed" });
                },
            );
        return () => {
            current = false;
        };
    }, [account, tenant, revision, index]);
    return (
        <>
            <AppLink href={back}>← {t("links")}</AppLink>
            {state.kind !== "ready" && <h1>{t("add")}</h1>}
            {state.kind === "loading" && <progress />}
            {state.kind === "failed" && <Notice error>{t("error")}</Notice>}
            {state.kind === "saved" && (
                <Notice>{t("created", { name: state.name })}</Notice>
            )}
            {state.kind === "ready" && (
                <PlantOnboarding
                    tenant={tenant}
                    station={state.station}
                    onOpen={(site) => navigate(routes.plant(tenant, site))}
                    onCancel={() => navigate(back, "replace")}
                    onCreated={(site) => {
                        setState({ kind: "saved", name: site.name });
                        void refresh.workspace(tenant);
                    }}
                />
            )}
        </>
    );
}

export function Portfolio() {
    const { tenant } = useWorkspace();
    const search = useSearchParams();
    const { write } = useWorkspaceCapabilities();
    const account = routeId(search.get("connection") ?? undefined);
    const revision = routeId(search.get("revision") ?? undefined);
    const index = routeId(search.get("station") ?? undefined);
    if (tenant.plant_links && write && account && revision && index)
        return (
            <AddFromStation
                key={`${tenant.id}-${account}-${revision}-${index}`}
                index={index}
                tenant={tenant.id}
                account={account}
                revision={revision}
            />
        );
    return <Plants />;
}

function Plants() {
    const t = useTranslations("Dashboard");
    const exportsT = useTranslations("PortfolioExports");
    const onboarding = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const navigate = useNavigate();
    const refresh = useRefresh();
    const { tenant, tenantLabel, user } = useWorkspace();
    const membership = useWorkspaceMembership();
    usePageTitle(`${t("plants")} · ${tenantLabel}`);
    const {
        manage: canManage,
        write: canAdd,
        keep,
    } = useWorkspaceCapabilities();
    const { session } = useSessionState();
    const keptPref = useKeptFiguresPreference();
    const [creation, setCreation] = useState<Creation>({ kind: "closed" });
    const [exportsOpen, setExportsOpen] = useState(false);
    const [exportsBusy, setExportsBusy] = useState(false);
    const exportsPanelId = useId();
    const creating = creation.kind !== "closed";
    useEffect(() => {
        const frame = requestAnimationFrame(() => {
            const eic = takeChosenPlant();
            if (canAdd && eic) {
                setCreation((current) =>
                    current.kind === "closed"
                        ? { kind: "chosen", eic }
                        : current,
                );
            }
        });
        return () => cancelAnimationFrame(frame);
    }, [canAdd]);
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
    // Plants whose figures for tomorrow are still on their way are read on the quicker beat.
    const [awaited, setAwaited] = useState(false);
    const sites = useApiList(
        "/api/tenants/{tenant_id}/sites/",
        { path: { tenant_id: tenant.id } },
        { poll: awaited ? cadence.live : cadence.background },
    );
    const rows = sites.data?.results ?? [];
    const offline = useOffline();
    const tomorrow = useTomorrow(
        tenant.id,
        rows,
        sites.updatedAt,
        locale,
        offline || Boolean(sites.error),
    );
    const awaiting = tomorrow.waiting;
    if (awaiting !== awaited) setAwaited(awaiting);
    const offerCreate = canManage && !creating && !savedDraft && !!sites.data;
    const openRef = useRef(true);
    useEffect(() => {
        openRef.current = true;
        return () => {
            openRef.current = false;
        };
    }, []);
    const open = (site: number) => navigate(routes.plant(tenant.id, site));
    const presentStatuses = SITE_STATUSES.filter((value) =>
        rows.some((site) => site.status === value),
    );
    const links = useTranslations("Connections");
    const connected = rows.some((s) => s.link);
    const unlinked = connected ? rows.filter((s) => s.link === null).length : 0;
    const problems = rows.filter(hasDataProblem).length;
    const showSearch = rows.length >= FILTER_THRESHOLD;
    const showStatusFilter =
        showSearch &&
        (presentStatuses.length > 1 || problems > 0 || unlinked > 0);
    const activeSearch = showSearch ? search : "";
    const activeStatus =
        showStatusFilter &&
        (status === "all" ||
            (status === "unlinked" && unlinked > 0) ||
            (status === "problem" && problems > 0) ||
            presentStatuses.includes(status as SiteStatus))
            ? status
            : "all";
    const filtered = rows.filter(
        (site) =>
            (activeStatus === "all" ||
                (activeStatus === "problem" && hasDataProblem(site)) ||
                (activeStatus === "unlinked" && site.link === null) ||
                site.status === activeStatus) &&
            matchesSearch(site, activeSearch, locale),
    );
    const deletedPlants = canManage && !creating && (
        <div className="portfolio-footer">
            <button
                className="text-button"
                onClick={() => navigate(routes.trash(tenant.id))}
            >
                {t("recycleBin")}
            </button>
        </div>
    );
    const narrowed = filtered.length !== rows.length;
    const approvedPlantCount = rows.filter(
        (site) => site.plant !== null && site.status === "approved",
    ).length;
    const tokenAccess =
        membership?.role === "admin"
            ? "manage"
            : !membership
              ? "unavailable"
              : "admin_only";
    return (
        <>
            <div className="page-heading">
                <div>
                    <h1>
                        {t("plants")}{" "}
                        {sites.data && rows.length > 0 && (
                            <span className="count" aria-hidden="true">
                                {format.recorded(rows.length)}
                            </span>
                        )}
                    </h1>
                </div>
                <div className="button-group">
                    {offerCreate && rows.length > 0 && (
                        <button
                            className="button"
                            disabled={exportsBusy}
                            onClick={() => {
                                if (exportsBusy) return;
                                setDiscardedDraft(null);
                                setCreation({ kind: "manual" });
                            }}
                        >
                            {t("addPlant")}
                        </button>
                    )}
                    {!creating && (
                        <button
                            type="button"
                            className="button secondary"
                            data-portfolio-exports-toggle=""
                            aria-expanded={exportsOpen}
                            aria-controls={exportsPanelId}
                            disabled={exportsBusy}
                            onClick={() => {
                                if (!exportsBusy)
                                    setExportsOpen((open) => !open);
                            }}
                        >
                            {exportsT("toggle")}
                        </button>
                    )}
                </div>
            </div>
            {canManage && <UnreachableLine tenantId={tenant.id} />}
            <PendingOutagesStrip key={tenant.id} tenantId={tenant.id} />
            {!creating && exportsOpen && (
                <section
                    id={exportsPanelId}
                    className="panel pe-panel"
                    aria-label={exportsT("heading")}
                >
                    <PortfolioExportPanel
                        key={tenant.id}
                        tenantId={tenant.id}
                        approvedPlantCount={approvedPlantCount}
                        sitesLoaded={Boolean(sites.data)}
                        tokenAccess={tokenAccess}
                        userEmail={user.email ?? ""}
                        onBusyChange={setExportsBusy}
                    />
                </section>
            )}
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
                            disabled={exportsBusy}
                            onClick={() => {
                                if (exportsBusy) return;
                                setDiscardedDraft(null);
                                setCreation({ kind: "manual" });
                            }}
                        >
                            {onboarding("continue")}
                        </button>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                setDiscardedDraft(savedDraft);
                                if (
                                    draftScope &&
                                    holdsDraft(draftScope, savedDraft)
                                )
                                    clearDraft(draftScope);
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
                        chosenEic={
                            creation.kind === "chosen"
                                ? creation.eic
                                : undefined
                        }
                        onCancel={() => {
                            setCreation({ kind: "closed" });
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
                    {deletedPlants}
                </>
            ) : (
                <section className="panel" aria-label={t("plants")}>
                    {connected && (
                        <AccountWarnings sites={rows} tenant={tenant.id} />
                    )}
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
                                    value={activeStatus}
                                    onChange={(event) =>
                                        setStatus(event.target.value)
                                    }
                                >
                                    <option value="all">
                                        {t("allStatuses")}
                                    </option>
                                    {problems > 0 && (
                                        <option value="problem">
                                            {links("problems")} ({problems})
                                        </option>
                                    )}
                                    {unlinked > 0 && (
                                        <option value="unlinked">
                                            {links("unlinked")} ({unlinked})
                                        </option>
                                    )}
                                    {presentStatuses.map((value) => (
                                        <option key={value} value={value}>
                                            {label("RegionStatus", value)}
                                        </option>
                                    ))}
                                </Select>
                            )}
                        </div>
                    )}
                    <TomorrowFile
                        tenant={tenant}
                        tomorrow={tomorrow}
                        reveal={(id) => {
                            setSearch("");
                            setStatus("all");
                            requestAnimationFrame(() => {
                                const row = document.getElementById(
                                    `tomorrow-${id}`,
                                );
                                row?.focus();
                                row?.scrollIntoView({ block: "center" });
                            });
                        }}
                    />
                    <p className="fine" role="status">
                        {narrowed &&
                            t("shownOf", {
                                shown: filtered.length,
                                total: rows.length,
                            })}
                    </p>
                    <RefreshFailed resource={sites} />
                    {sites.error && !sites.data && (
                        <ReadFailed resource={sites} />
                    )}
                    {sites.loading ? (
                        <p role="status">{t("loadingPlants")}</p>
                    ) : !sites.data ? null : filtered.length ? (
                        <PlantList
                            tenant={tenant.id}
                            sites={filtered}
                            connected={connected}
                            tomorrow={tomorrow}
                        />
                    ) : (
                        <>
                            {rows.length ? (
                                <Empty title={t("noMatches")}>
                                    {t("differentSearch")}
                                </Empty>
                            ) : offerCreate ? (
                                <Empty
                                    title={t("firstPlant")}
                                    action={
                                        <button
                                            className="button"
                                            disabled={exportsBusy}
                                            onClick={() => {
                                                if (!exportsBusy)
                                                    setCreation({
                                                        kind: "manual",
                                                    });
                                            }}
                                        >
                                            {t("addPlant")}
                                        </button>
                                    }
                                >
                                    {t("addDetails")}
                                </Empty>
                            ) : (
                                !canManage && <Empty title={t("noPlants")} />
                            )}
                        </>
                    )}
                    {deletedPlants}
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
