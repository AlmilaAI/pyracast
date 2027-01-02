"use client";
import { partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import {
    createContext,
    Suspense,
    useContext,
    useEffect,
    useId,
    useRef,
    useState,
    useTransition,
    type Dispatch,
    type ReactNode,
    type SetStateAction,
} from "react";
import type { Plant, Tenant } from "@/lib/api";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { workspaceLabel } from "@/lib/identity";
import { useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import { keys } from "@/lib/api/keys";
import {
    answerSentAt,
    cadence,
    prefetchList,
    QueryOwner,
    useApiList,
    useRefresh,
} from "@/lib/api/query";
import { isLanguage } from "@/i18n/language";
import { publicPagePath } from "@/lib/public-paths";
import { routes, screenOf, type Screen } from "@/lib/routes";
import {
    confirmAnswer,
    signOut,
    useSessionClock,
    useSessionState,
    type SessionUser,
} from "@/lib/session-client";
import { Brand } from "@/ui/brand";
import { AppLink } from "@/ui/app-link";
import { LanguageUnavailableNotice } from "@/ui/language-select";
import { Empty, Notice, RefreshFailed } from "@/ui/ui";
import { capabilities, WorkspaceCapabilities } from "@/ui/workspace-access";
import {
    useSavedFigures,
    useShownWorkspace,
} from "@/features/saved/saved-figures";
import { LaunchCard } from "@/features/session/app-root";
import { ReleaseNotice } from "@/features/session/release-notice";
import { ReplaceDocument } from "@/features/session/replace-document";
import { RecentDeletionProvider } from "@/features/trash/recent-deletion";
import { TermsNotice } from "./terms-notice";
import { chooseWorkspace, rememberWorkspace } from "./workspace-choice";
import type { PaginatedTenantList } from "./workspace-opening";
import "./workspace-interact.css";

const NewWorkspaceDialog = dynamic(
    () =>
        import("./new-workspace-dialog").then(
            (module) => module.NewWorkspaceDialog,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const SupportWorkspace = dynamic(() =>
    import("./support-workspace").then(
        (module) => module.SupportWorkspace,
        sectionUnavailable,
    ),
);

const WorkspaceQuickSwitcher = dynamic(
    () =>
        import("./quick-switcher").then(
            (module) => module.WorkspaceQuickSwitcher,
            sectionUnavailable,
        ),
    { loading: () => null },
);

type ActivePlant = { siteId: number; plant: Plant };

type Matches = {
    tenant: number;
    account: number;
    revision: number;
    choices: Map<string, number>;
};
const Workspace = createContext<{
    matches?: Matches;
    saveMatches: (value: Matches) => void;
    workspace?: { tenant: Tenant; tenantLabel: string };
    member?: Tenant;
    user: SessionUser;
    navigating: boolean;
    setActivePlant: Dispatch<SetStateAction<ActivePlant | null>>;
} | null>(null);

function useWorkspaceContext() {
    const value = useContext(Workspace);
    if (!value) throw new Error("A workspace screen needs the shell.");
    return value;
}

export function useWorkspace() {
    const { workspace, user, setActivePlant } = useWorkspaceContext();
    if (!workspace) throw new Error("A workspace screen needs a workspace.");
    return {
        tenant: workspace.tenant,
        tenantLabel: workspace.tenantLabel,
        user,
        setActivePlant,
    };
}

export function useStationMatches() {
    const { matches, saveMatches } = useWorkspaceContext();
    return { matches, saveMatches };
}

export function useOptionalWorkspace() {
    return useWorkspaceContext().workspace?.tenant;
}

export function useWorkspaceMembership() {
    return useWorkspaceContext().member;
}

export function useNavigating() {
    return useWorkspaceContext().navigating;
}

const NEW_WORKSPACE = "new";

function switchTarget(screen: Screen, tenant: Tenant) {
    if (screen === "settings" && tenant.plant_links && tenant.role === "admin")
        return routes.settings(tenant.id);
    if (screen === "inbox") return routes.inbox(tenant.id);
    if (tenant.role === "admin" && (screen === "members" || screen === "trash"))
        return routes[screen](tenant.id);
    return routes.portfolio(tenant.id);
}

export function WorkspaceShell({
    tenantId,
    workspaceIndex = false,
    children,
}: {
    tenantId?: number;
    workspaceIndex?: boolean;
    children: ReactNode;
}) {
    const { session, supportVisit } = useSessionState();
    const user = session?.user;
    if (supportVisit && user) {
        const visitEditing =
            session?.support?.visit_id === supportVisit.visit_id &&
            session.support.editing;
        return (
            <Suspense fallback={<LaunchCard />}>
                <SupportWorkspace visit={supportVisit}>
                    <Shell
                        tenantId={supportVisit.tenant_id}
                        visit
                        visitEditing={visitEditing}
                    >
                        {children}
                    </Shell>
                </SupportWorkspace>
            </Suspense>
        );
    }
    if (
        user?.is_platform_account &&
        (workspaceIndex || tenantId !== undefined)
    ) {
        if (!user.can_admin) return <PlatformWorkspaceRecovery />;
        if (tenantId === undefined) return <ReplaceDocument href="/admin/" />;
        return <PlatformWorkspaceRecovery tenantId={tenantId} />;
    }
    return <Shell tenantId={tenantId}>{children}</Shell>;
}

function PlatformWorkspaceRecovery({ tenantId }: { tenantId?: number }) {
    const t = useTranslations("Dashboard");
    return (
        <main id="main" tabIndex={-1}>
            <h1>
                {tenantId === undefined
                    ? t("platformWorkspaceUnavailable")
                    : t("openWorkspaceFromConsole")}
            </h1>
            {tenantId === undefined ? (
                <AppLink className="button" href={routes.account()}>
                    {t("account")}
                </AppLink>
            ) : (
                <a className="button" href={routes.consoleWorkspace(tenantId)}>
                    {t("openConsole")}
                </a>
            )}
        </main>
    );
}

// What this device keeps of a member's workspace: the saved figures and the last workspace shown.
function DeviceWorkspace({
    tenant,
    chosen,
}: {
    tenant?: number;
    chosen: boolean;
}) {
    const { session } = useSessionState();
    const client = useQueryClient();
    useSavedFigures(client, session, !chosen || tenant !== undefined);
    useEffect(() => {
        if (chosen && tenant !== undefined) rememberWorkspace(tenant);
    }, [chosen, tenant]);
    useShownWorkspace(tenant);
    return null;
}

function Shell({
    tenantId,
    visit = false,
    visitEditing = false,
    children,
}: {
    tenantId?: number;
    visit?: boolean;
    visitEditing?: boolean;
    children: ReactNode;
}) {
    const t = useTranslations("Dashboard");
    const errors = useTranslations("Errors");
    const locale = useLocale();
    const language = isLanguage(locale) ? locale : "en";
    const navigate = useNavigate();
    const screen = screenOf(usePathname());
    const { session, changed } = useSessionState();
    const user = session?.user;
    if (!user) throw new Error("The workspace shell needs a signed-in user.");
    const tenants = useApiList(
        "/api/tenants/",
        {},
        { poll: cadence.background },
    );
    const owner = useContext(QueryOwner);
    const client = useQueryClient();
    useEffect(() => {
        if (owner === undefined) return;
        const list = keys.path(owner, "/api/tenants/");
        return client.getQueryCache().subscribe((event) => {
            const sentAt = answerSentAt(event);
            if (
                sentAt !== undefined &&
                partialMatchKey(event.query.queryKey, list)
            )
                confirmAnswer(sentAt);
        });
    }, [client, owner]);
    const showsPlants = screen === "portfolio" || screen === "plant";
    // The address already names the workspace, so its plants need not wait for the workspace list.
    useEffect(() => {
        if (owner === undefined || tenantId === undefined || !showsPlants)
            return;
        prefetchList(client, owner, "/api/tenants/{tenant_id}/sites/", {
            path: { tenant_id: tenantId },
        });
    }, [client, owner, tenantId, showsPlants]);
    const rows = tenants.data?.results ?? [];
    const tenant =
        tenantId === undefined
            ? chooseWorkspace(rows)
            : rows.find((row) => row.id === tenantId);
    const workspace = tenant
        ? { tenant, tenantLabel: workspaceLabel(rows, tenant, t("workspace")) }
        : undefined;
    const refresh = useRefresh();
    const [creatingWorkspace, setCreatingWorkspace] = useState(false);
    const [switcherOpen, setSwitcherOpen] = useState(false);
    const [matches, saveMatches] = useState<Matches>();
    const [activePlant, setActivePlant] = useState<ActivePlant | null>(null);
    const switcherOpenerRef = useRef<HTMLElement | null>(null);
    useEffect(() => {
        const onKeyDown = (event: KeyboardEvent) => {
            if (
                !(event.metaKey || event.ctrlKey) ||
                event.altKey ||
                event.key.toLowerCase() !== "k"
            )
                return;
            if (document.querySelector("dialog[open]")) return;
            event.preventDefault();
            switcherOpenerRef.current =
                document.activeElement instanceof HTMLElement
                    ? document.activeElement
                    : null;
            setSwitcherOpen(true);
        };
        window.addEventListener("keydown", onKeyDown);
        return () => window.removeEventListener("keydown", onKeyDown);
    }, []);
    const canManage = tenant?.role === "admin";
    const pendingCount = canManage ? (tenant?.pending_review_count ?? 0) : 0;
    const unreadCount = tenant?.unread_outcome_count ?? 0;
    const inboxCount = pendingCount + unreadCount;
    const inboxDescriptionId = useId();
    const inboxDescription = [
        unreadCount > 0 && t("inboxUnread", { count: unreadCount }),
        pendingCount > 0 && t("inboxPending", { count: pendingCount }),
    ]
        .filter(Boolean)
        .join(", ");
    const [navigating, startNavigation] = useTransition();
    const go = (target: string) =>
        startNavigation(() => {
            navigate(target);
        });
    const handleWorkspaceCreated = (
        created: Tenant,
        merged: PaginatedTenantList,
    ) => {
        tenants.replace(merged);
        void refresh.tenants();
        rememberWorkspace(created.id);
        if (created.id === tenantId) setCreatingWorkspace(false);
        go(routes.portfolio(created.id));
    };
    const handleOpenExistingWorkspace = (id: number) => {
        rememberWorkspace(id);
        if (id === tenantId) setCreatingWorkspace(false);
        go(routes.portfolio(id));
    };
    const entry = (active: boolean) => ({
        className: active ? "active" : "",
        "aria-current": active ? ("page" as const) : undefined,
    });
    const settingsButton = tenant && canManage && (
        <button
            {...entry(screen === "members" || screen === "settings")}
            onClick={() =>
                go(
                    tenant.plant_links
                        ? routes.settings(tenant.id)
                        : routes.members(tenant.id),
                )
            }
        >
            {t(tenant.plant_links ? "settings" : "members")}
        </button>
    );
    return (
        <div className="shell">
            <a
                className="skip-link"
                href="#main"
                onClick={(event) => {
                    event.preventDefault();
                    document.getElementById("main")?.focus();
                }}
            >
                {t("skipContent")}
            </a>
            {!visit && (
                <DeviceWorkspace
                    tenant={tenant?.id}
                    chosen={tenantId !== undefined}
                />
            )}
            <aside className="sidebar">
                <div className="sidebar-brand">
                    <Brand surface="dark" />
                </div>
                {!user.is_platform_account && (
                    <>
                        <div className="workspace-label">{t("workspace")}</div>
                        <div className="workspace-switcher">
                            <label className="tenant-select">
                                <span className="sr-only">
                                    {t("workspace")}
                                </span>
                                <select
                                    value={tenant?.id ?? ""}
                                    disabled={navigating}
                                    onChange={(event) => {
                                        if (
                                            event.target.value === NEW_WORKSPACE
                                        ) {
                                            setCreatingWorkspace(true);
                                            return;
                                        }
                                        const next = rows.find(
                                            (row) =>
                                                row.id ===
                                                Number(event.target.value),
                                        );
                                        if (next)
                                            go(switchTarget(screen, next));
                                    }}
                                >
                                    {!tenant && (
                                        <option value="">
                                            {t("noWorkspaces")}
                                        </option>
                                    )}
                                    {rows.map((row) => (
                                        <option key={row.id} value={row.id}>
                                            {workspaceLabel(
                                                rows,
                                                row,
                                                t("workspace"),
                                            )}
                                        </option>
                                    ))}
                                    <option value={NEW_WORKSPACE}>
                                        {t("newWorkspaceOption")}
                                    </option>
                                </select>
                            </label>
                        </div>
                    </>
                )}
                <button
                    type="button"
                    className="pyra-cmd-trigger"
                    title={t("quickSwitch")}
                    aria-keyshortcuts="Control+K Meta+K"
                    onClick={(event) => {
                        switcherOpenerRef.current = event.currentTarget;
                        setSwitcherOpen(true);
                    }}
                >
                    <span className="pyra-cmd-trigger-main">
                        <svg
                            className="pyra-cmd-icon"
                            width="18"
                            height="18"
                            viewBox="0 0 20 20"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                            aria-hidden="true"
                        >
                            <circle cx="9" cy="9" r="5.5" />
                            <path d="M13.5 13.5 17 17" />
                        </svg>
                        <span className="pyra-cmd-label">
                            {t("quickSwitch")}
                        </span>
                    </span>
                    <kbd className="pyra-cmd-kbd" aria-hidden="true">
                        Ctrl+K
                    </kbd>
                </button>
                <nav aria-label={t("navigation")}>
                    {!visit && user.can_admin && (
                        <a href="/admin/">{t("administration")}</a>
                    )}
                    {(!user.is_platform_account || tenant) && (
                        <button
                            {...entry(
                                screen === "portfolio" ||
                                    screen === "plant" ||
                                    screen === "trash",
                            )}
                            onClick={() =>
                                go(
                                    tenant
                                        ? routes.portfolio(tenant.id)
                                        : routes.workspaces(),
                                )
                            }
                        >
                            {t("overview")}
                        </button>
                    )}
                    {!tenant?.plant_links && settingsButton}
                    {tenant && (
                        <>
                            <button
                                {...entry(screen === "inbox")}
                                aria-describedby={
                                    inboxDescription
                                        ? inboxDescriptionId
                                        : undefined
                                }
                                onClick={() => go(routes.inbox(tenant.id))}
                            >
                                {t("inbox")}
                                {inboxCount > 0 && (
                                    <>
                                        {" "}
                                        <strong className="inbox-badge">
                                            {t("inboxCount", {
                                                count: inboxCount,
                                            })}
                                        </strong>
                                    </>
                                )}
                            </button>
                            {inboxDescription && (
                                <span id={inboxDescriptionId} hidden>
                                    {inboxDescription}
                                </span>
                            )}
                        </>
                    )}
                    {tenant?.plant_links && settingsButton}
                    {!visit && (
                        <button
                            {...entry(screen === "account")}
                            onClick={() => go(routes.account())}
                        >
                            {t("account")}
                        </button>
                    )}
                </nav>
                <div className="user-box">
                    <div className="avatar">
                        {user.username.slice(0, 1).toUpperCase()}
                    </div>
                    <div>
                        <strong>{user.username}</strong>
                    </div>
                    <button
                        title={t("signOut")}
                        aria-label={t("signOut")}
                        onClick={() => void signOut().catch(() => {})}
                    >
                        ↪
                    </button>
                </div>
            </aside>
            <div className="main-wrap">
                <ReleaseNotice />
                <main
                    id="main"
                    tabIndex={-1}
                    className={
                        screen === "account" ? "account-settings" : undefined
                    }
                >
                    {session.expires_at && (
                        <SessionEndingSoon expiresAt={session.expires_at} />
                    )}
                    {screen !== "account" && <LanguageUnavailableNotice />}
                    {changed && <Notice>{errors("sessionChanged")}</Notice>}
                    <RefreshFailed resource={tenants} />
                    {!visit && tenant?.terms_to_accept && (
                        <TermsNotice
                            key={tenant.id}
                            tenantId={tenant.id}
                            version={tenant.terms_to_accept}
                            onAccepted={tenants.reload}
                        />
                    )}
                    {visit && workspace && (
                        <p className="eyebrow">{workspace.tenant.name}</p>
                    )}
                    <WorkspaceCapabilities
                        value={capabilities(
                            screen === "account" ? "admin" : tenant?.role,
                            visit,
                            visitEditing,
                        )}
                    >
                        <Workspace
                            value={{
                                workspace,
                                member: visit ? undefined : tenant,
                                user,
                                navigating,
                                setActivePlant,
                                matches,
                                saveMatches,
                            }}
                        >
                            <RecentDeletionProvider tenant={tenant?.id}>
                                {screen === "account" ? (
                                    children
                                ) : tenants.loading ? (
                                    <p role="status">
                                        {t("loadingWorkspaces")}
                                    </p>
                                ) : !tenants.data ? (
                                    <>
                                        <Notice error>{tenants.error}</Notice>
                                        <button
                                            className="button secondary"
                                            onClick={tenants.retry}
                                        >
                                            {t("retry")}
                                        </button>
                                    </>
                                ) : tenant ? (
                                    <Suspense
                                        fallback={
                                            <p role="status">
                                                {t("loadingScreen")}
                                            </p>
                                        }
                                    >
                                        {children}
                                    </Suspense>
                                ) : tenantId === undefined ? (
                                    <Empty
                                        page
                                        title={t("noWorkspace")}
                                        action={
                                            !user.is_platform_account && (
                                                <button
                                                    type="button"
                                                    className="button"
                                                    disabled={navigating}
                                                    onClick={() =>
                                                        setCreatingWorkspace(
                                                            true,
                                                        )
                                                    }
                                                >
                                                    {t("newWorkspace")}
                                                </button>
                                            )
                                        }
                                    >
                                        {t("contactAdmin")}
                                    </Empty>
                                ) : (
                                    <Notice error>
                                        {t("workspaceUnavailable")}
                                    </Notice>
                                )}
                            </RecentDeletionProvider>
                        </Workspace>
                    </WorkspaceCapabilities>
                </main>
                <footer className="app-footer">
                    <nav aria-label={t("legalLinks")}>
                        <a href={publicPagePath(language, "terms")}>
                            {t("terms")}
                        </a>
                        <a href={publicPagePath(language, "privacy")}>
                            {t("privacy")}
                        </a>
                        <a href={publicPagePath(language, "data-processing")}>
                            {t("dataProcessing")}
                        </a>
                        <a href={publicPagePath(language, "contact")}>
                            {t("contact")}
                        </a>
                    </nav>
                </footer>
            </div>
            {!user.is_platform_account && creatingWorkspace && (
                <NewWorkspaceDialog
                    open
                    tenantsData={tenants.data}
                    rows={rows}
                    reloadTenants={tenants.reload}
                    onClose={() => setCreatingWorkspace(false)}
                    onCreated={handleWorkspaceCreated}
                    onOpenWorkspace={handleOpenExistingWorkspace}
                />
            )}
            {switcherOpen && (
                <WorkspaceQuickSwitcher
                    tenant={tenant}
                    tenants={rows}
                    activePlant={activePlant}
                    canManage={canManage}
                    visit={visit}
                    onSelect={(href) => go(href)}
                    onClose={() => {
                        setSwitcherOpen(false);
                        switcherOpenerRef.current?.focus();
                    }}
                />
            )}
        </div>
    );
}

const endingSoonMs = 5 * 60_000;

function SessionEndingSoon({ expiresAt }: { expiresAt: string }) {
    const t = useTranslations("Dashboard");
    const format = useFormat();
    const now = useSessionClock();
    if (now < new Date(expiresAt).getTime() - endingSoonMs) return null;
    return (
        <Notice>
            {t("sessionEndingSoon", {
                time: format.clock(expiresAt, deviceZone()),
            })}
        </Notice>
    );
}
