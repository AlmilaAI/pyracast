"use client";
import { useEffect, useId, useRef, useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import type { Tenant } from "@/lib/api";
import { api, buildUrl } from "@/lib/api/client";
import { ApiError, DisplayError, UnconfirmedError } from "@/lib/api/errors";
import { cadence, useApiQuery, useRefresh } from "@/lib/api/query";
import { serverTrim, useAttempt } from "@/lib/idempotency";
import { MISSING } from "@/lib/format/number";
import {
    deviceZone,
    formatShortPlantTime,
    formatShortTime,
    formatShortZonedTime,
    plantDay,
    zoneDiffersFrom,
    zoneLabel,
} from "@/lib/format/time";
import { isPartial, type Effect } from "@/lib/outages";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import {
    groupByLocalHour,
    hourTotalMwh,
    intervalKey,
    isQuarterInterval,
    qualityOf,
    revertOutcome,
    type RevertInterval,
} from "@/lib/production";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    AsyncButton,
    TextAreaField,
    UnconfirmedNotice,
    WriteFailure,
    formText,
} from "@/ui/form";
import { AppLink } from "@/ui/app-link";
import { usePageTitle } from "@/ui/page-title";
import { useGroupRemovalText, useRevertOutcomeText } from "@/ui/revert-outcome";
import type { DisplayUnits } from "@/ui/plant-units";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import {
    ForecastUpdatingReceipt,
    type ForecastUpdateReceipt,
} from "@/ui/forecast-update-feedback";
import { useWorkspaceMembership } from "@/features/workspace/workspace-shell";
import {
    useCanManageWorkspace,
    useWorkspaceCapabilities,
} from "@/ui/workspace-access";
import styles from "./quarter-review.module.css";

type ChangeRequest = components["schemas"]["ChangeRequestOutput"];
type IncidentKind = components["schemas"]["IncidentKindEnum"];
type Summary = components["schemas"]["ChangeRequestSummaryOutput"];
type Scope = "pending" | "history" | "mine";
type Reading = components["schemas"]["ProductionValueOutput"];
type Decision = "approve" | "reject" | "withdraw" | "seen";
type DecisionBody = { review_fingerprint: string } | { reason: string } | null;
type ProposalHeading = "h3" | "h4";

