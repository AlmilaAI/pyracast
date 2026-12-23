"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { cadence, useApiList } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { AppLink } from "@/ui/app-link";
import { AsyncButton } from "@/ui/form";
import { useAnnounce } from "@/ui/live-region";
import { Notice, Tag } from "@/ui/ui";
import { Resource } from "@/ui/resource";
import {
    CandidateReview,
    decisionText,
    linkable,
    type AskedCandidate,
    type CandidateDecision,
} from "./candidate-review";
import type { FoundStop, OutageRow } from "./model";
import type { Ceilings } from "./outage-editor";

type Candidate = components["schemas"]["OutageCandidate"];
type Decision = Exclude<Candidate["review_status"], "pending">;

const ANSWER_SHOWN_DAYS = 7;

function saidRunning(candidate: Candidate) {
    return (
        candidate.kind === "full_stop" && candidate.review_status === "rejected"
    );
}

function answeredRecently(candidate: Candidate, timezone: string) {
    return (
        saidRunning(candidate) &&
        !!candidate.reviewed_at &&
        plantDay(timezone, 0, new Date(candidate.reviewed_at)) >
            plantDay(timezone, -ANSWER_SHOWN_DAYS)
    );
}

function dropPercent(actualMwh: number, expectedMwh: number): number | null {
    if (expectedMwh <= 0) return null;
    return Math.round(
        Math.max(0, Math.min(1, 1 - actualMwh / expectedMwh)) * 100,
    );
}

function CandidateCard({
    candidate,
    timezone,
    canDecide,
    disabled,
    hasLink,
    outagesLoaded,
    hasCeilings,
    onChoose,
    onReport,
    onTakeBack,
    review,
}: {
    candidate: AskedCandidate;
    timezone: string;
    canDecide: boolean;
    disabled: boolean;
    hasLink: boolean;
    outagesLoaded: boolean;
    hasCeilings: boolean;
    onChoose: (decision: CandidateDecision) => void;
    onReport?: () => void;
    onTakeBack?: () => Promise<void>;
    review?: ReactNode;
}) {
    const t = useTranslations("OutageCandidates");
    const outagesText = useTranslations("Outages");
    const format = useFormat();
    const title = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const focusedAction = useRef<CandidateDecision | null>(null);
    useEffect(() => {
        const owned = focusedAction.current;
        if (!owned) return;
        if (review) {
            focusedAction.current = null;
            return;
        }
        const present = canDecide && (owned !== "link" || hasLink);
        if (!present) {
            focusedAction.current = null;
            if (
                !document.activeElement ||
                document.activeElement === document.body
            )
                heading.current?.focus();
        }
    }, [hasLink, canDecide, review]);
    const time = (value: string) => format.time(value, timezone);
    const stopped = candidate.kind === "full_stop";
    const pending = candidate.review_status === "pending";
    const endedStop = stopped && pending && candidate.ends_at;
    const drop = stopped
        ? null
        : dropPercent(candidate.actual_mwh, candidate.expected_mwh);
    const actions = (["confirm", "link", "reject"] as const).filter(
        (action) => action !== "link" || hasLink,
    );
    return (
        <article className="outage-candidate" aria-labelledby={title}>
            <div className="section-heading">
                <div>
                    <h4
                        id={title}
                        ref={heading}
                        tabIndex={-1}
                        data-candidate-heading={candidate.id}
                    >
                        {endedStop
                            ? t("stopNoticeEnded", {
                                  period: format.period(
                                      candidate.starts_at,
                                      endedStop,
                                      timezone,
                                  ),
                              })
                            : t(`kinds.${candidate.kind}`)}
                    </h4>
                    {!stopped && (
                        <div className="tags">
                            <Tag
                                tone={
                                    candidate.priority === "red"
                                        ? "danger"
                                        : "warning"
                                }
                            >
                                {t(`priorities.${candidate.priority}`)}
                            </Tag>
                            <Tag
                                tone={
                                    candidate.status === "stale"
                                        ? "warning"
                                        : "neutral"
                                }
                            >
                                {t(`states.${candidate.status}`)}
                            </Tag>
                        </div>
                    )}
                </div>
            </div>
            {!endedStop && (
                <dl className="candidate-facts">
                    <div>
                        <dt>{t("start")}</dt>
                        <dd>{time(candidate.starts_at)}</dd>
                    </div>
                    {stopped && !candidate.ends_at ? (
                        <div>
                            <dt>{t("endAtLeast")}</dt>
                            <dd>{time(candidate.observed_through)}</dd>
                        </div>
                    ) : (
                        candidate.status !== "ongoing" && (
                            <div>
                                <dt>{t("end")}</dt>
                                <dd>
                                    {candidate.ends_at
                                        ? time(candidate.ends_at)
                                        : t("endUnknown")}
                                </dd>
                            </div>
                        )
                    )}
                </dl>
            )}
            {stopped && pending && !endedStop && <p>{t("stopQuestion")}</p>}
            {saidRunning(candidate) && !review && (
                <>
                    <p>
                        {t("decisions.running")} {t("runningEffect")}
                    </p>
                    {onTakeBack && (
                        <AsyncButton
                            variant="secondary"
                            disabled={disabled}
                            onClick={onTakeBack}
                        >
                            {t("takeBack")}
                        </AsyncButton>
                    )}
                </>
            )}
            {drop !== null && <p>{t("belowExpected", { percent: drop })}</p>}
            {canDecide && !review && (
                <>
                    <div className="button-group">
                        {actions.map((action) => (
                            <button
                                key={action}
                                className="button secondary"
                                type="button"
                                data-candidate-id={candidate.id}
                                data-candidate-action={action}
                                disabled={
                                    disabled ||
                                    (action === "confirm" && !hasCeilings)
                                }
                                onFocus={() => {
                                    focusedAction.current = action;
                                }}
                                onBlur={() => {
                                    if (focusedAction.current === action)
                                        focusedAction.current = null;
                                }}
                                onClick={() => onChoose(action)}
                            >
                                {t(
                                    `actions.${decisionText(candidate.kind, action)}`,
                                )}
                            </button>
                        ))}
                    </div>
                    {!hasCeilings && (
                        <p className="fine">
                            {outagesText("configurationRequired")}
                        </p>
                    )}
                    {!outagesLoaded && (
                        <p className="fine">{t("outagesUnavailable")}</p>
                    )}
                </>
            )}
            {onReport && (
                <button
                    className="button secondary"
                    type="button"
                    data-opens="found-stop"
                    data-outage={candidate.id}
                    disabled={disabled}
                    onClick={onReport}
                >
                    {outagesText("reportOutage")}
                </button>
            )}
            {review}
        </article>
    );
}

