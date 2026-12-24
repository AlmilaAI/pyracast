"use client";
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import type { Tenant } from "@/lib/api";
import { api, buildUrl } from "@/lib/api/client";
import { cadence, useApiQuery, useRefresh } from "@/lib/api/query";
import { AsyncButton } from "@/ui/form";
import { usePageTitle } from "@/ui/page-title";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { StatusTag } from "@/ui/vocabulary";
import {
    ForecastUpdatingReceipt,
    type ForecastUpdateReceipt,
} from "@/ui/forecast-update-feedback";
import { useWorkspaceMembership } from "@/features/workspace/workspace-shell";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { Decision, OnDecided } from "./request/decision";
import { RequestDetail } from "./request/request-detail";
import {
    RequestByline,
    RequestSummary,
    useRequestTitle,
} from "./request/request-summary";

type Scope = "pending" | "history" | "mine";

function firstPending(tenantId: number) {
    return {
        path: "/api/tenants/{tenant_id}/change-requests/",
        options: {
            path: { tenant_id: tenantId },
            query: { scope: "pending", page: 1 },
        },
    };
}

export function OperationalInbox({
    tenant,
    linked,
}: {
    tenant: Pick<Tenant, "id" | "name">;
    linked?: number;
}) {
    const t = useTranslations("ChangeRequests");
    usePageTitle(t("inbox"));
    const refresh = useRefresh();
    const [scope, setScope] = useState<Exclude<Scope, "mine">>("pending");
    const [update, setUpdate] = useState<{
        revision: number;
        outcome: Decision["action"] | null;
        forecastUpdate: ForecastUpdateReceipt | null;
        reuse: boolean;
    }>({ revision: 0, outcome: null, forecastUpdate: null, reuse: false });
    const feedback = useRef<HTMLDivElement>(null);
    const [page, setPage] = useState(1);
    const { manage } = useWorkspaceCapabilities();
    const member = useWorkspaceMembership();
    const effectiveScope = manage ? scope : "mine";
    const changed = (
        outcome: Decision["action"] | null = null,
        forecastUpdate: ForecastUpdateReceipt | null = null,
    ) => {
        const reset =
            outcome !== null &&
            outcome !== "seen" &&
            effectiveScope === "pending";
        if (reset) setPage(1);
        // A first-page read already running when the decision was answered may predate it; only one started afterwards is reused.
        const reuse = reset && !refresh.reading(firstPending(tenant.id));
        setUpdate((value) => ({
            revision: value.revision + 1,
            outcome,
            forecastUpdate,
            reuse,
        }));
    };
    useEffect(() => {
        if (update.revision > 0)
            void refresh.workspace(
                tenant.id,
                update.reuse ? firstPending(tenant.id) : undefined,
            );
        if (update.outcome) feedback.current?.focus();
    }, [update, refresh, tenant.id]);
    return (
        <>
            <div className="page-heading">
                <h1>{t("inbox")}</h1>
                {(member?.unread_outcome_count ?? 0) > 0 && (
                    <div className="button-group">
                        <AsyncButton
                            permitted
                            variant="secondary"
                            onClick={async () => {
                                await api.post(
                                    "/api/tenants/{tenant_id}/change-requests/seen/",
                                    { path: { tenant_id: tenant.id } },
                                );
                                changed("seen");
                            }}
                        >
                            {t("markAllRead")}
                        </AsyncButton>
                    </div>
                )}
            </div>
            {update.outcome && (
                <div ref={feedback} tabIndex={-1}>
                    <Notice>
                        {t(
                            (
                                {
                                    approve: "approved",
                                    reject: "rejected",
                                    withdraw: "withdrawn",
                                    seen: "success",
                                } as const
                            )[update.outcome],
                        )}
                    </Notice>
                    {update.forecastUpdate && (
                        <ForecastUpdatingReceipt
                            receipt={update.forecastUpdate}
                        />
                    )}
                </div>
            )}
            {linked !== undefined && (
                <section
                    className="panel inbox-card"
                    aria-label={t("linkedRequest")}
                >
                    <RequestDetail
                        key={linked}
                        id={linked}
                        tenantId={tenant.id}
                        heading="h2"
                        onChanged={changed}
                    />
                </section>
            )}
            {manage && (
                <div
                    className="button-group inbox-filters"
                    role="group"
                    aria-label={t("inbox")}
                >
                    {(["pending", "history"] as const).map((value) => (
                        <button
                            key={value}
                            className="button secondary"
                            aria-pressed={effectiveScope === value}
                            onClick={() => {
                                setScope(value);
                                setPage(1);
                            }}
                        >
                            {t(value)}
                        </button>
                    ))}
                </div>
            )}
            <RequestList
                key={`${effectiveScope}:${page}:${linked !== undefined ? "linked" : "list"}`}
                tenantId={tenant.id}
                scope={effectiveScope}
                page={page}
                hasLinked={linked !== undefined}
                onChanged={changed}
                onPage={setPage}
            />
        </>
    );
}

