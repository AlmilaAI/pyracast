"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { cadence, useApiQuery } from "@/lib/api/query";
import { MISSING } from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { PlantUnits, usePlantUnits } from "@/ui/plant-units";
import { SkeletonRows } from "@/ui/skeleton";
import { RefreshFailed, Tag } from "@/ui/ui";
import {
    isGateOpenAt,
    nextGateTransitionMs,
    normalizeCause,
    resolveMarketClock,
    type MarketClockCause,
    type MarketClockData,
    type MarketClockGates,
    type MarketClockHour,
} from "./market-clock-model";

const MARKET_CLOCK_PATH =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/market-clock/";

function useGateClock(data: MarketClockData | undefined): number {
    const [nowMs, setNowMs] = useState(() => Date.now());
    useEffect(() => {
        if (!data) return;
        let timer: ReturnType<typeof setTimeout> | undefined;
        const schedule = () => {
            if (timer) clearTimeout(timer);
            const current = Date.now();
            setNowMs(current);
            if (document.visibilityState === "hidden") return;
            const next = nextGateTransitionMs(data, current);
            if (next === null) return;
            const delay = Math.min(
                Math.max(next - current + 100, 100),
                86_400_000,
            );
            timer = setTimeout(schedule, delay);
        };
        schedule();
        const onVisibility = () => {
            if (document.visibilityState === "visible") schedule();
            else if (timer) clearTimeout(timer);
        };
        document.addEventListener("visibilitychange", onVisibility);
        return () => {
            if (timer) clearTimeout(timer);
            document.removeEventListener("visibilitychange", onVisibility);
        };
    }, [data]);
    return nowMs;
}

function GateBadges({
    gates,
    nowMs,
}: {
    gates: MarketClockGates | null;
    nowMs: number;
}) {
    const t = useTranslations("MarketClock");
    const format = useFormat();
    if (!gates) return null;
    const entries = [
        { key: "gop" as const, gate: gates.gop },
        { key: "kgup" as const, gate: gates.kgup },
        { key: "lastPlan" as const, gate: gates.last_plan_update },
    ];
    return (
        <>
            <ul className="mc-gates" aria-label={t("gatesLabel")}>
                {entries.map(({ key, gate }) => {
                    const open = isGateOpenAt(gate.open, gate.closes_at, nowMs);
                    return (
                        <li
                            key={key}
                            className={`mc-gate ${open ? "mc-gate-open" : "mc-gate-closed"}`}
                            data-gate={key}
                            data-open={open ? "true" : "false"}
                        >
                            <strong>{t(`gates.${key}`)}</strong>
                            <span>
                                {format.clock(gate.closes_at, gates.timezone)}
                            </span>
                            <span>{t(open ? "gateOpen" : "gateClosed")}</span>
                        </li>
                    );
                })}
            </ul>
            {!gates.standard_schedule && (
                <p className="fine">{t("nonStandardSchedule")}</p>
            )}
        </>
    );
}

function CauseLabel({ cause }: { cause: MarketClockCause | null }) {
    const t = useTranslations("MarketClock");
    if (!cause) return <span className="mc-cause mc-muted">{MISSING}</span>;
    return <span className="mc-cause">{t(`causes.${cause}`)}</span>;
}

function DeltaCell({ value }: { value: number | null }) {
    const format = useFormat();
    const units = usePlantUnits();
    if (value === null) {
        return <span className="mc-num mc-muted">{MISSING}</span>;
    }
    const tone =
        value > 0 ? "mc-delta-up" : value < 0 ? "mc-delta-down" : "mc-muted";
    return (
        <span className={`mc-num ${tone}`}>
            {format.signedHourly(value, units)}
        </span>
    );
}