export function OwnPendingRequests({
    tenantId,
    plantId,
}: {
    tenantId: number;
    plantId: number;
}) {
    const t = useTranslations("ChangeRequests");
    const items = useApiQuery(
        "/api/tenants/{tenant_id}/change-requests/",
        {
            path: { tenant_id: tenantId },
            query: { scope: "pending", plant_id: plantId },
        },
        { poll: cadence.background },
    );
    const count = items.data?.count ?? 0;
    if (!count) return null;
    return (
        <Notice>
            <AppLink href={routes.inbox(tenantId)}>
                {t("pendingContext", { count })}
            </AppLink>
        </Notice>
    );
}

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
    const [scope, setScope] = useState<Scope>("pending");
    const [update, setUpdate] = useState<{
        revision: number;
        outcome: Decision | null;
        forecastUpdate: ForecastUpdateReceipt | null;
        reuse: boolean;
    }>({ revision: 0, outcome: null, forecastUpdate: null, reuse: false });
    const feedback = useRef<HTMLDivElement>(null);
    const [page, setPage] = useState(1);
    const { manage } = useWorkspaceCapabilities();
    const member = useWorkspaceMembership();
    const effectiveScope = manage ? scope : "mine";
    const changed = (
        outcome: Decision | null = null,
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
                    {(["pending", "history", "mine"] as const)
                        .filter((value) => value !== "mine" || member)
                        .map((value) => (
                            <button
                                key={value}
                                className={`button ${effectiveScope === value ? "" : "secondary"}`}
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
            <InboxPage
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

function InboxPage({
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
    onChanged: (
        action: Decision | null,
        forecastUpdate?: ForecastUpdateReceipt | null,
    ) => void;
    onPage: (page: number) => void;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const label = useLabel();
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
    const cardTitle = (item: Summary) =>
        item.incident_action
            ? item.incident_title
                ? `${t(item.incident_action)} · ${item.incident_title}`
                : t(item.incident_action)
            : label("ChangeRequestKind", item.kind);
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
                                        <h2>{cardTitle(item)}</h2>
                                    </div>
                                </div>
                                {(scope === "history" ||
                                    item.status !== "pending") && (
                                    <StatusTag
                                        group="ChangeRequestStatus"
                                        value={item.status}
                                    />
                                )}
                            </div>
                            <p className="fine">
                                {scope !== "mine" && (
                                    <>
                                        {item.proposed_by.name}
                                        {item.former_member
                                            ? ` · ${t("formerMember")}`
                                            : ""}
                                        {" · "}
                                    </>
                                )}
                                <time dateTime={item.created_at}>
                                    {formatShortTime(
                                        locale,
                                        item.created_at,
                                        deviceZone(),
                                    )}
                                </time>
                            </p>
                            <Triage item={item} />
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

function Triage({ item }: { item: Summary }) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const format = useFormat();
    const time = (value: string) =>
        formatShortTime(locale, value, item.timezone);
    const plantTime = (value: string) =>
        formatShortPlantTime(locale, value, item.timezone);
    const renderPeriod = () => {
        if (item.kind !== "production" || !item.period_end) {
            return (
                <>
                    <time dateTime={item.period_start}>
                        {plantTime(item.period_start)}
                    </time>{" "}
                    –{" "}
                    {item.period_end ? (
                        <time dateTime={item.period_end}>
                            {plantTime(item.period_end)}
                        </time>
                    ) : (
                        t("ongoing")
                    )}
                </>
            );
        }
        const startDate = format.date(item.period_start, item.timezone);
        const endDate = format.date(item.period_end, item.timezone);
        const startAt = new Date(item.period_start);
        const startZone = zoneLabel(item.timezone, startAt);
        const endZone = zoneLabel(item.timezone, new Date(item.period_end));
        const showZone = zoneDiffersFrom(item.timezone, deviceZone(), startAt);
        if (startDate === endDate && startZone === endZone) {
            return (
                <>
                    <time dateTime={item.period_start}>
                        {time(item.period_start)}
                    </time>
                    –
                    <time dateTime={item.period_end}>
                        {format.clock(item.period_end, item.timezone)}
                    </time>
                    {showZone && ` (${startZone})`}
                </>
            );
        }
        if (startDate === endDate) {
            return (
                <>
                    <time dateTime={item.period_start}>
                        {formatShortZonedTime(
                            locale,
                            item.period_start,
                            item.timezone,
                        )}
                    </time>{" "}
                    –{" "}
                    <time dateTime={item.period_end}>
                        {format.zonedClock(item.period_end, item.timezone)}
                    </time>
                </>
            );
        }
        if (startZone === endZone) {
            return (
                <>
                    <time dateTime={item.period_start}>
                        {time(item.period_start)}
                    </time>{" "}
                    –{" "}
                    <time dateTime={item.period_end}>
                        {time(item.period_end)}
                    </time>
                    {showZone && ` (${startZone})`}
                </>
            );
        }
        return (
            <>
                <time dateTime={item.period_start}>
                    {formatShortZonedTime(
                        locale,
                        item.period_start,
                        item.timezone,
                    )}
                </time>{" "}
                –{" "}
                <time dateTime={item.period_end}>
                    {formatShortZonedTime(
                        locale,
                        item.period_end,
                        item.timezone,
                    )}
                </time>
            </>
        );
    };
    return (
        <p>
            {renderPeriod()}
            {item.kind === "production" &&
                ` · ${t("intervals", { count: item.item_count })}`}
        </p>
    );
}

function RequestDetail({
    id,
    tenantId,
    heading: Heading,
    focusHeading = true,
    onChanged,
}: {
    id: number;
    tenantId: number;
    heading: "h2" | "h3";
    focusHeading?: boolean;
    onChanged: (
        action: Decision | null,
        forecastUpdate?: ForecastUpdateReceipt | null,
    ) => void;
}) {
    const t = useTranslations("ChangeRequests");
    const forecastUpdatesT = useTranslations("ForecastUpdates");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const member = useWorkspaceMembership();
    const manage = useCanManageWorkspace();
    const proposalHeading = Heading === "h2" ? "h3" : "h4";
    const path = { tenant_id: tenantId, request_id: id };
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/change-requests/{request_id}/",
        { path },
    );
    const [state, setState] = useState<
        | { status: "idle" | "pending" }
        | { status: "error"; action: Decision; error: unknown }
    >({ status: "idle" });
    const [refusedFingerprint, setRefusedFingerprint] = useState<string | null>(
        null,
    );
    const attempt = useAttempt<{ action: Decision; body: DecisionBody }>();
    // The rejection reason as typed, kept while the rejection form is not shown.
    const [rejection, setRejection] = useState("");
    const heading = useRef<HTMLHeadingElement>(null);
    const receipt = useRef(false);
    const item = resource.data;
    const reviewBlocked =
        !!item?.review_fingerprint &&
        item.review_fingerprint === refusedFingerprint;
    useEffect(() => {
        if (focusHeading) heading.current?.focus();
    }, [focusHeading]);
    useEffect(() => {
        if (
            !member ||
            !item?.unread ||
            item.status === "pending" ||
            receipt.current
        )
            return;
        // Opening one's own decision is the read receipt; a failed post leaves the manual button.
        receipt.current = true;
        api.post(
            "/api/tenants/{tenant_id}/change-requests/{request_id}/seen/",
            {
                path: { tenant_id: tenantId, request_id: id },
            },
        ).then(
            () => onChanged(null),
            () => {},
        );
    }, [item, tenantId, id, member, onChanged]);
    async function act(
        action: Decision,
        body: DecisionBody,
        run: () => Promise<unknown>,
    ) {
        if (state.status === "pending") return;
        const sending = attempt.next({ action, body });
        setState({ status: "pending" });
        try {
            const result = await run();
            attempt.settle(sending);
            setState({ status: "idle" });
            const forecastUpdate =
                action === "approve" &&
                typeof result === "object" &&
                result !== null &&
                "forecast_update" in result
                    ? ((result as Summary).forecast_update ?? null)
                    : null;
            onChanged(action, forecastUpdate);
        } catch (error) {
            attempt.settle(sending, error);
            if (error instanceof UnconfirmedError)
                void resource.reload().catch(() => undefined);
            else if (
                body &&
                "review_fingerprint" in body &&
                !(error instanceof ApiError && error.status === 429)
            )
                setRefusedFingerprint(body.review_fingerprint);
            setState({ status: "error", action, error });
            throw error;
        }
    }
    const pending = state.status === "pending";
    const approval = item?.review_fingerprint
        ? { review_fingerprint: item.review_fingerprint }
        : null;
    const rejectable =
        manage && !!item?.can_review && item.status === "pending";
    const approvable =
        !!approval &&
        rejectable &&
        !pending &&
        !item?.conflict &&
        !reviewBlocked &&
        !resource.error;
    const lost = attempt.outstanding;
    // The rejection form tells its own outcome while it is shown; the detail tells every other one.
    const told = (action: Decision) => action !== "reject" || !rejectable;
    const rejects = (data: FormData) =>
        attempt.repeats({
            action: "reject",
            body: { reason: serverTrim(formText(data, "reason")) },
        });
    const showRefreshDetails =
        reviewBlocked || !!item?.conflict || !!resource.error || !!lost;
    const linkedTitle = item
        ? item.incident_action
            ? item.incident_title
                ? `${t(item.incident_action)} · ${item.incident_title}`
                : t(item.incident_action)
            : label("ChangeRequestKind", item.kind)
        : null;
    return (
        <section
            id={`request-${id}`}
            className="inbox-detail"
            aria-busy={pending}
        >
            <Heading className="sr-only" ref={heading} tabIndex={-1}>
                {t("details")}
            </Heading>
            {item && Heading === "h2" && (
                <div className={styles.meta}>
                    <div className="section-heading">
                        <div>
                            <p className="eyebrow">{item.plant_name}</p>
                            {linkedTitle && <h3>{linkedTitle}</h3>}
                        </div>
                        {item.status !== "pending" && (
                            <StatusTag
                                group="ChangeRequestStatus"
                                value={item.status}
                            />
                        )}
                    </div>
                    <p className="fine">
                        {manage && (
                            <>
                                {item.proposed_by.name}
                                {item.former_member
                                    ? ` · ${t("formerMember")}`
                                    : ""}
                                {" · "}
                            </>
                        )}
                        <time dateTime={item.created_at}>
                            {formatShortTime(
                                locale,
                                item.created_at,
                                deviceZone(),
                            )}
                        </time>
                    </p>
                    <Triage item={item} />
                </div>
            )}
            {resource.loading && <p role="status">{t("loading")}</p>}
            {resource.error && <Notice error>{resource.error}</Notice>}
            {state.status === "error" &&
                !(state.error instanceof UnconfirmedError) &&
                told(state.action) && <WriteFailure error={state.error} />}
            {lost && told(lost.action) && (
                <UnconfirmedNotice
                    repeatable={
                        lost.action === "approve" &&
                        approvable &&
                        attempt.repeats({ action: "approve", body: approval })
                    }
                />
            )}
            {item && (
                <>
                    {item.reason && (
                        <p className="submission-reason">{item.reason}</p>
                    )}
                    {item.production_items.some(isQuarterInterval) ? (
                        <QuarterProductionReview
                            items={item.production_items}
                            units={item.display_units}
                            timezone={item.timezone}
                        />
                    ) : (
                        item.production_items.map((row) => (
                            <ProductionProposal
                                key={row.id}
                                heading={proposalHeading}
                                row={row}
                                units={item.display_units}
                                timezone={item.timezone}
                                closed={
                                    item.status === "approved" ||
                                    item.status === "rejected"
                                }
                            />
                        ))
                    )}
                    {item.incident && (
                        <IncidentProposal
                            incident={item.incident}
                            units={item.display_units}
                            pending={item.status === "pending"}
                            suppressImpactNotice={
                                item.status === "pending" &&
                                !!item.forecast_update_impact &&
                                item.forecast_update_impact.changed_days > 31
                            }
                            timezone={item.timezone}
                        />
                    )}
                    {item.conflict && (
                        <Notice error>
                            {t("conflict")} {item.conflict.message}
                        </Notice>
                    )}
                    {reviewBlocked && (
                        <Notice error>{t("contextChanged")}</Notice>
                    )}
                </>
            )}
            {showRefreshDetails && (
                <button
                    className="button secondary"
                    disabled={pending}
                    onClick={() => {
                        const seen = refusedFingerprint;
                        setState({ status: "idle" });
                        void resource.reload().then(
                            () =>
                                setRefusedFingerprint((held) =>
                                    held === seen ? null : held,
                                ),
                            () => {},
                        );
                    }}
                >
                    {t("refreshDetails")}
                </button>
            )}
            {item && (
                <>
                    {item.decision_reason && (
                        <p>
                            {t("decisionReason", {
                                reason: item.decision_reason,
                            })}
                        </p>
                    )}
                    {(item.status === "approved" ||
                        item.status === "rejected") &&
                        item.reviewed_by && (
                            <p>
                                {t("decidedBy", {
                                    name: item.reviewed_by.name,
                                })}
                            </p>
                        )}
                    {item.status === "pending" &&
                        item.forecast_update_impact &&
                        item.forecast_update_impact.changed_days > 31 && (
                            <Notice>
                                {forecastUpdatesT("largeUpdateConfirm", {
                                    count: item.forecast_update_impact
                                        .changed_days,
                                    first: format.day(
                                        item.forecast_update_impact.first_date,
                                    ),
                                    last: format.day(
                                        item.forecast_update_impact.last_date,
                                    ),
                                })}
                            </Notice>
                        )}
                    {rejectable && (
                        <div className="inbox-decisions">
                            <button
                                className="button"
                                disabled={!approvable}
                                onClick={() => {
                                    if (approval)
                                        void act("approve", approval, () =>
                                            api.post(
                                                "/api/tenants/{tenant_id}/change-requests/{request_id}/approve/",
                                                { path, body: approval },
                                            ),
                                        ).catch(() => {});
                                }}
                            >
                                {t("approve")}
                            </button>
                            <ActionForm
                                permitted={!pending}
                                submit={t("reject")}
                                variant="secondary"
                                unsaved={rejection !== ""}
                                attempt={
                                    lost?.action === "reject"
                                        ? { repeats: rejects }
                                        : null
                                }
                                onEdit={(data) =>
                                    setRejection(formText(data, "reason"))
                                }
                                onSubmit={async (data) => {
                                    const reason = serverTrim(
                                        formText(data, "reason"),
                                    );
                                    if (!reason)
                                        throw new DisplayError(
                                            t("rejectReason"),
                                        );
                                    await act("reject", { reason }, () =>
                                        api.post(
                                            "/api/tenants/{tenant_id}/change-requests/{request_id}/reject/",
                                            { path, body: { reason } },
                                        ),
                                    );
                                    setRejection("");
                                }}
                            >
                                <TextAreaField
                                    label={t("rejectReason")}
                                    name="reason"
                                    defaultValue={rejection}
                                    maxLength={500}
                                    required
                                />
                            </ActionForm>
                        </div>
                    )}
                    {member && item.can_withdraw && (
                        <button
                            className="button secondary"
                            disabled={pending}
                            onClick={() => {
                                void act("withdraw", null, () =>
                                    api.post(
                                        "/api/tenants/{tenant_id}/change-requests/{request_id}/withdraw/",
                                        { path },
                                    ),
                                ).catch(() => {});
                            }}
                        >
                            {t("withdraw")}
                        </button>
                    )}
                    {member && item.unread && item.status !== "pending" && (
                        <button
                            className="button secondary"
                            disabled={pending}
                            onClick={() => {
                                void act("seen", null, () =>
                                    api.post(
                                        "/api/tenants/{tenant_id}/change-requests/{request_id}/seen/",
                                        { path },
                                    ),
                                ).catch(() => {});
                            }}
                        >
                            {t("markSeen")}
                        </button>
                    )}
                </>
            )}
        </section>
    );
}

type ProductionItem = ChangeRequest["production_items"][number];

function singleExactRevertOf(row: ProductionItem): RevertInterval | null {
    return row.action === "revert" &&
        row.revert_effective?.intervals.length === 1 &&
        Date.parse(row.revert_effective.intervals[0]!.starts_at) ===
            Date.parse(row.starts_at) &&
        Date.parse(row.revert_effective.intervals[0]!.ends_at) ===
            Date.parse(row.ends_at)
        ? row.revert_effective.intervals[0]!
        : null;
}

function requestedReadingOf(
    row: ProductionItem,
): Pick<Reading, "energy_mwh" | "quality" | "source_kind"> | null {
    if (row.action === "set") return row.proposed;
    const exact = singleExactRevertOf(row);
    if (exact) {
        return {
            energy_mwh: exact.energy_mwh,
            quality: exact.quality,
            source_kind:
                exact.source_kind === "earlier_entered"
                    ? "manual"
                    : "settlement_injection",
        };
    }
    return row.revert_effective ? null : row.proposed;
}

function QuarterProductionReview({
    items,
    units,
    timezone,
}: {
    items: readonly ProductionItem[];
    units: DisplayUnits;
    timezone: string;
}) {
    const t = useTranslations("ChangeRequests");
    const words = useTranslations("ExportFile.words");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const revertText = useRevertOutcomeText(units);
    const groupRemoval = useGroupRemovalText(units);
    const reviewId = useId();
    const [toggled, setToggled] = useState<ReadonlySet<string>>(
        () => new Set(),
    );

    const groups = groupByLocalHour(items, timezone).map((group) => ({
        key: group.key,
        hour: group.hour,
        rows: group.items,
    }));

    const time = format.intervals(
        timezone,
        [
            ...groups.map((group) => group.hour),
            ...items.flatMap((row) => [
                row,
                ...(row.provider_intervals ?? []),
                ...(row.revert_effective?.intervals ?? []),
            ]),
        ].map((bounds) => [bounds.starts_at, bounds.ends_at] as const),
    );
    const intervalLabel = (bounds: { starts_at: string; ends_at: string }) =>
        `${time(bounds.starts_at)}–${time(bounds.ends_at)}`;
    const transitionText = (from: number | null, to: number | null) => {
        if (from != null && to != null)
            return `${format.hourly(from, units)} → ${format.hourlyQuantity(to, units)}`;
        if (from == null && to != null)
            return `${MISSING} → ${format.hourlyQuantity(to, units)}`;
        if (from != null && to == null)
            return `${format.hourlyQuantity(from, units)} → ${MISSING}`;
        return MISSING;
    };
    const qualityText = (quality: string) =>
        quality === "mixed"
            ? words("mixed")
            : label("ObservationQuality", qualityOf(quality));
    const defaultOpen = groups.length <= 2;
    const toggle = (key: string) =>
        setToggled((current) => {
            const next = new Set(current);
            if (next.has(key)) next.delete(key);
            else next.add(key);
            return next;
        });

    return (
        <div className={styles.hourList}>
            {groups.map((group, index) => {
                const hourLabel = intervalLabel(group.hour);
                const isGroupRemoval =
                    group.rows.length >= 2 &&
                    group.rows.every((row) => row.action === "revert");
                if (isGroupRemoval) {
                    const seen = new Map<string, RevertInterval>();
                    let hasOutcome = false;
                    for (const row of group.rows) {
                        if (row.revert_effective != null) {
                            hasOutcome = true;
                            for (const entry of row.revert_effective
                                .intervals) {
                                const entryKey = intervalKey(entry);
                                if (!seen.has(entryKey))
                                    seen.set(entryKey, entry);
                            }
                        }
                    }
                    const restored = [...seen.values()].sort(
                        (a, b) =>
                            Date.parse(a.starts_at) - Date.parse(b.starts_at),
                    );
                    const outcome = hasOutcome
                        ? revertOutcome(
                              { intervals: restored, token: "" },
                              group.hour,
                          )
                        : revertOutcome(
                              null,
                              group.hour,
                              group.rows[0]?.proposed,
                          );
                    const anyChanged = group.rows.some(
                        (row) =>
                            row.baseline_energy_mwh !==
                                (row.current?.energy_mwh ?? null) ||
                            row.baseline_source_kind !==
                                (row.current?.source_kind ?? ""),
                    );
                    const warnings = group.rows.flatMap(
                        (row) => row.warnings ?? [],
                    );
                    return (
                        <div className={styles.hourGroup} key={group.key}>
                            <div className={styles.removalBody}>
                                <p className={styles.removalLine}>
                                    {groupRemoval.summary(
                                        hourLabel,
                                        group.rows.length,
                                        outcome,
                                        intervalLabel,
                                    )}
                                </p>
                                {anyChanged && (
                                    <Notice>{t("currentChanged")}</Notice>
                                )}
                                {warnings.map((warning) => (
                                    <Notice
                                        key={`${warning.code}:${warning.starts_at}`}
                                    >
                                        {t("providerHourIncomplete", {
                                            start: formatShortPlantTime(
                                                locale,
                                                warning.starts_at,
                                                timezone,
                                            ),
                                            end: formatShortPlantTime(
                                                locale,
                                                warning.ends_at,
                                                timezone,
                                            ),
                                        })}
                                    </Notice>
                                ))}
                            </div>
                        </div>
                    );
                }

                const open = defaultOpen
                    ? !toggled.has(group.key)
                    : toggled.has(group.key);
                const panelId = `${reviewId}-h${index}`;
                const currentTotal = hourTotalMwh(
                    group.hour.startMs,
                    group.hour.endMs,
                    group.rows.map((row) => ({
                        starts_at: row.starts_at,
                        ends_at: row.ends_at,
                        energy_mwh: row.current?.energy_mwh ?? null,
                        quality: row.current?.quality,
                    })),
                );
                const requestedTotal = hourTotalMwh(
                    group.hour.startMs,
                    group.hour.endMs,
                    group.rows.map((row) => {
                        const req = requestedReadingOf(row);
                        return {
                            starts_at: row.starts_at,
                            ends_at: row.ends_at,
                            energy_mwh: req?.energy_mwh ?? null,
                            quality: req?.quality,
                        };
                    }),
                );
                let cursor = group.hour.startMs;
                let tilesHour = true;
                for (const row of group.rows) {
                    const startMs = Date.parse(row.starts_at);
                    const endMs = Date.parse(row.ends_at);
                    if (
                        startMs !== cursor ||
                        endMs <= cursor ||
                        endMs > group.hour.endMs
                    ) {
                        tilesHour = false;
                        break;
                    }
                    cursor = endMs;
                }
                tilesHour = tilesHour && cursor === group.hour.endMs;
                const showTotal =
                    tilesHour || currentTotal != null || requestedTotal != null;
                const providerIntervals = new Map<
                    string,
                    NonNullable<ProductionItem["provider_intervals"]>[number]
                >();
                for (const row of group.rows) {
                    for (const entry of row.provider_intervals ?? []) {
                        const entryKey = intervalKey(entry);
                        if (!providerIntervals.has(entryKey))
                            providerIntervals.set(entryKey, entry);
                    }
                }

                return (
                    <div className={styles.hourGroup} key={group.key}>
                        <button
                            type="button"
                            className={styles.hourToggle}
                            aria-expanded={open}
                            aria-controls={panelId}
                            onClick={() => toggle(group.key)}
                        >
                            <span className={styles.hourHeading}>
                                <span
                                    className={styles.chevron}
                                    aria-hidden="true"
                                >
                                    {open ? "▾" : "▸"}
                                </span>
                                <span>{hourLabel}</span>
                            </span>
                            {showTotal && (
                                <span className={styles.hourTotal}>
                                    {t("hourTotal")}:{" "}
                                    <strong>
                                        {transitionText(
                                            currentTotal,
                                            requestedTotal,
                                        )}
                                    </strong>
                                </span>
                            )}
                        </button>
                        {open && (
                            <div id={panelId}>
                                <ul className={styles.quarterList}>
                                    {group.rows.map((row) => {
                                        const req = requestedReadingOf(row);
                                        const outcome =
                                            row.action === "revert"
                                                ? revertOutcome(
                                                      row.revert_effective,
                                                      row,
                                                      row.proposed,
                                                  )
                                                : null;
                                        const diffs: string[] = [];
                                        if (row.action === "revert") {
                                            diffs.push(t("revert"));
                                            if (outcome)
                                                diffs.push(
                                                    revertText(
                                                        outcome,
                                                        intervalLabel,
                                                    ),
                                                );
                                        }
                                        if (
                                            row.current &&
                                            req &&
                                            row.current.quality !== req.quality
                                        ) {
                                            diffs.push(
                                                `${qualityText(row.current.quality)} → ${qualityText(req.quality)}`,
                                            );
                                        } else if (
                                            !row.current &&
                                            req &&
                                            req.quality !== "valid"
                                        ) {
                                            diffs.push(
                                                qualityText(req.quality),
                                            );
                                        }
                                        const curSource = row.current
                                            ? row.current.source_kind ===
                                              "manual"
                                                ? "manual"
                                                : "provider"
                                            : null;
                                        const reqSource = req
                                            ? req.source_kind === "manual"
                                                ? "manual"
                                                : "provider"
                                            : null;
                                        if (
                                            curSource &&
                                            reqSource &&
                                            curSource !== reqSource
                                        ) {
                                            diffs.push(
                                                `${curSource === "manual" ? t("manual") : t("provider")} → ${reqSource === "manual" ? t("manual") : t("provider")}`,
                                            );
                                        }
                                        const baselineChanged =
                                            row.baseline_energy_mwh !==
                                                (row.current?.energy_mwh ??
                                                    null) ||
                                            row.baseline_source_kind !==
                                                (row.current?.source_kind ??
                                                    "");
                                        if (baselineChanged) {
                                            diffs.push(
                                                `${t("atSubmission")}: ${row.baseline_energy_mwh === null ? t("noReading") : format.hourlyQuantity(row.baseline_energy_mwh, units)}`,
                                            );
                                        }
                                        return (
                                            <li
                                                className={styles.quarterRow}
                                                key={row.id}
                                            >
                                                <div
                                                    className={
                                                        styles.quarterMain
                                                    }
                                                >
                                                    <span
                                                        className={
                                                            styles.quarterTime
                                                        }
                                                    >
                                                        {intervalLabel(row)}
                                                    </span>
                                                    <span
                                                        className={
                                                            styles.quarterValues
                                                        }
                                                    >
                                                        {transitionText(
                                                            row.current
                                                                ?.energy_mwh ??
                                                                null,
                                                            req?.energy_mwh ??
                                                                null,
                                                        )}
                                                    </span>
                                                </div>
                                                {diffs.length > 0 && (
                                                    <p
                                                        className={
                                                            styles.quarterDiff
                                                        }
                                                    >
                                                        {diffs.join(" · ")}
                                                    </p>
                                                )}
                                                {baselineChanged && (
                                                    <Notice>
                                                        {t("currentChanged")}
                                                    </Notice>
                                                )}
                                                {(row.warnings ?? []).map(
                                                    (warning) => (
                                                        <Notice
                                                            key={`${warning.code}:${warning.starts_at}`}
                                                        >
                                                            {t(
                                                                "providerHourIncomplete",
                                                                {
                                                                    start: formatShortPlantTime(
                                                                        locale,
                                                                        warning.starts_at,
                                                                        timezone,
                                                                    ),
                                                                    end: formatShortPlantTime(
                                                                        locale,
                                                                        warning.ends_at,
                                                                        timezone,
                                                                    ),
                                                                },
                                                            )}
                                                        </Notice>
                                                    ),
                                                )}
                                            </li>
                                        );
                                    })}
                                </ul>
                                {providerIntervals.size > 0 && (
                                    <div className={styles.hourMeta}>
                                        <details>
                                            <summary>
                                                {t("automaticIntervals")}
                                            </summary>
                                            <ul>
                                                {[
                                                    ...providerIntervals.values(),
                                                ].map((interval) => (
                                                    <li
                                                        key={intervalKey(
                                                            interval,
                                                        )}
                                                    >
                                                        {intervalLabel(
                                                            interval,
                                                        )}
                                                        :{" "}
                                                        {format.hourlyQuantity(
                                                            interval.energy_mwh,
                                                            units,
                                                        )}
                                                    </li>
                                                ))}
                                            </ul>
                                        </details>
                                    </div>
                                )}
                            </div>
                        )}
                    </div>
                );
            })}
        </div>
    );
}

function ProductionProposal({
    heading: Heading,
    row,
    units,
    timezone,
    closed,
}: {
    heading: ProposalHeading;
    row: ChangeRequest["production_items"][number];
    units: DisplayUnits;
    timezone: string;
    closed: boolean;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const format = useFormat();
    const revertText = useRevertOutcomeText(units);
    const ValueHeading = Heading === "h3" ? "h4" : "h5";
    const evidenceTime = (value: string) =>
        formatShortPlantTime(locale, value, timezone);
    const dstShift =
        zoneLabel(timezone, new Date(row.starts_at)) !==
        zoneLabel(timezone, new Date(row.ends_at));
    const time = format.intervals(
        timezone,
        [
            row,
            ...(row.provider_intervals ?? []),
            ...(row.revert_effective?.intervals ?? []),
        ].map((bounds) => [bounds.starts_at, bounds.ends_at] as const),
    );
    const intervalLabel = (bounds: { starts_at: string; ends_at: string }) =>
        `${time(bounds.starts_at)}–${time(bounds.ends_at)}`;
    const outcome =
        row.action === "revert"
            ? revertOutcome(row.revert_effective, row, row.proposed)
            : null;
    const singleExactRevert =
        row.action === "revert" &&
        row.revert_effective?.intervals.length === 1 &&
        Date.parse(row.revert_effective.intervals[0]!.starts_at) ===
            Date.parse(row.starts_at) &&
        Date.parse(row.revert_effective.intervals[0]!.ends_at) ===
            Date.parse(row.ends_at)
            ? row.revert_effective.intervals[0]!
            : null;
    return (
        <section className="proposal-comparison">
            <Heading>
                {dstShift
                    ? `${formatShortZonedTime(locale, row.starts_at, timezone)} – ${format.zonedClock(row.ends_at, timezone)}`
                    : `${evidenceTime(row.starts_at)} – ${format.plantClock(row.ends_at, timezone)}`}
            </Heading>
            {row.action === "revert" && (
                <>
                    <p>{t("revert")}</p>
                    {outcome && (
                        <p className="fine">
                            {revertText(outcome, intervalLabel)}
                        </p>
                    )}
                </>
            )}
            <div className="proposal-values">
                <div>
                    <ValueHeading>
                        {t(closed ? "atDecision" : "current")}
                    </ValueHeading>
                    <ReadingValue value={row.current} units={units} />
                </div>
                <div>
                    <ValueHeading>{t("proposed")}</ValueHeading>
                    {row.action === "revert" && row.revert_effective ? (
                        singleExactRevert ? (
                            <ReadingValue
                                units={units}
                                value={{
                                    energy_mwh: singleExactRevert.energy_mwh,
                                    quality: singleExactRevert.quality,
                                    source_kind:
                                        singleExactRevert.source_kind ===
                                        "earlier_entered"
                                            ? "manual"
                                            : "settlement_injection",
                                }}
                            />
                        ) : row.revert_effective.intervals.length > 0 ? (
                            <RevertReadings
                                intervals={row.revert_effective.intervals}
                                units={units}
                                intervalLabel={intervalLabel}
                            />
                        ) : (
                            <ReadingValue value={null} units={units} />
                        )
                    ) : (
                        <ReadingValue value={row.proposed} units={units} />
                    )}
                </div>
            </div>
            <p className="fine">
                {t("atSubmission")}:{" "}
                {row.baseline_energy_mwh === null
                    ? t("noReading")
                    : format.hourlyQuantity(row.baseline_energy_mwh, units)}
            </p>
            {(row.baseline_energy_mwh !== (row.current?.energy_mwh ?? null) ||
                row.baseline_source_kind !==
                    (row.current?.source_kind ?? "")) && (
                <Notice>{t("currentChanged")}</Notice>
            )}
            {(row.warnings ?? []).map((warning) => (
                <Notice key={`${warning.code}:${warning.starts_at}`}>
                    {t("providerHourIncomplete", {
                        start: evidenceTime(warning.starts_at),
                        end: evidenceTime(warning.ends_at),
                    })}
                </Notice>
            ))}
            {!!row.provider_intervals?.length && (
                <details>
                    <summary>{t("automaticIntervals")}</summary>
                    <ul>
                        {row.provider_intervals.map((interval) => (
                            <li
                                key={`${interval.starts_at}:${interval.ends_at}`}
                            >
                                {evidenceTime(interval.starts_at)} –{" "}
                                {evidenceTime(interval.ends_at)}:{" "}
                                {format.hourlyQuantity(
                                    interval.energy_mwh,
                                    units,
                                )}
                            </li>
                        ))}
                    </ul>
                </details>
            )}
        </section>
    );
}

function RevertReadings({
    intervals,
    units,
    intervalLabel,
}: {
    intervals: readonly RevertInterval[];
    units: DisplayUnits;
    intervalLabel: (bounds: { starts_at: string; ends_at: string }) => string;
}) {
    const t = useTranslations("ChangeRequests");
    const format = useFormat();
    const label = useLabel();
    return (
        <>
            {intervals.map((entry) => (
                <div key={`${entry.starts_at}:${entry.ends_at}`}>
                    <p className="fine">{intervalLabel(entry)}</p>
                    <p className="proposal-energy">
                        {format.hourlyQuantity(entry.energy_mwh, units)}
                    </p>
                    <p>
                        {label("ObservationQuality", qualityOf(entry.quality))}{" "}
                        ·{" "}
                        {entry.source_kind === "earlier_entered"
                            ? t("manual")
                            : t("provider")}
                    </p>
                </div>
            ))}
        </>
    );
}

function ReadingValue({
    value,
    units,
}: {
    value: Pick<Reading, "energy_mwh" | "quality" | "source_kind"> | null;
    units: DisplayUnits;
}) {
    const t = useTranslations("ChangeRequests");
    const words = useTranslations("ExportFile.words");
    const format = useFormat();
    const label = useLabel();
    return value ? (
        <>
            <p className="proposal-energy">
                {format.hourlyQuantity(value.energy_mwh, units)}
            </p>
            <p>
                {value.quality === "mixed"
                    ? words("mixed")
                    : label(
                          "ObservationQuality",
                          qualityOf(value.quality),
                      )}{" "}
                · {value.source_kind === "manual" ? t("manual") : t("provider")}
            </p>
        </>
    ) : (
        <p>{t("noReading")}</p>
    );
}

// A row of a partial effect only when the outage before or after the change has that effect.
const EFFECT_FIELDS = {
    stations_out: "stations_out",
    available_dc_mw: "reduced_capacity",
} as const satisfies Record<string, Effect>;

// Outage fields that forecast calculations read; updates changing only other fields do not change forecasts.
const FORECAST_FIELDS = [
    "effect",
    "starts_at",
    "ends_at",
    "stations_out",
    "available_dc_mw",
] as const;

function sameForecastValue(
    field: (typeof FORECAST_FIELDS)[number],
    left: unknown,
    right: unknown,
): boolean {
    const normalize = (value: unknown) =>
        (field === "starts_at" || field === "ends_at") &&
        typeof value === "string"
            ? Date.parse(value)
            : Array.isArray(value)
              ? [...new Set(value.map(Number))].sort((a, b) => a - b).join(",")
              : (value ?? null);
    return normalize(left) === normalize(right);
}

function changesForecast(
    before: NonNullable<ChangeRequest["incident"]>["before"],
    proposed: NonNullable<ChangeRequest["incident"]>["values"],
): boolean {
    if (!before || !proposed) return true;
    return FORECAST_FIELDS.some((field) => {
        const effect = EFFECT_FIELDS[field as keyof typeof EFFECT_FIELDS];
        if (effect && before.effect !== effect && proposed.effect !== effect)
            return false;
        return !sameForecastValue(field, before[field], proposed[field]);
    });
}

const INCIDENT_FIELDS = [
    "title",
    "kind",
    "starts_at",
    "ends_at",
    "expected_return_on",
    "effect",
    "stations_out",
    "available_dc_mw",
    "notes",
] as const;

type IncidentField = (typeof INCIDENT_FIELDS)[number];

function sameIncidentField(
    field: IncidentField,
    left: unknown,
    right: unknown,
): boolean {
    const normalize = (value: unknown) => {
        if (
            (field === "starts_at" || field === "ends_at") &&
            typeof value === "string"
        )
            return Date.parse(value);
        if (Array.isArray(value))
            return [...new Set(value.map(Number))]
                .sort((a, b) => a - b)
                .join(",");
        if (value === "" || value === undefined) return null;
        return value;
    };
    return normalize(left) === normalize(right);
}

function IncidentProposal({
    incident,
    units,
    pending,
    suppressImpactNotice = false,
    timezone,
}: {
    incident: NonNullable<ChangeRequest["incident"]>;
    units: DisplayUnits;
    pending: boolean;
    suppressImpactNotice?: boolean;
    timezone: string;
}) {
    const t = useTranslations("ChangeRequests");
    const locale = useLocale();
    const format = useFormat();
    const label = useLabel();
    const before = incident.before;
    const proposed =
        incident.action === "create" || incident.action === "update"
            ? incident.values
            : before;
    const usedBy = (field: IncidentField) => {
        if (field === "expected_return_on")
            return (
                isPartial(before?.effect) ||
                isPartial(proposed?.effect) ||
                before?.expected_return_on != null ||
                proposed?.expected_return_on != null
            );
        const effect = EFFECT_FIELDS[field as keyof typeof EFFECT_FIELDS];
        return (
            !effect || before?.effect === effect || proposed?.effect === effect
        );
    };
    const proposedValueOf = (field: IncidentField) =>
        incident.action === "resolve" && field === "ends_at"
            ? incident.ends_at
            : incident.action === "resolve" && field === "expected_return_on"
              ? null
              : proposed?.[field];
    const show = (
        name: IncidentField,
        value: string | number | readonly number[] | null | undefined,
    ) => {
        if (value === null || value === undefined)
            return name === "ends_at" ? t("ongoing") : MISSING;
        if (typeof value === "number")
            return name === "available_dc_mw"
                ? format.recordedScaled(value, units.scale)
                : format.recorded(value);
        if (typeof value !== "string") return value.join(", ") || MISSING;
        if (name === "effect") return label("OutageEffect", value as Effect);
        if (name === "starts_at" || name === "ends_at")
            return formatShortPlantTime(locale, value, timezone);
        if (name === "expected_return_on")
            return format.shortDay(value, plantDay(timezone));
        if (name === "kind")
            return label("IncidentKind", value as IncidentKind);
        return value || MISSING;
    };
    const rows = INCIDENT_FIELDS.filter(usedBy).filter((field) => {
        const nextValue = proposedValueOf(field);
        if (before) return !sameIncidentField(field, before[field], nextValue);
        return show(field, nextValue) !== MISSING;
    });
    const showsImpact =
        pending &&
        (incident.action === "create" ||
            (incident.action === "update" &&
                changesForecast(before, proposed)));
    return (
        <div className="incident-proposal">
            {showsImpact &&
                !suppressImpactNotice &&
                (isPartial(proposed?.effect) ? (
                    <Notice>{t("partialImpact")}</Notice>
                ) : (
                    !proposed?.ends_at && <Notice>{t("openImpact")}</Notice>
                ))}
            {incident.action === "cancel" ? (
                <p>{t("cancel")}</p>
            ) : (
                rows.length > 0 && (
                    <dl className="incident-proposal-values">
                        {rows.map((field) => {
                            const proposedValue = proposedValueOf(field);
                            const fieldLabel =
                                field === "starts_at"
                                    ? t("starts")
                                    : field === "ends_at"
                                      ? t("ends")
                                      : field === "available_dc_mw"
                                        ? t("available_dc_mw", {
                                              unit: units.dc_power,
                                          })
                                        : t(field);
                            return (
                                <div key={field}>
                                    <dt>{fieldLabel}</dt>
                                    <dd>
                                        {before
                                            ? `${show(field, before[field])} → ${show(field, proposedValue)}`
                                            : show(field, proposedValue)}
                                    </dd>
                                </div>
                            );
                        })}
                    </dl>
                )
            )}
        </div>
    );
}
