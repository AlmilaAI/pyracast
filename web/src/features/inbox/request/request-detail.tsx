"use client";
import { useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { useApiQuery } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { isQuarterInterval } from "@/lib/production";
import type { components } from "@/lib/schema";
import { useWorkspaceMembership } from "@/features/workspace/workspace-shell";
import type { LargeUpdateConfirmation } from "@/ui/forecast-update-feedback";
import { UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { StatusTag } from "@/ui/vocabulary";
import { useCanManageWorkspace } from "@/ui/workspace-access";
import {
    sendDecision,
    useDecision,
    type Decision,
    type OnDecided,
} from "./decision";
import { IncidentProposal } from "./incident-proposal";
import { ProductionProposal } from "./production-proposal";
import { QuarterProductionReview } from "./quarter-production-review";
import {
    RequestByline,
    RequestSummary,
    useRequestTitle,
} from "./request-summary";
import { ReviewDecision } from "./review-decision";
import styles from "./quarter-review.module.css";

type ChangeRequest = components["schemas"]["ChangeRequestOutput"];

function largeForecastUpdate(item: ChangeRequest) {
    const impact = item.forecast_update_impact;
    return item.status === "pending" && impact && impact.changed_days > 31
        ? impact
        : null;
}

function LargeUpdateNotice({ impact }: { impact: LargeUpdateConfirmation }) {
    const t = useTranslations("ForecastUpdates");
    const format = useFormat();
    return (
        <Notice>
            {t("largeUpdateConfirm", {
                count: impact.changed_days,
                first: format.day(impact.first_date),
                last: format.day(impact.last_date),
            })}
        </Notice>
    );
}

function LinkedRequestHeading({
    item,
    manage,
}: {
    item: ChangeRequest;
    manage: boolean;
}) {
    const requestTitle = useRequestTitle();
    return (
        <div className={styles.meta}>
            <div className="section-heading">
                <div>
                    <p className="eyebrow">{item.plant_name}</p>
                    <h3>{requestTitle(item)}</h3>
                </div>
                {(!manage || item.status !== "pending") && (
                    <StatusTag
                        group="ChangeRequestStatus"
                        value={item.status}
                    />
                )}
            </div>
            <RequestByline item={item} named={manage} />
            <RequestSummary item={item} />
        </div>
    );
}

function Proposals({
    item,
    heading,
}: {
    item: ChangeRequest;
    heading: "h3" | "h4";
}) {
    const shown = { units: item.display_units, timezone: item.timezone };
    const closed = item.status === "approved" || item.status === "rejected";
    return (
        <>
            {item.production_items.some(isQuarterInterval) ? (
                <QuarterProductionReview
                    items={item.production_items}
                    {...shown}
                />
            ) : (
                item.production_items.map((row) => (
                    <ProductionProposal
                        key={row.id}
                        heading={heading}
                        row={row}
                        closed={closed}
                        {...shown}
                    />
                ))
            )}
            {item.incident && (
                <IncidentProposal
                    incident={item.incident}
                    showImpact={
                        item.status === "pending" && !largeForecastUpdate(item)
                    }
                    {...shown}
                />
            )}
        </>
    );
}

export function RequestDetail({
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
    onChanged: OnDecided;
}) {
    const t = useTranslations("ChangeRequests");
    const member = useWorkspaceMembership();
    const manage = useCanManageWorkspace();
    const path = { tenant_id: tenantId, request_id: id };
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/change-requests/{request_id}/",
        { path },
    );
    const item = resource.data;
    const decision = useDecision(path, resource.reload, onChanged);
    const { answer, unanswered } = decision;
    const pending = answer.status === "awaited";
    const heading = useRef<HTMLHeadingElement>(null);
    useEffect(() => {
        if (focusHeading) heading.current?.focus();
    }, [focusHeading]);
    const receipt = useRef(false);
    const unreadDecision =
        !!member && !!item?.unread && item.status !== "pending";
    useEffect(() => {
        if (!unreadDecision || receipt.current) return;
        // Opening one's own decision is the read receipt; a failed post leaves the manual button.
        receipt.current = true;
        sendDecision(
            { tenant_id: tenantId, request_id: id },
            { action: "seen", body: null },
        ).then(
            () => onChanged(null),
            () => {},
        );
    }, [unreadDecision, tenantId, id, onChanged]);
    const reviewBlocked =
        !!item?.review_fingerprint &&
        item.review_fingerprint === decision.refusedReview;
    const rejectable =
        manage && !!item?.can_review && item.status === "pending";
    const approval: Decision | null =
        rejectable &&
        !!item.review_fingerprint &&
        !pending &&
        !item.conflict &&
        !reviewBlocked &&
        !resource.error
            ? {
                  action: "approve",
                  body: { review_fingerprint: item.review_fingerprint },
              }
            : null;
    // The rejection form tells its own outcome while it is shown; the detail tells every other one.
    const told = (action: Decision["action"]) =>
        action !== "reject" || !rejectable;
    const largeUpdate = item && largeForecastUpdate(item);
    const decisionButton = (action: "withdraw" | "seen", text: string) => (
        <button
            className="button secondary"
            disabled={pending}
            onClick={() => {
                void decision.decide({ action, body: null }).catch(() => {});
            }}
        >
            {text}
        </button>
    );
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
                <LinkedRequestHeading item={item} manage={manage} />
            )}
            {resource.loading && <p role="status">{t("loading")}</p>}
            {resource.error && <Notice error>{resource.error}</Notice>}
            {answer.status === "refused" && told(answer.action) && (
                <WriteFailure error={answer.error} />
            )}
            {unanswered && told(unanswered.action) && (
                <UnconfirmedNotice
                    repeatable={!!approval && decision.repeats(approval)}
                />
            )}
            {item && (
                <>
                    {item.reason && (
                        <p className="submission-reason">{item.reason}</p>
                    )}
                    <Proposals
                        item={item}
                        heading={Heading === "h2" ? "h3" : "h4"}
                    />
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
            {(reviewBlocked ||
                !!item?.conflict ||
                !!resource.error ||
                !!unanswered) && (
                <button
                    className="button secondary"
                    disabled={pending}
                    onClick={decision.readAgain}
                >
                    {t("refreshDetails")}
                </button>
            )}
            {item?.reviewed_by &&
                (item.status === "approved" || item.status === "rejected") && (
                    <p>{t("decidedBy", { name: item.reviewed_by.name })}</p>
                )}
            {largeUpdate && <LargeUpdateNotice impact={largeUpdate} />}
            <ReviewDecision
                decision={decision}
                rejectable={rejectable}
                approval={approval}
            />
            {member &&
                item?.can_withdraw &&
                decisionButton("withdraw", t("withdraw"))}
            {unreadDecision && decisionButton("seen", t("markSeen"))}
        </section>
    );
}