function HourRow({
    hour,
    timezone,
    gateTimezone,
    nowMs,
    isTopMover,
}: {
    hour: MarketClockHour;
    timezone: string;
    gateTimezone: string;
    nowMs: number;
    isTopMover: boolean;
}) {
    const t = useTranslations("MarketClock");
    const format = useFormat();
    const units = usePlantUnits();
    const cause = normalizeCause(hour.cause);
    const closeClock = format.clock(hour.plan_update_closes_at, gateTimezone);
    const open = isGateOpenAt(
        hour.plan_update_open,
        hour.plan_update_closes_at,
        nowMs,
    );
    return (
        <li
            className={`mc-row${isTopMover ? " mc-row-top" : ""}`}
            data-market-clock-hour={hour.start}
        >
            <span>
                <time dateTime={hour.start}>
                    {format.clock(hour.start, timezone)}
                </time>
            </span>
            <span className="mc-num mc-muted">
                {hour.morning_mwh === null
                    ? MISSING
                    : format.hourly(hour.morning_mwh, units)}
            </span>
            <span className="mc-num mc-latest">
                {hour.latest_mwh === null
                    ? MISSING
                    : format.hourly(hour.latest_mwh, units)}
            </span>
            <DeltaCell value={hour.delta_mwh} />
            <span className="mc-col-cause">
                <CauseLabel cause={cause} />
            </span>
            <span className="mc-col-h30">
                <span
                    className={`mc-h30 ${open ? "mc-h30-open" : "mc-h30-closed"}`}
                    data-h30-open={open ? "true" : "false"}
                >
                    {t("h30Badge", {
                        time: closeClock,
                        state: t(open ? "gateOpen" : "gateClosed"),
                    })}
                </span>
            </span>
        </li>
    );
}

function SnapshotMeta({ data }: { data: MarketClockData }) {
    const t = useTranslations("MarketClock");
    const format = useFormat();
    const latestTime = data.latest?.updated_at ?? data.latest?.issued_at;
    const morningTime = data.morning?.updated_at ?? data.morning?.issued_at;
    const parts = [
        morningTime
            ? t("morningStamp", {
                  time: format.clock(morningTime, data.timezone),
              })
            : t("noMorningStamp"),
        latestTime
            ? t("latestStamp", {
                  time: format.clock(latestTime, data.timezone),
              })
            : null,
        t("verifiedAt", {
            time: format.clock(data.as_of, data.timezone),
        }),
    ].filter(Boolean);
    return <p className="mc-meta">{parts.join(" · ")}</p>;
}

function ReadySummaryText({
    hasMissingMorning,
    changedCount,
    missingDeltaCount,
    totalText,
    totalPartial,
}: {
    hasMissingMorning: boolean;
    changedCount: number;
    missingDeltaCount: number;
    totalText: string;
    totalPartial: boolean;
}) {
    const t = useTranslations("MarketClock");
    if (hasMissingMorning) return <>{t("missingMorningSummary")}</>;
    if (changedCount === 0 && missingDeltaCount === 0) {
        return <>{t("unchangedSummary")}</>;
    }
    if (totalPartial) {
        return (
            <>
                {t("partialMovedSummary", {
                    count: changedCount,
                    delta: totalText,
                    missing: missingDeltaCount,
                })}
            </>
        );
    }
    return (
        <>
            {t("movedSummary", {
                count: changedCount,
                delta: totalText,
            })}
        </>
    );
}

function ReadyDelta({
    data,
    visibleHours,
    hiddenCount,
    hiddenHasSmallChanges,
    changedCount,
    missingDeltaCount,
    totalDeltaMwh,
    totalPartial,
    topMoverStarts,
    hasMissingMorning,
    nowMs,
}: {
    data: MarketClockData;
    visibleHours: readonly MarketClockHour[];
    hiddenCount: number;
    hiddenHasSmallChanges: boolean;
    changedCount: number;
    missingDeltaCount: number;
    totalDeltaMwh: number | null;
    totalPartial: boolean;
    topMoverStarts: ReadonlySet<string>;
    hasMissingMorning: boolean;
    nowMs: number;
}) {
    const t = useTranslations("MarketClock");
    const format = useFormat();
    const [showAll, setShowAll] = useState(false);
    const listId = useId();
    const units = data.display_units;
    const dayCause = normalizeCause(data.cause);
    const gateTimezone = data.gates?.timezone ?? data.timezone;
    const shownHours = showAll ? data.hours : visibleHours;
    const totalText =
        totalDeltaMwh === null
            ? MISSING
            : `${format.signed(
                  totalDeltaMwh * units.scale,
                  units.summary_decimals,
              )} ${units.energy}`;

    return (
        <PlantUnits value={units}>
            <div className="mc-head">
                <div>
                    <h3>{t("title")}</h3>
                    <SnapshotMeta data={data} />
                </div>
                {dayCause && (
                    <Tag
                        tone={dayCause === "unchanged" ? "neutral" : "warning"}
                    >
                        {t(`causes.${dayCause}`)}
                    </Tag>
                )}
            </div>
            <GateBadges gates={data.gates} nowMs={nowMs} />
            <p className="mc-summary">
                <ReadySummaryText
                    hasMissingMorning={hasMissingMorning}
                    changedCount={changedCount}
                    missingDeltaCount={missingDeltaCount}
                    totalText={totalText}
                    totalPartial={totalPartial}
                />
            </p>
            {shownHours.length > 0 && (
                <ul className="mc-list" id={listId}>
                    <li className="mc-row mc-row-head" aria-hidden="true">
                        <span>{t("columns.hour")}</span>
                        <span className="mc-num">
                            {t("columns.morning", { unit: units.energy })}
                        </span>
                        <span className="mc-num">
                            {t("columns.latest", { unit: units.energy })}
                        </span>
                        <span className="mc-num">{t("columns.delta")}</span>
                        <span className="mc-col-meta">
                            {t("columns.cause")}
                        </span>
                        <span className="mc-col-meta">{t("columns.h30")}</span>
                    </li>
                    {shownHours.map((hour) => (
                        <HourRow
                            key={hour.start}
                            hour={hour}
                            timezone={data.timezone}
                            gateTimezone={gateTimezone}
                            nowMs={nowMs}
                            isTopMover={topMoverStarts.has(hour.start)}
                        />
                    ))}
                </ul>
            )}
            {hiddenCount > 0 && (
                <div className="mc-toggle">
                    <button
                        type="button"
                        className="text-button"
                        aria-expanded={showAll}
                        aria-controls={listId}
                        onClick={() => setShowAll((open) => !open)}
                    >
                        {showAll
                            ? t("hideUnchanged")
                            : t(
                                  hiddenHasSmallChanges
                                      ? "showRemaining"
                                      : "showUnchanged",
                                  { count: hiddenCount },
                              )}
                    </button>
                </div>
            )}
        </PlantUnits>
    );
}

