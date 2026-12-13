"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiList } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice, Tag } from "@/ui/ui";
import { Resource } from "@/ui/resource";
import { CandidateReview } from "./candidate-review";
import type { OutageRow } from "./model";
import type { Ceilings } from "./outage-editor";

type Candidate = components["schemas"]["OutageCandidate"];
type Decision = Exclude<Candidate["review_status"], "pending">;

const METERS = [
    "manual",
    "settlement_injection",
    "realtime_generation",
] as const;

function CandidateCard({
    candidate,
    timezone,
    action,
    review,
}: {
    candidate: Candidate;
    timezone: string;
    action?: ReactNode;
    review?: ReactNode;
}) {
    const t = useTranslations("OutageCandidates");
    const format = useFormat();
    const units = usePlantUnits();
    const title = useId();
    const meters = METERS.filter((source) =>
        candidate.meter_sources.includes(source),
    );
    const provisional = meters.includes("realtime_generation");
    const time = (value: string) => format.zonedTime(value, timezone);
    const comparison =
        candidate.comparison_start &&
        candidate.comparison_end &&
        candidate.compared_hours !== null
            ? t("comparisonCoverage", {
                  start: time(candidate.comparison_start),
                  end: time(candidate.comparison_end),
                  hours: format.computed(candidate.compared_hours),
              })
            : null;
    return (
        <article className="outage-candidate" aria-labelledby={title}>
            <div className="section-heading">
                <div>
                    <h4 id={title}>{t(`kinds.${candidate.kind}`)}</h4>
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
                        {provisional && <Tag>{t("provisional")}</Tag>}
                    </div>
                </div>
                {action}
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
            {comparison && <p className="fine">{comparison}</p>}
            <details open={review ? true : undefined}>
                <summary>{t("evidence")}</summary>
                <dl className="candidate-facts evidence-facts">
                    <div>
                        <dt>{t("lastObservation")}</dt>
                        <dd>{time(candidate.observed_through)}</dd>
                    </div>
                    {candidate.expected_lower_mwh !== null && (
                        <div>
                            <dt>{t("expectedLow")}</dt>
                            <dd>
                                {format.summary(
                                    candidate.expected_lower_mwh,
                                    units,
                                )}
                                &nbsp;{units.energy}
                            </dd>
                        </div>
                    )}
                    <div>
                        <dt>{t("productionSource")}</dt>
                        <dd>
                            {meters.length
                                ? meters
                                      .map((source) => t(`sources.${source}`))
                                      .join(" · ")
                                : t("sourceUnavailable")}
                        </dd>
                    </div>
                    <div>
                        <dt>{t("lastEvaluation")}</dt>
                        <dd>{time(candidate.evaluated_at)}</dd>
                    </div>
                </dl>
            </details>
            {review}
        </article>
    );
}

export function OutageCandidates({
    scope,
    timezone,
    direct,
    propose,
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
    propose: boolean;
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
    const format = useFormat();
    const title = useId();
    const section = useRef<HTMLElement>(null);
    const previouslyOpened = useRef(reviewId);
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
            ((page?.data_status === "available" ||
                page?.data_status === "recorded_outage") &&
                !visible?.length));
    useEffect(() => {
        const closed = previouslyOpened.current;
        previouslyOpened.current = reviewId;
        if (closed === null || reviewId !== null || receipt || !section.current)
            return;
        const button = section.current.querySelector<HTMLButtonElement>(
            `[data-review-id="${closed}"]`,
        );
        if (button && !button.disabled) button.focus();
        else section.current.querySelector("h3")?.focus();
    }, [reviewId, receipt]);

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
            onReview(null);
    }

    async function saved(candidate: Candidate) {
        replace(candidate);
        try {
            await onChanged();
        } finally {
            if (candidate.review_status !== "pending")
                setReceipt(candidate.review_status);
            onReview(null);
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
                            onClick={() => onReview(null)}
                        >
                            {outagesText("closeEditor")}
                        </button>
                    </>
                )}
            <Resource resource={resource} loading={t("loading")}>
                {(list) => (
                    <>
                        {list.data_status !== "available" && (
                            <p className="fine">
                                {t(`dataStatus.${list.data_status}`)}
                                {list.last_usable_at && (
                                    <>
                                        {" "}
                                        {t("lastUsable", {
                                            time: format.zonedTime(
                                                list.last_usable_at,
                                                timezone,
                                            ),
                                        })}
                                    </>
                                )}
                            </p>
                        )}
                        {(direct || propose) && !!visible?.length && (
                            <p className="fine">{t("comparisonHelp")}</p>
                        )}
                        {visible?.map((candidate) => (
                            <CandidateCard
                                key={candidate.id}
                                candidate={candidate}
                                timezone={timezone}
                                action={
                                    direct &&
                                    list.data_status !== "pending" &&
                                    candidate.review_status === "pending" &&
                                    reviewId !== candidate.id && (
                                        <button
                                            className="button secondary"
                                            type="button"
                                            data-review-id={candidate.id}
                                            disabled={
                                                locked || reviewId !== null
                                            }
                                            onClick={() => {
                                                setReceipt(undefined);
                                                onReview(candidate.id);
                                            }}
                                        >
                                            {t("review")}
                                        </button>
                                    )
                                }
                                review={
                                    reviewId === candidate.id && (
                                        <CandidateReview
                                            candidate={candidate}
                                            scope={scope}
                                            timezone={timezone}
                                            outages={outages}
                                            ceilings={ceilings}
                                            permitted={
                                                direct && !resource.denied
                                            }
                                            onClose={() => onReview(null)}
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
