"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiList } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { AppLink } from "@/ui/app-link";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice, Tag } from "@/ui/ui";
import { Resource } from "@/ui/resource";
import {
    CandidateReview,
    linkable,
    type CandidateDecision,
} from "./candidate-review";
import type { OutageRow } from "./model";
import type { Ceilings } from "./outage-editor";

type Candidate = components["schemas"]["OutageCandidate"];
type Decision = Exclude<Candidate["review_status"], "pending">;

function CandidateCard({
    candidate,
    timezone,
    canDecide,
    disabled,
    hasLink,
    outagesLoaded,
    hasCeilings,
    onChoose,
    review,
}: {
    candidate: Candidate;
    timezone: string;
    canDecide: boolean;
    disabled: boolean;
    hasLink: boolean;
    outagesLoaded: boolean;
    hasCeilings: boolean;
    onChoose: (decision: CandidateDecision) => void;
    review?: ReactNode;
}) {
    const t = useTranslations("OutageCandidates");
    const outagesText = useTranslations("Outages");
    const format = useFormat();
    const units = usePlantUnits();
    const title = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const hadLink = useRef(hasLink);
    useEffect(() => {
        const lostLink = hadLink.current && !hasLink;
        hadLink.current = hasLink;
        if (
            lostLink &&
            canDecide &&
            !review &&
            document.activeElement === document.body
        )
            heading.current?.focus();
    }, [hasLink, canDecide, review]);
    const time = (value: string) => format.zonedTime(value, timezone);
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
                        {t(`kinds.${candidate.kind}`)}
                    </h4>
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
                </div>
            </div>
            <dl className="candidate-facts">
                <div>
                    <dt>{t("start")}</dt>
                    <dd>{time(candidate.starts_at)}</dd>
                </div>
                <div>
                    <dt>{t("end")}</dt>
                    <dd>
                        {candidate.ends_at
                            ? time(candidate.ends_at)
                            : t("endUnknown")}
                    </dd>
                </div>
                <div>
                    <dt>{t("actual")}</dt>
                    <dd>
                        {format.summary(candidate.actual_mwh, units)}&nbsp;
                        {units.energy}
                    </dd>
                </div>
                <div>
                    <dt>{t("expected")}</dt>
                    <dd>
                        {format.summary(candidate.expected_mwh, units)}&nbsp;
                        {units.energy}
                    </dd>
                </div>
            </dl>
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
                                onClick={() => onChoose(action)}
                            >
                                {t(`actions.${action}`)}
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
    onChanged,
    onOutagesReload,
}: {
    scope: PlantScope;
    timezone: string;
    direct: boolean;
    locked: boolean;
    outages?: readonly OutageRow[];
    ceilings?: Ceilings;
    reviewId: number | null;
    onReview: (id: number | null) => void;
    onChanged: () => Promise<unknown>;
    onOutagesReload: () => Promise<unknown>;
}) {
    const t = useTranslations("OutageCandidates");
    const outagesText = useTranslations("Outages");
    const workspaceText = useTranslations("PlantWorkspace");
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
        (row) => row.review_status === "pending" || row.id === reviewId,
    );
    const canHide =
        reviewId === null &&
        !receipt &&
        ((resource.loading && !resource.answered) ||
            (!!page &&
                page.data_status !== "missing_production" &&
                !visible?.length));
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
            next.results.some((row) => row.id === reviewId)
        )
            closeReview();
    }

    async function saved(candidate: Candidate) {
        replace(candidate);
        try {
            await onChanged();
        } finally {
            if (candidate.review_status !== "pending")
                setReceipt(candidate.review_status);
            closeReview();
        }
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
                            {outagesText("closeEditor")}
                        </button>
                    </>
                )}
            <Resource resource={resource} loading={t("loading")}>
                {(list) => (
                    <>
                        {list.data_status === "missing_production" && (
                            <p className="fine">
                                {t("dataStatus.missing_production")}{" "}
                                <AppLink
                                    href={routes.plant(
                                        scope.tenant_id,
                                        scope.region_id,
                                        "production",
                                    )}
                                >
                                    {workspaceText("production")}
                                </AppLink>
                            </p>
                        )}
                        {visible?.map((candidate) => (
                            <CandidateCard
                                key={candidate.id}
                                candidate={candidate}
                                timezone={timezone}
                                canDecide={
                                    direct &&
                                    list.data_status !== "pending" &&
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
