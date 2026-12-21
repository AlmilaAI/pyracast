"use client";
import { partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import {
    createContext,
    Suspense,
    useContext,
    useEffect,
    useId,
    useState,
    useTransition,
    type ReactNode,
} from "react";
import type { Tenant } from "@/lib/api";
import { deviceZone } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { workspaceLabel } from "@/lib/identity";
import { useNavigate } from "@/lib/leave-guard";
import { sectionUnavailable } from "@/lib/on-demand";
import { contactEmail } from "@/lib/public-metadata";
import { keys } from "@/lib/api/keys";
import {
    answerSentAt,
    cadence,
    QueryOwner,
    useApiList,
    useRefresh,
} from "@/lib/api/query";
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
import { LanguageSelect } from "@/ui/language-select";
import { Empty, Notice, RefreshFailed } from "@/ui/ui";
import { capabilities, WorkspaceCapabilities } from "@/ui/workspace-access";
import {
    useSavedFigures,
    useShownWorkspace,
} from "@/features/saved/saved-figures";
import { ReleaseNotice } from "@/features/session/release-notice";
import { ReplaceDocument } from "@/features/session/replace-document";
import { RecentDeletionProvider } from "@/features/trash/recent-deletion";
import { InstallApp } from "./install-app";
import { SupportWorkspace } from "./support-workspace";
import { chooseWorkspace, rememberWorkspace } from "./workspace-choice";
import type { PaginatedTenantList } from "./workspace-opening";

const NewWorkspaceDialog = dynamic(() =>
    import("./new-workspace-dialog").then(
        (module) => module.NewWorkspaceDialog,
        sectionUnavailable,
    ),
);

const Workspace = createContext<{
    workspace?: { tenant: Tenant; tenantLabel: string };
    member?: Tenant;
    user: SessionUser;
    navigating: boolean;
} | null>(null);

function useWorkspaceContext() {
    const value = useContext(Workspace);
    if (!value) throw new Error("A workspace screen needs the shell.");
    return value;
}

export function useWorkspace() {
    const { workspace, user } = useWorkspaceContext();
    if (!workspace) throw new Error("A workspace screen needs a workspace.");
    return {
        tenant: workspace.tenant,
        tenantLabel: workspace.tenantLabel,
        user,
    };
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

function switchTarget(screen: Screen, tenant: Tenant) {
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
            <SupportWorkspace visit={supportVisit}>
                <Shell
                    tenantId={supportVisit.tenant_id}
                    visit
                    visitEditing={visitEditing}
                >
                    {children}
                </Shell>
            </SupportWorkspace>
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
    useSavedFigures(client, session);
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
    const rows = tenants.data?.results ?? [];
    const tenant =
        tenantId === undefined
            ? chooseWorkspace(rows)
            : rows.find((row) => row.id === tenantId);
    const workspace = tenant
        ? { tenant, tenantLabel: workspaceLabel(rows, tenant, t("workspace")) }
        : undefined;
    const tenantLabel = workspace?.tenantLabel;
    const refresh = useRefresh();
    const [creatingWorkspace, setCreatingWorkspace] = useState(false);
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
    const title =
        screen === "trash"
            ? t("recycleBin")
            : screen === "members"
              ? t("members")
              : screen === "inbox"
                ? t("inbox")
                : screen === "account"
                  ? t("accountSettings")
                  : t("overview");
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
                <Brand surface="dark" />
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
                                    onChange={(event) => {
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
                                </select>
                            </label>
                            <button
                                type="button"
                                className="workspace-new"
                                disabled={navigating}
                                onClick={() => setCreatingWorkspace(true)}
                            >
                                {t("newWorkspace")}
                            </button>
                        </div>
                    </>
                )}
                {tenant?.role === "viewer" && (
                    <p className="workspace-label workspace-readonly">
                        {t("readOnly")}
                    </p>
                )}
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
                            <span aria-hidden="true">▦</span> {t("overview")}
                        </button>
                    )}
                    {tenant && canManage && (
                        <button
                            {...entry(screen === "members")}
                            onClick={() => go(routes.members(tenant.id))}
                        >
                            {t("members")}
                        </button>
                    )}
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
                    {!visit && (
                        <button
                            {...entry(screen === "account")}
                            onClick={() => go(routes.account())}
                        >
                            <span aria-hidden="true">⚙</span> {t("account")}
                        </button>
                    )}
                </nav>
                <LanguageSelect />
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
                {!visit && <InstallApp />}
            </aside>
            <div className="main-wrap">
                <header className="topbar">
                    <span>
                        {t("workspace")} <span className="separator">/</span>{" "}
                        <strong>{title}</strong>
                    </span>
                    <span className="topbar-label">{tenantLabel}</span>
                </header>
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
                    {changed && <Notice>{errors("sessionChanged")}</Notice>}
                    <RefreshFailed resource={tenants} />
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
                                        {t("contactAdmin", {
                                            contact: contactEmail,
                                        })}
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
                time: format.zonedClock(expiresAt, deviceZone()),
            })}
        </Notice>
    );
}
