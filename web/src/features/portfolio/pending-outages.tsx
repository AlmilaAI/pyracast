"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { cadence, useApiQuery } from "@/lib/api/query";
import { formatShortDate, plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { AppLink } from "@/ui/app-link";
import {
    classifyPendingOutages,
    COMPACT_PENDING_LIMIT,
    formatPendingPeriod,
    MARKET_TIMEZONE,
    mergePendingPages,
    msUntilNextMarketMidnight,
    nextPageNumber,
    pendingOutageHref,
    type ClassifiedPendingOutage,
    type PendingOutageItem,
} from "./pending-outages-model";
import "./pending-outages.css";

const PENDING_PATH = "/api/tenants/{tenant_id}/outage-acknowledgements/";

type ExtraPagesState = {
    baseUpdatedAt: number;
    items: PendingOutageItem[];
    nextPage: number | null;
    loading: boolean;
    error: boolean;
};

const EMPTY_EXTRA: ExtraPagesState = {
    baseUpdatedAt: 0,
    items: [],
    nextPage: null,
    loading: false,
    error: false,
};

function effectLabel(
    row: PendingOutageItem,
    t: ReturnType<typeof useTranslations<"PortfolioPendingOutages">>,
): string {
    if (row.effect === "plant_stopped") return t("fullStop");
    if (row.effect === "stations_out") {
        return t("stationsOut", { count: row.stations_out.length });
    }
    if (row.effect === "reduced_capacity") return t("reducedCapacity");
    if (row.effect === "grid_limit") return t("gridLimit");
    return t("unknownEffect");
}

function dayGroupLabel(
    entry: ClassifiedPendingOutage,
    locale: string,
    today: string,
    t: ReturnType<typeof useTranslations<"PortfolioPendingOutages">>,
): string {
    if (entry.dayGroup === "today") return t("today");
    if (entry.dayGroup === "tomorrow") return t("tomorrow");
    return formatShortDate(
        locale,
        entry.item.starts_at,
        MARKET_TIMEZONE,
        today,
    );
}

export function PendingOutagesStrip({ tenantId }: { tenantId: number }) {
    const t = useTranslations("PortfolioPendingOutages");
    const locale = useLocale();
    const format = useFormat();
    const headingId = useId();
    const [expanded, setExpanded] = useState(false);
    const [extra, setExtra] = useState<ExtraPagesState>(EMPTY_EXTRA);
    const [clockNow, setClockNow] = useState(() => new Date());
    const mountedRef = useRef(true);
    // Allows at most one automatic page-1 reload when pagination drifts between pages.
    const driftRepairedRef = useRef(false);

    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
        };
    }, []);

    useEffect(() => {
        const delay = msUntilNextMarketMidnight(clockNow);
        const timer = window.setTimeout(() => {
            setClockNow(new Date());
        }, delay);
        return () => window.clearTimeout(timer);
    }, [clockNow]);

    const pending = useApiQuery(
        PENDING_PATH,
        { path: { tenant_id: tenantId }, query: { scope: "pending" } },
        { poll: cadence.background },
    );

    if (pending.loading) {
        return (
            <section
                className="panel pending-outages pending-outages-loading"
                aria-label={t("heading")}
                aria-busy="true"
                data-pending-outages="loading"
            >
                <p className="fine">{t("loading")}</p>
            </section>
        );
    }

    const baseData = pending.data;
    const baseUpdatedAt = pending.updatedAt;
    const extraMatches = extra.baseUpdatedAt === baseUpdatedAt;
    const activeExtraItems = extraMatches ? extra.items : [];
    const activeNextPage = extraMatches
        ? extra.nextPage
        : nextPageNumber(baseData?.next ?? null);
    const loadingMore = extraMatches && extra.loading;
    const loadMoreError = extraMatches && extra.error;

    const allRows = baseData
        ? mergePendingPages(baseData.results, activeExtraItems)
        : [];
    const classified = classifyPendingOutages(allRows, clockNow);
    const totalCount = baseData
        ? Math.max(baseData.count, classified.length)
        : 0;

    if (!pending.error && (!baseData || totalCount === 0)) {
        return null;
    }

    const today = plantDay(MARKET_TIMEZONE, 0, clockNow);
    const visible = expanded
        ? classified
        : classified.slice(0, COMPACT_PENDING_LIMIT);
    const remainingCount = Math.max(0, totalCount - visible.length);

    async function loadNextPage() {
        if (!baseData || activeNextPage === null || loadingMore) return;
        const targetPage = activeNextPage;
        const snapshotUpdatedAt = baseUpdatedAt;
        const expectedCount = baseData.count;
        setExpanded(true);
        setExtra({
            baseUpdatedAt: snapshotUpdatedAt,
            items: activeExtraItems,
            nextPage: targetPage,
            loading: true,
            error: false,
        });
        try {
            const answer = await api.get(PENDING_PATH, {
                path: { tenant_id: tenantId },
                query: { scope: "pending", page: targetPage },
            });
            if (!mountedRef.current) return;
            const nextPage = nextPageNumber(answer.next);
            const combinedExtra = mergePendingPages(
                activeExtraItems,
                answer.results,
            );
            const combinedAll = mergePendingPages(
                baseData.results,
                combinedExtra,
            );
            const drifted =
                answer.count !== expectedCount ||
                (nextPage === null && combinedAll.length !== answer.count);
            if (drifted) {
                if (!driftRepairedRef.current) {
                    driftRepairedRef.current = true;
                    setExtra(EMPTY_EXTRA);
                    void pending.reload().catch(() => {});
                    return;
                }
                setExtra((current) => {
                    if (current.baseUpdatedAt !== snapshotUpdatedAt)
                        return current;
                    return { ...current, loading: false, error: true };
                });
                return;
            }
            driftRepairedRef.current = false;
            setExtra((current) => {
                if (current.baseUpdatedAt !== snapshotUpdatedAt) return current;
                return {
                    baseUpdatedAt: snapshotUpdatedAt,
                    items: mergePendingPages(current.items, answer.results),
                    nextPage,
                    loading: false,
                    error: false,
                };
            });
        } catch (error) {
            if (!mountedRef.current) return;
            if (
                error instanceof ApiError &&
                (error.status === 403 || error.status === 404)
            ) {
                // Immediately drop stale page-1 rows and revalidate page 1 on access denial.
                driftRepairedRef.current = false;
                setExtra(EMPTY_EXTRA);
                pending.discard();
                return;
            }
            setExtra((current) => {
                if (current.baseUpdatedAt !== snapshotUpdatedAt) return current;
                return { ...current, loading: false, error: true };
            });
        }
    }

    function handleRetryBase() {
        driftRepairedRef.current = false;
        setExtra(EMPTY_EXTRA);
        pending.retry();
    }

    function handleShowMore() {
        if (!expanded && classified.length > COMPACT_PENDING_LIMIT) {
            setExpanded(true);
            return;
        }
        if (activeNextPage !== null) {
            void loadNextPage();
        }
    }

    const hasRows = visible.length > 0;
    const stateAttr = pending.error ? "error" : "ready";

    return (
        <section
            className="panel pending-outages"
            aria-labelledby={headingId}
            data-pending-outages={stateAttr}
        >
            <div className="pending-outages-head">
                <h2 id={headingId} className="pending-outages-title">
                    {t("heading")}
                    {hasRows && (
                        <>
                            {" "}
                            <span
                                className="count"
                                data-pending-outages-count=""
                            >
                                {format.recorded(totalCount)}
                            </span>
                        </>
                    )}
                </h2>
            </div>

            {pending.error && (
                <div className="notice error" role="alert">
                    <p>{t("readFailed")}</p>
                    <button
                        type="button"
                        className="button secondary"
                        onClick={handleRetryBase}
                    >
                        {t("retry")}
                    </button>
                </div>
            )}

            {hasRows && (
                <ul className="pending-outages-list">
                    {visible.map((entry) => {
                        const { item } = entry;
                        const dayText = dayGroupLabel(entry, locale, today, t);
                        const periodText = formatPendingPeriod(
                            item,
                            locale,
                            today,
                            (time) => t("ongoingFrom", { time }),
                        );
                        const effectText = effectLabel(item, t);
                        const isStale = item.acknowledgement_status === "stale";
                        return (
                            <li
                                key={item.incident_id}
                                data-pending-day={entry.dayGroup}
                                data-pending-outage={item.incident_id}
                            >
                                <AppLink
                                    className="pending-outage-row"
                                    href={pendingOutageHref(tenantId, item)}
                                >
                                    <span className="pending-outage-main">
                                        <span className="pending-outage-day">
                                            {dayText}
                                        </span>{" "}
                                        <span aria-hidden="true">·</span>{" "}
                                        <strong>{item.plant_name}</strong>{" "}
                                        <span aria-hidden="true">·</span>{" "}
                                        <span className="pending-outage-period">
                                            {periodText}
                                        </span>{" "}
                                        <span aria-hidden="true">·</span>{" "}
                                        <span>{effectText}</span>
                                    </span>{" "}
                                    <strong
                                        className={
                                            isStale
                                                ? "pending-outage-status pending-outage-stale"
                                                : "pending-outage-status pending-outage-pending"
                                        }
                                        data-pending-status={
                                            item.acknowledgement_status
                                        }
                                    >
                                        {isStale
                                            ? t("statusStale")
                                            : t("statusPending")}
                                    </strong>
                                </AppLink>
                            </li>
                        );
                    })}
                </ul>
            )}

            {loadMoreError && (
                <div className="notice error" role="alert">
                    <p>{t("readFailed")}</p>
                    <button
                        type="button"
                        className="button secondary"
                        onClick={() => void loadNextPage()}
                    >
                        {t("retry")}
                    </button>
                </div>
            )}

            {hasRows && (remainingCount > 0 || expanded) && (
                <div className="pending-outages-actions">
                    {remainingCount > 0 &&
                        (!expanded || activeNextPage !== null) && (
                            <button
                                type="button"
                                className="text-button"
                                disabled={loadingMore}
                                onClick={handleShowMore}
                            >
                                {loadingMore
                                    ? t("loadingMore")
                                    : t("moreCount", {
                                          count: remainingCount,
                                      })}
                            </button>
                        )}
                    {expanded && classified.length > COMPACT_PENDING_LIMIT && (
                        <button
                            type="button"
                            className="text-button"
                            onClick={() => setExpanded(false)}
                        >
                            {t("showFewer")}
                        </button>
                    )}
                </div>
            )}
        </section>
    );
}