function RequestList({
    tenantId,
    scope,
    page,
    hasLinked,
    onChanged,
    onPage,
}: {
    tenantId: number;
    scope: Scope;
    page: number;
    hasLinked: boolean;
    onChanged: OnDecided;
    onPage: (page: number) => void;
}) {
    const t = useTranslations("ChangeRequests");
    const requestTitle = useRequestTitle();
    const member = useWorkspaceMembership();
    const path = { tenant_id: tenantId };
    const base = buildUrl("/api/tenants/{tenant_id}/change-requests/", {
        path,
    });
    const items = useApiQuery(
        "/api/tenants/{tenant_id}/change-requests/",
        { path, query: { scope, page } },
        { poll: cadence.live },
    );
    const [selection, setSelection] = useState<
        | { kind: "initial" }
        | { kind: "open"; id: number; manual: boolean }
        | { kind: "closed" }
    >({ kind: "initial" });
    const results = items.data?.results;
    const singleWaitingId =
        scope === "pending" &&
        !hasLinked &&
        items.data?.count === 1 &&
        results?.length === 1
            ? results[0]!.id
            : null;
    let activeSelection = selection;
    if (results) {
        if (
            selection.kind === "initial" ||
            (selection.kind === "open" &&
                !results.some((item) => item.id === selection.id))
        ) {
            activeSelection =
                singleWaitingId !== null
                    ? { kind: "open", id: singleWaitingId, manual: false }
                    : { kind: "closed" };
        }
    }
    if (activeSelection !== selection) setSelection(activeSelection);
    const opened = activeSelection.kind === "open" ? activeSelection.id : null;
    const focusDetail =
        activeSelection.kind === "open" && activeSelection.manual;
    function go(url: string | null) {
        if (!url) return;
        const target = new URL(url, window.location.origin);
        const number = Number(target.searchParams.get("page") ?? 1);
        if (
            target.pathname === base &&
            Number.isSafeInteger(number) &&
            number > 0
        )
            onPage(number);
    }
    return (
        <>
            {items.loading && <p role="status">{t("loading")}</p>}
            <RefreshFailed resource={items} />
            {items.error && !items.data && <ReadFailed resource={items} />}
            {items.data && !items.data.results.length && (
                <section className="panel">
                    <p>{t("empty")}</p>
                </section>
            )}
            <div className="inbox-list">
                {items.data?.results.map((item) => {
                    const unreadDecision = Boolean(
                        member && item.unread && item.status !== "pending",
                    );
                    const isOpen = opened === item.id;
                    return (
                        <article
                            className={
                                unreadDecision
                                    ? "panel inbox-card inbox-card-unread"
                                    : "panel inbox-card"
                            }
                            key={item.id}
                        >
                            <div className="section-heading">
                                <div>
                                    <p className="eyebrow">{item.plant_name}</p>
                                    <div className="inbox-card-title">
                                        {unreadDecision && (
                                            <>
                                                <span
                                                    className="inbox-unread-dot"
                                                    aria-hidden="true"
                                                />
                                                <span className="sr-only">
                                                    {t("unread")}
                                                </span>
                                            </>
                                        )}
                                        <h2>{requestTitle(item)}</h2>
                                    </div>
                                </div>
                                {(scope !== "pending" ||
                                    item.status !== "pending") && (
                                    <StatusTag
                                        group="ChangeRequestStatus"
                                        value={item.status}
                                    />
                                )}
                            </div>
                            <RequestByline
                                item={item}
                                named={scope !== "mine"}
                            />
                            <RequestSummary item={item} />
                            {isOpen && (
                                <RequestDetail
                                    key={item.id}
                                    id={item.id}
                                    tenantId={tenantId}
                                    heading="h3"
                                    focusHeading={focusDetail}
                                    onChanged={onChanged}
                                />
                            )}
                            <button
                                className={
                                    isOpen
                                        ? "button secondary inbox-close"
                                        : "button secondary"
                                }
                                aria-expanded={isOpen}
                                aria-controls={`request-${item.id}`}
                                onClick={() =>
                                    setSelection(
                                        isOpen
                                            ? { kind: "closed" }
                                            : {
                                                  kind: "open",
                                                  id: item.id,
                                                  manual: true,
                                              },
                                    )
                                }
                            >
                                {isOpen ? t("close") : t("details")}
                            </button>
                        </article>
                    );
                })}
            </div>
            {(page > 1 || items.data?.next) && (
                <nav
                    className="button-group inbox-pagination"
                    aria-label={t("pages")}
                >
                    <button
                        className="button secondary"
                        disabled={page === 1}
                        onClick={() => onPage(page - 1)}
                    >
                        {t("previous")}
                    </button>
                    <p>{t("page", { page })}</p>
                    <button
                        className="button secondary"
                        disabled={!items.data?.next}
                        onClick={() => go(items.data?.next ?? null)}
                    >
                        {t("next")}
                    </button>
                </nav>
            )}
        </>
    );
}
