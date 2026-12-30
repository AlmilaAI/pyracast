"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOffline } from "@/lib/connection";
import { forecastExportFilename } from "@/lib/exports";
import { MISSING } from "@/lib/format/number";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { routes } from "@/lib/routes";
import { downloadServerWorkbook } from "@/lib/server-export";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice, Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { needsLongerFile, planColumn } from "../day-forecast";
import type { DeadlineItem } from "../forecast-changes";
import type { PastDayComparison } from "../past-day-comparison";
import { ProvisionalForecastNotice } from "../provisional-forecast";
import "./day-outages.module.css";
import { DayFigureNotice } from "./day-total";
import styles from "./forecast-day-view.module.css";
import type { ComparisonSeries, UnifiedDayModel } from "./hourly-model";
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import {
    dayFigure,
    forecastUpdateState,
    selectedFigureQuery,
    shownForecastTime,
    shownUpdateTime,
    stoppedDay,
    unknownScenarioIncident,
    type ForecastResult,
} from "./model";

const DayOutages = dynamic(
    () =>
        import("./day-outages").then(
            (module) => module.DayOutages,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const OldProductionRecordNotice = dynamic(
    () =>
        import("./old-production-record").then(
            (module) => module.OldProductionRecordNotice,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const ProductionAbovePower = dynamic(
    () =>
        import("@/features/plant/production-above-power").then(
            (module) => module.ProductionAbovePower,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const forecastExportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/export/";

const clockIcon = (
    <svg
        className={styles.dueIcon}
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
        aria-hidden="true"
    >
        <circle cx="8" cy="8" r="6.2" />
        <path d="M8 4.6V8l2.3 1.6" />
    </svg>
);

const checkIcon = (
    <svg
        width="16"
        height="16"
        viewBox="0 0 16 16"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
    >
        <path d="M3 8.5l3.2 3.2L13 4.8" />
    </svg>
);

function swatchClass(lineStyle: ComparisonSeries["lineStyle"]) {
    if (lineStyle === "solid") return `${styles.swatch} ${styles.swatchSolid}`;
    if (lineStyle === "dashed")
        return `${styles.swatch} ${styles.swatchDashed}`;
    return styles.swatchNone;
}

export function ForecastExport({
    forecast,
    result,
    disabled,
    onRefresh,
    onConflict,
}: {
    forecast: Forecast;
    result: ForecastResult;
    disabled: boolean;
    onRefresh?: () => void;
    onConflict?: () => void;
}) {
    const t = useTranslations("Forecast");
    const dl = useTranslations("ExportDownload");
    const locale = useLocale();
    const plant = useExportPlant();
    const scopeKey = `${forecast.plant_id ?? plant.id}|${forecast.date}`;
    const stampKey = `${scopeKey}|${forecast.figure_stamp ?? ""}`;
    const [status, setStatus] = useState<{
        scopeKey: string;
        stampKey: string;
        kind: "idle" | "preparing" | "changed" | "failed";
    }>({ scopeKey, stampKey, kind: "idle" });
    const state =
        status.scopeKey !== scopeKey ||
        (status.kind !== "changed" && status.stampKey !== stampKey)
            ? "idle"
            : status.kind;
    const currentKey = useRef(stampKey);
    useEffect(() => {
        currentKey.current = stampKey;
    }, [stampKey]);
    const runningKey = useRef<string | null>(null);

    async function download() {
        if (disabled || runningKey.current === stampKey) return;
        const requestKey = stampKey;
        const mark = (kind: "idle" | "preparing" | "changed" | "failed") =>
            setStatus({ scopeKey, stampKey: requestKey, kind });
        runningKey.current = requestKey;
        mark("preparing");
        try {
            const url = apiUrl(forecastExportPath, {
                path: {
                    tenant_id: plant.tenantId,
                    region_id: plant.regionId,
                    plant_id: forecast.plant_id ?? plant.id,
                },
                query: selectedFigureQuery(
                    forecast,
                    result.resolution_minutes === 15 ? 15 : 60,
                ),
            });
            const fallback = forecastExportFilename(
                plant,
                forecast.date,
                t("generation_file"),
                shownUpdateTime(forecast) ?? shownForecastTime(forecast),
            );
            await downloadServerWorkbook(url, locale, fallback);
            if (currentKey.current === requestKey) mark("idle");
        } catch (error) {
            if (currentKey.current !== requestKey) return;
            if (error instanceof ApiError && error.status === 409) {
                mark("changed");
                onConflict?.();
                onRefresh?.();
            } else {
                mark("failed");
            }
        } finally {
            if (runningKey.current === requestKey) runningKey.current = null;
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary"
                disabled={disabled || state === "preparing"}
                onClick={() => void download()}
            >
                {dl("download")}
            </button>
            {(state === "failed" || state === "changed") && (
                <p role="alert">{dl(state)}</p>
            )}
        </>
    );
}

export function ForecastHeading({
    date,
    today: clockToday,
    deadlines = [],
    children,
    actions,
    promoteActionsOnMobile = true,
}: {
    date: string;
    today?: string;
    deadlines?: readonly DeadlineItem[];
    children?: ReactNode;
    actions?: ReactNode;
    promoteActionsOnMobile?: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const today = clockToday ?? plantDay(plant.timezone);
    const day = date ? format.weekdayDay(date) : "";
    const yesterday = plantDay(
        plant.timezone,
        -1,
        new Date(`${today}T12:00:00Z`),
    );
    const tomorrow = plantDay(
        plant.timezone,
        1,
        new Date(`${today}T12:00:00Z`),
    );
    const dayLabel = !date
        ? ""
        : date === tomorrow
          ? t("dayTomorrow", { day })
          : date === today
            ? t("dayToday", { day })
            : date === yesterday
              ? t("dayYesterday", { day })
              : format.weekdayDay(date, today);
    return (
        <div className={`${styles.top} forecast-heading`}>
            <div className={styles.headingBlock}>
                {dayLabel && <h2 className={styles.dayTitle}>{dayLabel}</h2>}
                {deadlines.length > 0 && (
                    <div className={`${styles.deadlines} forecast-changes`}>
                        {deadlines.map((item) => (
                            <p className={styles.due} key={item.kind}>
                                {clockIcon}
                                <span>
                                    {item.label} <b>{item.value}</b>
                                </span>
                            </p>
                        ))}
                    </div>
                )}
                {children}
            </div>
            {actions && (
                <div
                    className={`${styles.actions} ${promoteActionsOnMobile ? styles.actionsTop : styles.actionsTopSecondary}`}
                >
                    {actions}
                </div>
            )}
        </div>
    );
}

export function UnifiedFigures({
    model,
    timezone,
    updatedLabel,
    otherName,
    onJumpToHour,
    extraTags,
}: {
    model: UnifiedDayModel;
    timezone: string;
    updatedLabel?: string | null;
    otherName?: string | null;
    onJumpToHour?: (start: string) => void;
    extraTags?: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const hasActiveCompare = model.activeComparisons.length > 0;
    const primarySwatch =
        model.primaryKind === "output"
            ? styles.swatchOutput
            : styles.swatchForecast;

    const showOther = Boolean(otherName && model.otherTotalMwh != null);
    const hasFigures =
        model.primaryTotalMwh != null ||
        model.comparisons.length > 0 ||
        showOther ||
        Boolean(updatedLabel);

    return (
        <>
            {hasFigures && (
                <div className={`${styles.figs} day-totals`}>
                    <div
                        className={[
                            styles.figGroup,
                            styles.figPrimary,
                            model.primaryTotalMwh != null && "day-total",
                        ]
                            .filter(Boolean)
                            .join(" ")}
                    >
                        <div className={styles.figLabel}>
                            {hasActiveCompare && (
                                <i
                                    className={`${styles.swatch} ${primarySwatch}`}
                                    aria-hidden="true"
                                />
                            )}
                            <span>{model.primaryLabel}</span>
                            {updatedLabel && <small>{updatedLabel}</small>}
                            {model.primaryKind === "output" &&
                                model.hasProvisionalOutput && (
                                    <small>{t("provisionalOutput")}</small>
                                )}
                        </div>
                        {model.primaryTotalMwh != null && (
                            <div className={styles.bigTotal}>
                                <strong>
                                    {format.hourly(
                                        model.primaryTotalMwh,
                                        units,
                                    )}
                                    {"\u00a0"}
                                    <small>{units.energy}</small>
                                </strong>
                            </div>
                        )}
                    </div>

                    {model.comparisons.map((comp) =>
                        comp.equal ? (
                            <div className={styles.sameBadge} key={comp.id}>
                                {checkIcon}
                                <span>{comp.collapsedLabel}</span>
                            </div>
                        ) : (
                            <div
                                className={`${styles.figGroup} ${styles.figCompare}`}
                                key={comp.id}
                            >
                                <div className={styles.figLabel}>
                                    <i
                                        className={swatchClass(comp.lineStyle)}
                                        aria-hidden="true"
                                    />
                                    <span>{comp.label}</span>
                                    {comp.sourceTag && (
                                        <small>{comp.sourceTag}</small>
                                    )}
                                </div>
                                <div className={styles.cmpValues}>
                                    <span>
                                        {comp.totalMwh == null
                                            ? MISSING
                                            : format.hourly(
                                                  comp.totalMwh,
                                                  units,
                                              )}
                                    </span>
                                    <span className={styles.cmpDelta}>
                                        <small>{t("difference")}</small>
                                        {comp.totalDeltaMwh == null
                                            ? MISSING
                                            : format.signedHourly(
                                                  comp.totalDeltaMwh,
                                                  units,
                                              )}
                                    </span>
                                </div>
                            </div>
                        ),
                    )}

                    {showOther && (
                        <div
                            className={`${styles.figGroup} ${styles.figCompare} day-total`}
                        >
                            <div className={styles.figLabel}>
                                <i
                                    className={`${styles.swatch} ${styles.swatchOther}`}
                                    aria-hidden="true"
                                />
                                <span>{otherName}</span>
                            </div>
                            <div className={styles.cmpValues}>
                                <span>
                                    {format.hourly(model.otherTotalMwh, units)}
                                    {"\u00a0"}
                                    <small>{units.energy}</small>
                                </span>
                            </div>
                        </div>
                    )}
                </div>
            )}

            {model.largestOpenDiff && onJumpToHour && (
                <button
                    type="button"
                    className={styles.largestJump}
                    onClick={() => onJumpToHour(model.largestOpenDiff!.start)}
                >
                    <span>
                        {t("largestOpenDiff", {
                            hour: format.clock(
                                model.largestOpenDiff.start,
                                timezone,
                            ),
                        })}
                    </span>
                    <span className={styles.largestJumpDelta}>
                        {format.signedHourly(
                            model.largestOpenDiff.deltaMwh,
                            units,
                        )}
                        {"\u00a0"}
                        {units.energy}
                    </span>
                </button>
            )}

            {(extraTags || (!hasFigures && updatedLabel)) && (
                <div className={styles.metaTags}>
                    {!hasFigures && updatedLabel && (
                        <span className="fine">{updatedLabel}</span>
                    )}
                    {extraTags}
                </div>
            )}
        </>
    );
}

type ActiveTrialSummary = {
    planText: string | null;
    choiceSummary: string;
};

export function ForecastSummary({
    forecast,
    model,
    today,
    now,
    deadlines,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    result,
    otherName,
    trial = null,
    trialPending = false,
    pastDay,
    onRefresh,
    onTrialConflict,
    onJumpToHour,
    renderMobileBottomActions,
}: {
    forecast: Forecast;
    model: UnifiedDayModel | null;
    today: string;
    now: number;
    deadlines: readonly DeadlineItem[];
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    result: ForecastResult;
    otherName: string | null;
    trial?: ActiveTrialSummary | null;
    trialPending?: boolean;
    pastDay?: PastDayComparison;
    onRefresh?: () => void;
    onTrialConflict?: () => void;
    onJumpToHour?: (start: string) => void;
    renderMobileBottomActions?: (node: ReactNode) => void;
}) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const locale = useLocale();
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const scenario = forecast.outage_scenario ?? null;
    const stopped = stoppedDay(forecast) !== null;
    const state =
        stopped && figure.energy === 0 ? null : forecast.assumed_state;
    const isPast = forecast.date < today;
    const kgupEligible =
        forecast.kgup_eligible ?? plant.displayUnits.regime !== "unlicensed";
    const showCopyPlan = forecast.date > today && kgupEligible;
    const planMs = forecast.plan_deadlines
        ? Date.parse(forecast.plan_deadlines.plan)
        : Infinity;
    const beforeGate = showCopyPlan && now < planMs;

    const plan = showCopyPlan
        ? trial
            ? trial.planText
            : planColumn(forecast, plant.displayUnits, locale)
        : null;
    const copyKey = `${forecast.plant_id}|${forecast.date}|${forecast.figure_stamp ?? ""}|${locale}|${trial ? `trial:${trial.choiceSummary}` : "forecast"}|${plan ?? ""}`;
    const [copyFeedback, setCopyFeedback] = useState<{
        key: string;
        kind: "copied" | "missing" | "failed";
        at: number;
    } | null>(null);
    const feedback = copyFeedback?.key === copyKey ? copyFeedback : null;

    const offline = useOffline();
    const {
        version,
        waitingForUpdate,
        late,
        waitEpisode,
        awaitingRefresh,
        refreshState,
        previousAt,
    } = forecastUpdateState(forecast, {
        isPast,
        retrying,
        refreshing,
        readFailed,
        offline,
    });
    const [unlockedEpisode, setUnlockedEpisode] = useState<string | null>(null);
    if (unlockedEpisode !== null && !late) setUnlockedEpisode(null);
    const unlocked = late && unlockedEpisode === waitEpisode;
    const exportsWaiting = awaitingRefresh || (waitingForUpdate && !unlocked);
    const formatWhen = (at: string) =>
        format.updateTime(at, plant.timezone, today);
    const { time } = version;
    const updatedLabel =
        time.kind === "updated"
            ? t("updatedAt", { when: formatWhen(time.at) })
            : time.kind === "prepared"
              ? t(isPast ? "preparedAt" : "updatedAt", {
                    when: formatWhen(time.at),
                })
              : null;
    const previousWhen = previousAt ? formatWhen(previousAt) : null;

    async function copyPlan() {
        if (exportsWaiting || trialPending) return;
        const mark = (kind: "copied" | "missing" | "failed") =>
            setCopyFeedback((p) => ({
                key: copyKey,
                kind,
                at: (p?.at ?? 0) + 1,
            }));
        if (plan === null) return mark("missing");
        try {
            await navigator.clipboard.writeText(plan);
            mark("copied");
        } catch {
            mark("failed");
        }
    }

    const actionButtons = (
        <>
            {showCopyPlan && (
                <button
                    key={copyKey}
                    type="button"
                    className={`button ${beforeGate ? "primary" : "secondary"}`}
                    disabled={exportsWaiting || trialPending}
                    onClick={() => void copyPlan()}
                >
                    {t(trial || trialPending ? "copyTrialPlan" : "copyPlan")}
                </button>
            )}
            <ForecastExport
                forecast={forecast}
                result={result}
                disabled={exportsWaiting}
                onRefresh={onRefresh}
                onConflict={onTrialConflict}
            />
        </>
    );

    void renderMobileBottomActions;

    const unknown = unknownScenarioIncident(scenario);
    const unknownId = unknown?.id;
    const outagesHref = `${routes.plant(plant.tenantId, plant.regionId, "outages")}${typeof unknownId === "number" ? `#outage-${unknownId}` : ""}`;
    const dayOutages = forecast.day_outages ?? [];
    const hasPartialDayOutage = dayOutages.some(
        (item) => item.effect !== "plant_stopped",
    );

    const statusTags = (
        <>
            {version.updating && <Tag tone="neutral">{t("updating")}</Tag>}
            {!version.updating && refreshState === "calculating" && (
                <Tag tone="neutral">{t("refreshCalculating")}</Tag>
            )}
            {refreshState === "failed" && (
                <span className="fine">{t("refreshFailed")}</span>
            )}
            {pastDay?.kind === "hours" &&
                pastDay.day.forecast_calculated_afterwards && (
                    <Tag tone="neutral">{t("calculated_afterwards")}</Tag>
                )}
        </>
    );

    return (
        <>
            <ForecastHeading
                date={forecast.date}
                today={today}
                deadlines={deadlines}
                actions={actionButtons}
                promoteActionsOnMobile={beforeGate}
            />
            {feedback &&
                (feedback.kind === "copied" ? (
                    <Notice>
                        {trial
                            ? t("trialPlanCopied", {
                                  day: format.day(forecast.date),
                                  choice: trial.choiceSummary,
                              })
                            : t("planCopied", {
                                  day: format.day(forecast.date),
                              })}
                    </Notice>
                ) : (
                    <Notice key={feedback.at} error focus>
                        {t(
                            feedback.kind === "missing"
                                ? "copyPlanMissing"
                                : "copyPlanFailed",
                        )}
                    </Notice>
                ))}
            {pastDay?.kind !== "loading" && model && (
                <UnifiedFigures
                    model={model}
                    timezone={forecast.timezone}
                    updatedLabel={updatedLabel}
                    otherName={otherName}
                    onJumpToHour={onJumpToHour}
                    extraTags={statusTags}
                />
            )}
            {awaitingRefresh || (waitingForUpdate && !late) ? (
                <Notice>
                    {t(
                        showCopyPlan
                            ? "exportsWaitForUpdate"
                            : "downloadWaitsForUpdate",
                    )}
                </Notice>
            ) : waitingForUpdate && unlocked ? (
                <Notice warning>
                    {previousWhen
                        ? t("usingPreviousForecastAt", {
                              when: previousWhen,
                          })
                        : t("usingPreviousForecast")}
                </Notice>
            ) : (
                waitingForUpdate &&
                late && (
                    <Notice warning>
                        <p>
                            {previousWhen
                                ? t("updateTakingLongAt", {
                                      when: previousWhen,
                                  })
                                : t("updateTakingLong")}
                        </p>
                        <div className="button-group">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={() => setUnlockedEpisode(waitEpisode)}
                            >
                                {t("usePreviousForecast")}
                            </button>
                        </div>
                    </Notice>
                )
            )}
            {dayOutages.length > 0 && (
                <DayOutages
                    outages={dayOutages}
                    date={forecast.date}
                    timezone={forecast.timezone}
                />
            )}
            {state && !hasPartialDayOutage && (
                <AssumedPlantState
                    state={state}
                    stopped={stopped}
                    forecastDate={forecast.date}
                    today={today}
                />
            )}
            {!isPast && state && state.stations_back > 0 && (
                <p className="fine">
                    {t("stationsBack", { count: state.stations_back })}
                </p>
            )}
            {forecast.freshness === "stale" && (
                <Notice warning>{freshness("stale")}</Notice>
            )}
            {forecast.readings_unavailable ? (
                <Notice>{t("readingsUnavailable")}</Notice>
            ) : forecast.old_production_day ? (
                <OldProductionRecordNotice day={forecast.old_production_day} />
            ) : (
                !forecast.production_by_upload && (
                    <LatestUsableProductionNotice
                        forecastDate={forecast.date}
                        latestUsableDay={
                            forecast.forecast_basis
                                ?.latest_usable_production_day
                        }
                        productionFromFiles={productionFromFiles}
                    />
                )
            )}
            {forecast.forecast_reasons?.some(
                ({ code }) => code === "production_above_power",
            ) && (
                <ProductionAbovePower
                    reasons={forecast.forecast_reasons}
                    surface="forecast"
                />
            )}
            <ProvisionalForecastNotice
                recordDays={forecast.provisional_record_days}
                comingDay={forecast.date === plantDay(plant.timezone, 1)}
                needsLongerFile={needsLongerFile(forecast)}
            />
            {time.kind === "warning" && (
                <Notice warning>
                    {t(time.retrying ? "updateRetrying" : "updateFailed", {
                        when: formatWhen(time.at),
                    })}
                </Notice>
            )}
            {(unknown || scenario?.status === "unknown_impact") && (
                <Notice>
                    {t("unknownImpact")}
                    {manage && (
                        <>
                            {" "}
                            {t.rich("outageHelp", {
                                record: (chunks) => (
                                    <AppLink href={outagesHref}>
                                        {chunks}
                                    </AppLink>
                                ),
                            })}
                        </>
                    )}
                </Notice>
            )}
            {pastDay?.kind !== "loading" && (
                <DayFigureNotice
                    noDaylight={figure.noDaylight}
                    partial={
                        model ? model.primaryTotalMwh == null : figure.partial
                    }
                />
            )}
        </>
    );
}