export function OutageCandidates({
    scope,
    timezone,
    direct,
    locked,
    outages,
    ceilings,
    reviewId,
    onReview,
    onReport,
    onChanged,
    onOutagesReload,
    onVisibleChange,
}: {
    scope: PlantScope;
    timezone: string;
    direct: boolean;
    locked: boolean;
    outages?: readonly OutageRow[];
    ceilings?: Ceilings;
    reviewId: number | null;
    onReview: (id: number | null) => void;
    // Opens the outage form with a full stop, for a member who may propose one.
    onReport?: (stop: FoundStop) => void;
    onChanged: () => Promise<unknown>;
    onOutagesReload: () => Promise<unknown>;
    onVisibleChange?: (shown: boolean) => void;
}) {
    const t = useTranslations("OutageCandidates");
    const announce = useAnnounce();
    const title = useId();
    const section = useRef<HTMLElement>(null);
    const [reviewDecision, setReviewDecision] =
        useState<CandidateDecision | null>(null);
    const previouslyOpened = useRef<{
        id: number;
        decision: CandidateDecision;
    } | null>(null);
    const [receipt, setReceipt] = useState<Decision>();
    const resource = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/",
        { path: scope },
        {
            poll: cadence.background,
            pauseAutomaticRefresh: locked || reviewId !== null,
        },
    );
    const page = resource.data;
    const visible = page?.results.filter(
        (row): row is AskedCandidate =>
            row.kind !== "persistent_derating" &&
            (row.review_status === "pending" ||
                row.id === reviewId ||
                answeredRecently(row, timezone)),
    );
    const canHide =
        reviewId === null &&
        !receipt &&
        ((resource.loading && !resource.answered) ||
            (!!page &&
                page.data_status !== "missing_production" &&
                !visible?.length));
    const shown = !canHide;
    useEffect(() => {
        onVisibleChange?.(shown);
    }, [onVisibleChange, shown]);
    useEffect(() => () => onVisibleChange?.(false), [onVisibleChange]);
    const scanStatus =
        page?.data_status === "missing_production"
            ? t("dataStatus.missing_production")
            : undefined;
    useEffect(() => {
        if (scanStatus) announce(scanStatus);
    }, [announce, scanStatus]);
    useEffect(() => {
        const current =
            reviewId !== null && reviewDecision !== null
                ? { id: reviewId, decision: reviewDecision }
                : null;
        const closed = previouslyOpened.current;
        previouslyOpened.current = current;
        if (!closed || current || receipt || !section.current) return;
        const targets = [
            section.current.querySelector<HTMLElement>(
                `[data-candidate-id="${closed.id}"][data-candidate-action="${closed.decision}"]`,
            ),
            section.current.querySelector<HTMLElement>(
                `[data-candidate-id="${closed.id}"]`,
            ),
            section.current.querySelector<HTMLElement>(
                `[data-candidate-heading="${closed.id}"]`,
            ),
            section.current.querySelector<HTMLElement>("h3"),
        ];
        for (const target of targets) {
            if (!target) continue;
            if (target instanceof HTMLButtonElement && target.disabled)
                continue;
            target.focus();
            if (document.activeElement === target) return;
        }
    }, [reviewId, reviewDecision, receipt]);

    const reportable = (candidate: Candidate) =>
        !!onReport &&
        candidate.kind === "full_stop" &&
        candidate.review_status === "pending";

    function closeReview() {
        setReviewDecision(null);
        onReview(null);
    }

    function replace(candidate: Candidate) {
        if (!page) return;
        resource.replace({
            ...page,
            results: page.results.map((row) =>
                row.id === candidate.id && row.revision <= candidate.revision
                    ? candidate
                    : row,
            ),
        });
    }

    async function reloadAfterRefusal() {
        const [next] = await Promise.all([
            resource.reload(),
            onOutagesReload(),
        ]);
        if (
            next.data_status === "pending" &&
            next.results.some(
                (row) => row.id === reviewId && row.kind !== "full_stop",
            )
        )
            closeReview();
    }

    async function saved(candidate: Candidate) {
        replace(candidate);
        try {
            await onChanged();
        } finally {
            // An answer that can be taken back stays on its own card.
            if (
                candidate.review_status !== "pending" &&
                !saidRunning(candidate)
            )
                setReceipt(candidate.review_status);
            closeReview();
        }
    }

    async function takeBack(candidate: Candidate) {
        try {
            replace(
                await api.post(
                    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outage-candidates/{candidate_id}/take-back/",
                    {
                        path: { ...scope, candidate_id: candidate.id },
                        body: { expected_revision: candidate.revision },
                    },
                ),
            );
        } catch (error) {
            void resource.reload().catch(() => {});
            throw error;
        }
        section.current
            ?.querySelector<HTMLElement>(
                `[data-candidate-heading="${candidate.id}"]`,
            )
            ?.focus();
        await onChanged();
    }

    if (canHide) return null;
    return (
        <section
            ref={section}
            className="outage-candidates"
            aria-labelledby={title}
        >
            <h3 id={title} tabIndex={-1}>
                {t("heading")}
            </h3>
            {receipt && <Notice focus>{t(`decisions.${receipt}`)}</Notice>}
            {reviewId !== null &&
                !visible?.some((candidate) => candidate.id === reviewId) && (
                    <>
                        <Notice focus>{t("candidateUnavailable")}</Notice>
                        <button
                            className="button secondary"
                            type="button"
                            onClick={closeReview}
                        >
                            {t("closeUnavailable")}
                        </button>
                    </>
                )}
            <Resource resource={resource} loading={t("loading")}>
                {(list) => (
                    <>
                        {scanStatus && (
                            <p className="fine">
                                {scanStatus}{" "}
                                <AppLink
                                    href={routes.plant(
                                        scope.tenant_id,
                                        scope.region_id,
                                        "production",
                                    )}
                                >
                                    {t("addProductionData")}
                                </AppLink>
                            </p>
                        )}
                        {!direct &&
                            visible?.some(
                                (row) =>
                                    row.review_status === "pending" &&
                                    !reportable(row),
                            ) && (
                                <p className="fine">
                                    {t("administratorAnswers")}
                                </p>
                            )}
                        {visible?.map((candidate) => (
                            <CandidateCard
                                key={candidate.id}
                                candidate={candidate}
                                timezone={timezone}
                                canDecide={
                                    direct &&
                                    (candidate.kind === "full_stop" ||
                                        list.data_status !== "pending") &&
                                    candidate.review_status === "pending"
                                }
                                disabled={locked || reviewId !== null}
                                hasLink={
                                    linkable(candidate, outages ?? []).length >
                                    0
                                }
                                outagesLoaded={outages !== undefined}
                                hasCeilings={!!ceilings}
                                onChoose={(decision) => {
                                    setReceipt(undefined);
                                    setReviewDecision(decision);
                                    onReview(candidate.id);
                                }}
                                onReport={
                                    onReport && reportable(candidate)
                                        ? () => onReport(candidate)
                                        : undefined
                                }
                                onTakeBack={
                                    direct
                                        ? () => takeBack(candidate)
                                        : undefined
                                }
                                review={
                                    reviewId === candidate.id &&
                                    reviewDecision !== null && (
                                        <CandidateReview
                                            candidate={candidate}
                                            decision={reviewDecision}
                                            scope={scope}
                                            timezone={timezone}
                                            outages={outages}
                                            ceilings={ceilings}
                                            permitted={
                                                direct && !resource.denied
                                            }
                                            onClose={closeReview}
                                            onCurrent={replace}
                                            onReload={reloadAfterRefusal}
                                            onSaved={saved}
                                        />
                                    )
                                }
                            />
                        ))}
                    </>
                )}
            </Resource>
        </section>
    );
}
