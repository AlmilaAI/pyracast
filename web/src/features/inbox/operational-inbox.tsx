"use client";
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import type { Tenant } from "@/lib/api";
import { api, buildUrl } from "@/lib/api/client";
import { ApiError, DisplayError, UnconfirmedError } from "@/lib/api/errors";
import { cadence, useApiQuery, useRefresh } from "@/lib/api/query";
import { serverTrim, useAttempt } from "@/lib/idempotency";
import { MISSING } from "@/lib/format/number";
import { isPartial, type Effect } from "@/lib/outages";
import { useFormat } from "@/lib/format/use-format";
import {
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
import { usePageTitle } from "@/ui/page-title";
import { useRevertOutcomeText } from "@/ui/revert-outcome";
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
    return <Notice>{t("pendingContext", { count })}</Notice>;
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
                <div className="button-group">
                    {(member?.unread_outcome_count ?? 0) > 0 && (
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
                    )}
                    <button
                        className="button secondary"
                        onClick={() => void refresh.requests(tenant.id)}
                    >
                        {t("refreshList")}
                    </button>
                </div>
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
                key={`${effectiveScope}:${page}`}
                tenantId={tenant.id}
                scope={effectiveScope}
                page={page}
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
    onChanged,
    onPage,
}: {
    tenantId: number;
    scope: Scope;
    page: number;
    onChanged: (
        action: Decision | null,
        forecastUpdate?: ForecastUpdateReceipt | null,
    ) => void;
    onPage: (page: number) => void;
}) {
    const t = useTranslations("ChangeRequests");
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
    const [opened, setOpened] = useState<number | null>(null);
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
                {items.data?.results.map((item) => (
                    <article className="panel inbox-card" key={item.id}>
                        <div className="section-heading">
                            <div>
                                <p className="eyebrow">{item.plant_name}</p>
                                <h2>{label("ChangeRequestKind", item.kind)}</h2>
                            </div>
                            <StatusTag
                                group="ChangeRequestStatus"
                                value={item.status}
                            />
                        </div>
                        {member && item.unread && (
                            <p className="inbox-unread">{t("unread")}</p>
                        )}
                        <p>
                            {t("submitter", { name: item.proposed_by.name })}
                            {item.former_member
                                ? ` · ${t("formerMember")}`
                                : ""}
                        </p>
                        <Triage item={item} />
                        <SubmissionTime value={item.created_at} />
                        <button
                            className="button secondary"
                            aria-expanded={opened === item.id}
                            aria-controls={`request-${item.id}`}
                            onClick={() =>
                                setOpened(opened === item.id ? null : item.id)
                            }
                        >
                            {opened === item.id ? t("close") : t("details")}
                        </button>
                        {opened === item.id && (
                            <RequestDetail
                                key={item.id}
                                id={item.id}
                                tenantId={tenantId}
                                heading="h3"
                                onChanged={onChanged}
                            />
                        )}
                    </article>
                ))}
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
    const format = useFormat();
    const time = (value: string) => format.time(value, item.timezone);
    return (
        <>
            <p>
                <time dateTime={item.period_start}>
                    {time(item.period_start)}
                </time>{" "}
                –{" "}
                {item.period_end ? (
                    <time dateTime={item.period_end}>
                        {time(item.period_end)}
                    </time>
                ) : (
                    t("ongoing")
                )}
                {item.kind === "production" &&
                    ` · ${t("intervals", { count: item.item_count })}`}
            </p>
            {item.incident_action && (
                <p>
                    {t(item.incident_action)}: {item.incident_title}
                </p>
            )}
        </>
    );
}

function SubmissionTime({ value }: { value: string }) {
    const t = useTranslations("ChangeRequests");
    const format = useFormat();
    return (
        <p className="fine">
            {t("submittedAt", { time: format.deviceTime(value) })}
        </p>
    );
}

function RequestDetail({
    id,
    tenantId,
    heading: Heading,
    onChanged,
}: {
    id: number;
    tenantId: number;
    heading: "h2" | "h3";
    onChanged: (
        action: Decision | null,
        forecastUpdate?: ForecastUpdateReceipt | null,
    ) => void;
}) {
    const t = useTranslations("ChangeRequests");
    const forecastUpdatesT = useTranslations("ForecastUpdates");
    const format = useFormat();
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
        heading.current?.focus();
    }, []);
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
    return (
        <section
            id={`request-${id}`}
            className="inbox-detail"
            aria-busy={pending}
        >
            <Heading className="inbox-detail-title" ref={heading} tabIndex={-1}>
                {t("details")}
            </Heading>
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
            {item && (
                <>
                    {item.reason && (
                        <p className="submission-reason">{item.reason}</p>
                    )}
                    {item.production_items.map((row) => (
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
                    ))}
                    {item.incident && (
                        <IncidentProposal
                            heading={proposalHeading}
                            incident={item.incident}
                            units={item.display_units}
                            pending={item.status === "pending"}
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
    const format = useFormat();
    const revertText = useRevertOutcomeText(units);
    const ValueHeading = Heading === "h3" ? "h4" : "h5";
    const evidenceTime = (value: string) => format.zonedTime(value, timezone);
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
                {evidenceTime(row.starts_at)} –{" "}
                {format.zonedClock(row.ends_at, timezone)}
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
    const words = useTranslations("CsvFile.words");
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

function IncidentProposal({
    heading: Heading,
    incident,
    units,
    pending,
    timezone,
}: {
    heading: ProposalHeading;
    incident: NonNullable<ChangeRequest["incident"]>;
    units: DisplayUnits;
    pending: boolean;
    timezone: string;
}) {
    const t = useTranslations("ChangeRequests");
    const format = useFormat();
    const label = useLabel();
    const before = incident.before;
    const proposed =
        incident.action === "create" || incident.action === "update"
            ? incident.values
            : before;
    const fields = [
        "title",
        "kind",
        "starts_at",
        "ends_at",
        "effect",
        "stations_out",
        "available_dc_mw",
        "notes",
    ] as const;
    const usedBy = (field: (typeof fields)[number]) => {
        const effect = EFFECT_FIELDS[field as keyof typeof EFFECT_FIELDS];
        return (
            !effect || before?.effect === effect || proposed?.effect === effect
        );
    };
    const show = (
        name: (typeof fields)[number],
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
            return format.zonedTime(value, timezone);
        if (name === "kind")
            return label("IncidentKind", value as IncidentKind);
        return value || MISSING;
    };
    return (
        <section className="proposal-comparison">
            <Heading>{t(incident.action)}</Heading>
            {pending &&
                (incident.action === "create" ||
                    incident.action === "update") &&
                (isPartial(proposed?.effect) ? (
                    <Notice>{t("partialImpact")}</Notice>
                ) : (
                    !proposed?.ends_at && <Notice>{t("openImpact")}</Notice>
                ))}
            {incident.action === "cancel" ? (
                <p>{t("cancel")}</p>
            ) : (
                <dl className="incident-proposal-values">
                    {fields.filter(usedBy).map((field) => {
                        const proposedValue =
                            field === "ends_at" && incident.action === "resolve"
                                ? incident.ends_at
                                : proposed?.[field];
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
                                    {before && (
                                        <span>
                                            <strong>
                                                {t("beforeChange")}:
                                            </strong>{" "}
                                            {show(field, before[field])}
                                        </span>
                                    )}
                                    <span>
                                        <strong>{t("proposed")}:</strong>{" "}
                                        {show(field, proposedValue)}
                                    </span>
                                </dd>
                            </div>
                        );
                    })}
                </dl>
            )}
        </section>
    );
}