export function MarketClockDelta({
    scope,
    date,
    timezone,
}: {
    scope: PlantScope;
    date: string;
    timezone: string;
}) {
    const t = useTranslations("MarketClock");
    const common = useTranslations("Common");
    const format = useFormat();
    const today = plantDay(timezone);
    const resource = useApiQuery(
        MARKET_CLOCK_PATH,
        { path: scope, query: { date } },
        { poll: date >= today ? cadence.steady : false },
    );
    const nowMs = useGateClock(resource.data);
    const state = resolveMarketClock(resource);

    if (state.status === "loading") {
        return (
            <section
                className="panel mc-panel"
                aria-label={t("title")}
                data-market-clock="loading"
            >
                <SkeletonRows variant="clock-delta" label={t("loading")} />
            </section>
        );
    }

    if (state.status === "error") {
        return (
            <section
                className="panel mc-panel"
                aria-label={t("title")}
                data-market-clock="error"
            >
                <div className="mc-head">
                    <h3>{t("title")}</h3>
                </div>
                <div className="notice error" role="alert">
                    <p>{state.message || t("loadFailed")}</p>
                    <button
                        type="button"
                        className="button secondary"
                        onClick={state.retry}
                    >
                        {common("retry")}
                    </button>
                </div>
            </section>
        );
    }

    if (state.status === "unavailable") {
        return (
            <section
                className="panel mc-panel"
                aria-label={t("title")}
                data-market-clock="unavailable"
            >
                <RefreshFailed resource={resource} />
                <div className="mc-head">
                    <h3>{t("title")}</h3>
                </div>
                <p className="fine">
                    {state.reason === "forecasts_off" && state.forecastsOffSince
                        ? t("unavailable.forecasts_off_since", {
                              day: format.weekdayDay(
                                  state.forecastsOffSince,
                                  date,
                              ),
                          })
                        : t(`unavailable.${state.reason}`)}
                </p>
            </section>
        );
    }

    if (state.status === "empty") {
        return (
            <section
                className="panel mc-panel"
                aria-label={t("title")}
                data-market-clock="empty"
            >
                <RefreshFailed resource={resource} />
                <div className="mc-head">
                    <h3>{t("title")}</h3>
                </div>
                <GateBadges gates={state.data.gates} nowMs={nowMs} />
                <p className="fine">{t("empty")}</p>
            </section>
        );
    }

    return (
        <section
            className="panel mc-panel"
            aria-label={t("title")}
            data-market-clock="ready"
        >
            <RefreshFailed resource={resource} />
            <ReadyDelta
                data={state.data}
                visibleHours={state.visibleHours}
                hiddenCount={state.hiddenCount}
                hiddenHasSmallChanges={state.hiddenHasSmallChanges}
                changedCount={state.changedCount}
                missingDeltaCount={state.missingDeltaCount}
                totalDeltaMwh={state.totalDeltaMwh}
                totalPartial={state.totalPartial}
                topMoverStarts={state.topMoverStarts}
                hasMissingMorning={state.hasMissingMorning}
                nowMs={nowMs}
            />
        </section>
    );
}
