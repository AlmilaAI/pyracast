"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery } from "@/lib/api/query";
import { plantDay, shiftDay } from "@/lib/format/time";
import type { PlantAddress } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { Resource } from "@/ui/resource";
import { useShownDays } from "@/features/plant/shown-days";
import { MissingCell } from "./comparison-scores";
import { ErrorCostDayView, OpenTag } from "./error-cost-day";
import { ErrorCostExport } from "./error-cost-export";
import {
    dayNumber,
    formatAbsWholeTl,
    formatDayShort,
    formatMonthTitle,
    formatWholeTl,
    metricValue,
    shiftMonth,
    wholeTl,
    type BillingSegment,
    type CostMetric,
    type ErrorCostData,
    type ErrorCostDay,
    type MonthRateNote,
} from "./error-cost-format";

function DifferenceText({
    difference,
    locale,
}: {
    difference?: string | null;
    locale: string;
}) {
    const t = useTranslations("ErrorCost");
    if (difference == null) return <MissingCell />;
    const diff = wholeTl(difference);
    if (diff < 0) {
        return (
            <span className="error-cost-diff error-cost-diff-less">
                {t("diff_less", { amount: formatAbsWholeTl(diff, locale) })}
            </span>
        );
    }
    if (diff > 0) {
        return (
            <span className="error-cost-diff error-cost-diff-more">
                {t("diff_more", { amount: formatAbsWholeTl(diff, locale) })}
            </span>
        );
    }
    return <span className="error-cost-diff">{t("diff_same")}</span>;
}

function CostSummaryCard({
    title,
    plan,
    forecast,
    difference,
    locale,
    showPlan,
    planOpen,
    forecastOpen,
}: {
    title: string;
    planOpen?: boolean;
    forecastOpen?: boolean;
    plan: string | null;
    forecast: string;
    difference?: string | null;
    locale: string;
    showPlan: boolean;
}) {
    const t = useTranslations("ErrorCost");
    return (
        <section className="comparison-score error-cost-card">
            <h3>{title}</h3>
            <dl className="error-cost-rows">
                {showPlan && plan != null && (
                    <div className="error-cost-row">
                        <dt>{t("by_plan")}</dt>
                        <dd className="error-cost-num">
                            {formatWholeTl(wholeTl(plan), locale)}
                            {planOpen && <OpenTag />}
                        </dd>
                    </div>
                )}
                <div className="error-cost-row">
                    <dt>{t("by_forecast")}</dt>
                    <dd className="error-cost-num">
                        {formatWholeTl(wholeTl(forecast), locale)}
                        {forecastOpen && <OpenTag />}
                    </dd>
                </div>
                {showPlan && plan != null && (
                    <div className="error-cost-row error-cost-row-diff">
                        <dt>{t("with_forecast")}</dt>
                        <dd className="error-cost-num">
                            <DifferenceText
                                difference={difference}
                                locale={locale}
                            />
                            {(planOpen || forecastOpen) && <OpenTag />}
                        </dd>
                    </div>
                )}
            </dl>
        </section>
    );
}

function BillingNote({
    segments,
    locale,
}: {
    segments: BillingSegment[];
    locale: string;
}) {
    const t = useTranslations("ErrorCost");
    if (segments.length === 0) return null;
    const [first, second] = segments;
    if (segments.length === 1 && first) {
        const seller = first.seller;
        if (seller === "aggregator")
            return <p className="fine">{t("billed_aggregator")}</p>;
        if (seller === "self")
            return <p className="fine">{t("billed_self")}</p>;
        return <p className="fine">{t("billed_other")}</p>;
    }
    const sellerName = (segment: BillingSegment) =>
        segment.seller === "aggregator"
            ? t("seller_aggregator")
            : segment.seller === "self"
              ? t("seller_self")
              : segment.seller_other || t("seller_other");

    if (segments.length === 2 && first && second) {
        return (
            <p className="fine">
                {t("billed_split", {
                    day: formatDayShort(second.from_day, locale),
                    first: sellerName(first),
                    second: sellerName(second),
                })}
            </p>
        );
    }
    return (
        <p className="fine">
            {segments
                .map((segment) =>
                    t("billed_span", {
                        from: formatDayShort(segment.from_day, locale),
                        to: formatDayShort(segment.to_day, locale),
                        seller: sellerName(segment),
                    }),
                )
                .join(" · ")}
        </p>
    );
}

function formatRateValue(
    note: MonthRateNote,
    locale: string,
    t: ReturnType<typeof useTranslations<"ErrorCost">>,
): string {
    if (note.unit === "choice") {
        return note.value === "stepped"
            ? t("formula_stepped")
            : t("formula_plain");
    }
    const numeric = Number(note.value);
    if (!Number.isFinite(numeric)) return note.value;
    const fmt = new Intl.NumberFormat(locale === "tr" ? "tr-TR" : "en-US", {
        maximumFractionDigits: 2,
    });
    if (note.unit === "ratio") {
        return locale === "tr"
            ? `%${fmt.format(numeric * 100)}`
            : `${fmt.format(numeric * 100)}%`;
    }
    if (note.unit === "TL/MWh") return `${fmt.format(numeric)} TL/MWh`;
    return `${fmt.format(numeric)}`;
}

function HowCalculated({
    data,
    locale,
}: {
    data: ErrorCostData;
    locale: string;
}) {
    const t = useTranslations("ErrorCost");
    const hasModelForecast =
        data.calculated_afterwards_days > 0 ||
        data.days.some((day) => day.forecast_calculated_afterwards);
    return (
        <details className="error-cost-how">
            <summary>{t("how_calculated")}</summary>
            <div className="error-cost-how-body">
                <ul className="error-cost-caveats">
                    <li>{t("caveat_not_included")}</li>
                    {hasModelForecast && <li>{t("caveat_model_forecast")}</li>}
                    {data.fault_surcharge_segments.length === 1 &&
                        data.fault_surcharge_segments[0] && (
                            <li>
                                {t("caveat_faults", {
                                    count: data.fault_surcharge_segments[0]
                                        .threshold,
                                    percent:
                                        data.fault_surcharge_segments[0]
                                            .increase_percent,
                                })}
                            </li>
                        )}
                    {data.fault_surcharge_segments.length > 1 &&
                        data.fault_surcharge_segments.map((seg) => (
                            <li key={`${seg.from_day}-${seg.to_day}`}>
                                {t("caveat_faults_span", {
                                    from: formatDayShort(seg.from_day, locale),
                                    to: formatDayShort(seg.to_day, locale),
                                    count: seg.threshold,
                                    percent: seg.increase_percent,
                                })}
                            </li>
                        ))}
                    {data.has_fixed_support && <li>{t("caveat_support")}</li>}
                </ul>
                {data.rates_used.length > 0 && (
                    <dl className="error-cost-rates-list">
                        {data.rates_used.map((note) => {
                            const partial =
                                note.from_day !== data.start_date ||
                                note.to_day !== data.end_date;
                            return (
                                <div
                                    key={`${note.code}-${note.decision_first_day}-${note.from_day}`}
                                    className="error-cost-rate-item"
                                >
                                    <dt>{note.title}</dt>
                                    <dd>
                                        <span className="error-cost-num">
                                            {formatRateValue(note, locale, t)}
                                        </span>
                                        {partial && (
                                            <span className="fine">
                                                {" "}
                                                (
                                                {formatDayShort(
                                                    note.from_day,
                                                    locale,
                                                )}
                                                –
                                                {formatDayShort(
                                                    note.to_day,
                                                    locale,
                                                )}
                                                )
                                            </span>
                                        )}
                                        {!note.is_final &&
                                            note.code !==
                                                "imbalance.formula" && (
                                                <span className="fine">
                                                    {" "}
                                                    · {t("not_final_tag")}
                                                </span>
                                            )}
                                        <div className="fine">
                                            <a
                                                href={note.gazette_url}
                                                target="_blank"
                                                rel="noopener noreferrer"
                                            >
                                                {note.decision_title}
                                            </a>
                                            {note.article
                                                ? `, ${note.article}`
                                                : ""}
                                        </div>
                                    </dd>
                                </div>
                            );
                        })}
                    </dl>
                )}
            </div>
        </details>
    );
}

function DayList({
    data,
    metric,
    locale,
    showPlan,
    onMetric,
    onOpenDay,
    rowButtons,
}: {
    data: ErrorCostData;
    metric: CostMetric;
    locale: string;
    showPlan: boolean;
    onMetric: (next: CostMetric) => void;
    onOpenDay: (date: string) => void;
    rowButtons: React.RefObject<Map<string, HTMLButtonElement>>;
}) {
    const t = useTranslations("ErrorCost");
    const days = data.days.toReversed();
    const visibleDays = days.filter(
        (day) =>
            day.compared_hours > 0 ||
            day.outage_hours > 0 ||
            day.no_forecast_hours > 0 ||
            day.hours.length > 0,
    );
    if (visibleDays.length === 0) return null;

    function dayStatus(day: ErrorCostDay) {
        if (day.no_forecast_hours > 0) {
            return t("group_no_forecast");
        }
        return t("group_not_calculated");
    }

    return (
        <section className="error-cost-days" aria-label={t("days_heading")}>
            <div
                className="error-cost-metric-bar"
                role="group"
                aria-label={t("metric_switch")}
            >
                <button
                    type="button"
                    className={`button secondary error-cost-metric-btn${metric === "imbalance" ? " is-active" : ""}`}
                    aria-pressed={metric === "imbalance"}
                    onClick={() => onMetric("imbalance")}
                >
                    {t("imbalance_short")}
                </button>
                <button
                    type="button"
                    className={`button secondary error-cost-metric-btn${metric === "kupst" ? " is-active" : ""}`}
                    aria-pressed={metric === "kupst"}
                    onClick={() => onMetric("kupst")}
                >
                    {t("kupst_short")}
                </button>
            </div>

            <div className="error-cost-days-list">
                <div className="error-cost-days-header" aria-hidden="true">
                    <span>{t("col_day")}</span>
                    {showPlan && <span>{t("col_plan")}</span>}
                    <span>{t("col_forecast")}</span>
                    {showPlan && <span>{t("col_diff")}</span>}
                    <span />
                </div>
                {visibleDays.map((day) => {
                    const planOpen =
                        metric === "imbalance" &&
                        day.compared_plan_imbalance_open;
                    const forecastOpen =
                        metric === "imbalance" &&
                        day.compared_forecast_imbalance_open;
                    const planStr = day.compared_plan
                        ? metricValue(day.compared_plan, metric)
                        : null;
                    const fcStr = day.compared_forecast
                        ? metricValue(day.compared_forecast, metric)
                        : null;
                    const diffStr = day.compared_difference
                        ? metricValue(day.compared_difference, metric)
                        : null;
                    const hasComparison =
                        day.compared_hours > 0 && fcStr != null;
                    return (
                        <button
                            key={day.date}
                            ref={(el) => {
                                if (el) rowButtons.current.set(day.date, el);
                                else rowButtons.current.delete(day.date);
                            }}
                            type="button"
                            className="error-cost-day-row"
                            onClick={() => onOpenDay(day.date)}
                        >
                            <span className="error-cost-day-date">
                                {formatDayShort(day.date, locale)}
                                {day.outage_hours > 0 && (
                                    <small className="fine">
                                        {" "}
                                        · {t("group_outage")}
                                    </small>
                                )}
                            </span>
                            {hasComparison ? (
                                <>
                                    {showPlan && (
                                        <span className="error-cost-num error-cost-day-val">
                                            <span className="error-cost-mobile-label">
                                                {t("col_plan")}
                                            </span>
                                            {planStr != null ? (
                                                formatWholeTl(
                                                    wholeTl(planStr),
                                                    locale,
                                                )
                                            ) : (
                                                <MissingCell />
                                            )}
                                            {planOpen && <OpenTag />}
                                        </span>
                                    )}
                                    <span className="error-cost-num error-cost-day-val">
                                        <span className="error-cost-mobile-label">
                                            {t("col_forecast")}
                                        </span>
                                        {formatWholeTl(wholeTl(fcStr), locale)}
                                        {forecastOpen && <OpenTag />}
                                    </span>
                                    {showPlan && (
                                        <span className="error-cost-num error-cost-day-diff">
                                            {planStr != null ? (
                                                <DifferenceText
                                                    difference={diffStr}
                                                    locale={locale}
                                                />
                                            ) : (
                                                <MissingCell />
                                            )}
                                            {(planOpen || forecastOpen) && (
                                                <OpenTag />
                                            )}
                                        </span>
                                    )}
                                </>
                            ) : (
                                <span className="fine error-cost-day-status">
                                    {dayStatus(day)}
                                </span>
                            )}
                            <span
                                className="error-cost-chevron"
                                aria-hidden="true"
                            >
                                ›
                            </span>
                            <span className="error-cost-day-coverage fine">
                                {t("day_compared_count", {
                                    count: day.compared_hours,
                                })}
                                {showPlan && day.no_forecast_plan && (
                                    <>
                                        {" "}
                                        ·{" "}
                                        {t("plan_only", {
                                            count: day.no_forecast_hours,
                                        })}{" "}
                                        {formatWholeTl(
                                            wholeTl(
                                                metricValue(
                                                    day.no_forecast_plan,
                                                    metric,
                                                ),
                                            ),
                                            locale,
                                        )}
                                        {metric === "imbalance" &&
                                            day.no_forecast_imbalance_open && (
                                                <OpenTag />
                                            )}
                                    </>
                                )}
                            </span>
                        </button>
                    );
                })}
            </div>
        </section>
    );
}

const NOT_CALCULATED_ORDER = [
    "missing_output",
    "missing_plan",
    "missing_price",
    "price_out_of_range",
    "curtailed",
    "grid_outage",
    "rate_missing",
    "quarter_hour",
] as const;

function ExcludedHoursSection({
    loaded,
    locale,
    showPlan,
}: {
    loaded: ErrorCostData;
    locale: string;
    showPlan: boolean;
}) {
    const t = useTranslations("ErrorCost");
    const hasNonCompared =
        loaded.no_forecast_hours > 0 || loaded.not_calculated_hours > 0;
    if (!hasNonCompared) return null;

    const formatPair = (pair: { imbalance_tl: string; kupst_tl: string }) =>
        t("excluded_amounts", {
            imbalance: formatWholeTl(wholeTl(pair.imbalance_tl), locale),
            kupst: formatWholeTl(wholeTl(pair.kupst_tl), locale),
        });

    return (
        <section className="error-cost-excluded">
            <h3>{showPlan ? t("excluded_title_plan") : t("excluded_title")}</h3>
            <ul className="error-cost-excluded-list">
                {loaded.no_forecast_hours > 0 && (
                    <li>
                        <span>
                            {t("excluded_no_forecast", {
                                count: loaded.no_forecast_hours,
                            })}
                        </span>
                        {showPlan && loaded.no_forecast_plan && (
                            <span className="error-cost-num">
                                {formatPair(loaded.no_forecast_plan)}
                                {loaded.no_forecast_imbalance_open && (
                                    <OpenTag />
                                )}
                            </span>
                        )}
                    </li>
                )}
                {NOT_CALCULATED_ORDER.map((reason) => {
                    const count = loaded.not_calculated_by_reason[reason];
                    if (!count) return null;
                    return (
                        <li key={reason}>
                            <span>{t(`excluded_${reason}`, { count })}</span>
                        </li>
                    );
                })}
            </ul>
        </section>
    );
}

function ErrorCostMonthBody({
    loaded,
    locale,
    metric,
    onMetric,
    onOpenDay,
    rowButtons,
}: {
    loaded: ErrorCostData;
    locale: string;
    metric: CostMetric;
    onMetric: (metric: CostMetric) => void;
    onOpenDay: (date: string) => void;
    rowButtons: React.RefObject<Map<string, HTMLButtonElement>>;
}) {
    const t = useTranslations("ErrorCost");
    const showPlan = loaded.plan_mode !== "unpublished_2027";

    if (loaded.quarter_hour_unsupported) {
        return <Notice>{t("quarter_hour_unsupported")}</Notice>;
    }

    const missing = loaded.rates_missing_all
        ? "rates_missing_all"
        : loaded.plan_mode === "no_plan"
          ? "empty_no_plan"
          : null;
    if (missing) {
        return (
            <>
                <Notice>{t(missing)}</Notice>
                {loaded.days.some((d) => d.hours.length > 0) && (
                    <DayList
                        data={loaded}
                        metric={metric}
                        locale={locale}
                        showPlan={showPlan}
                        onMetric={onMetric}
                        onOpenDay={onOpenDay}
                        rowButtons={rowButtons}
                    />
                )}
            </>
        );
    }

    const afterwardsText =
        loaded.calculated_afterwards_days > 0
            ? ` ${
                  loaded.calculated_afterwards_days === loaded.compared_days
                      ? t("calculated_afterwards_all")
                      : t("calculated_afterwards_some", {
                            count: loaded.calculated_afterwards_days,
                        })
              }`
            : "";

    return (
        <div className="error-cost-body">
            <p className="fine error-cost-basis">
                {loaded.production_basis === "settled"
                    ? t("basis_settled")
                    : loaded.production_basis === "provisional"
                      ? t("basis_provisional")
                      : t("basis_estimated")}{" "}
                {loaded.plan_mode === "unpublished_2027"
                    ? t("plan_unpublished_2027")
                    : t("basis_first_plan")}{" "}
                {t("past_outages")}
                {loaded.outage_hours > 0 && (
                    <> {t("outage_count", { count: loaded.outage_hours })}</>
                )}
            </p>

            {loaded.compared_hours > 0 && loaded.compared_forecast != null ? (
                <>
                    <div className="error-cost-cards">
                        <CostSummaryCard
                            title={t("imbalance_title")}
                            plan={loaded.compared_plan?.imbalance_tl ?? null}
                            forecast={loaded.compared_forecast.imbalance_tl}
                            difference={
                                loaded.compared_difference?.imbalance_tl ?? null
                            }
                            locale={locale}
                            showPlan={showPlan}
                            planOpen={loaded.compared_plan_imbalance_open}
                            forecastOpen={
                                loaded.compared_forecast_imbalance_open
                            }
                        />
                        <CostSummaryCard
                            title={t("kupst_title")}
                            plan={loaded.compared_plan?.kupst_tl ?? null}
                            forecast={loaded.compared_forecast.kupst_tl}
                            difference={
                                loaded.compared_difference?.kupst_tl ?? null
                            }
                            locale={locale}
                            showPlan={showPlan}
                        />
                    </div>
                    <p className="fine error-cost-coverage">
                        {t("compared_coverage", {
                            hours: loaded.compared_hours,
                            days: loaded.compared_days,
                        })}
                        {afterwardsText}
                    </p>
                </>
            ) : (
                <Notice>{t("empty_nothing_to_compare")}</Notice>
            )}

            <ExcludedHoursSection
                loaded={loaded}
                locale={locale}
                showPlan={showPlan}
            />

            <BillingNote segments={loaded.billing_segments} locale={locale} />

            <DayList
                data={loaded}
                metric={metric}
                locale={locale}
                showPlan={showPlan}
                onMetric={onMetric}
                onOpenDay={onOpenDay}
                rowButtons={rowButtons}
            />

            <HowCalculated data={loaded} locale={locale} />
        </div>
    );
}

export function ErrorCost({
    scope,
    timezone,
    address,
    show,
    replaceCurrent,
    keep,
}: {
    scope: PlantScope;
    timezone: string;
    address: PlantAddress;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    keep: (next: PlantAddress) => void;
}) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    const [metric, setMetric] = useState<CostMetric>("imbalance");
    const rowButtons = useRef<Map<string, HTMLButtonElement>>(new Map());
    const lastClosed = useRef<string | null>(null);

    const latestDay = shiftDay(plantDay(timezone), -1);
    const latestMonth = latestDay.slice(0, 7);
    const requestedMonth = address.month;
    const selectedDay = address.day;

    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/error-cost/",
        {
            path: scope,
            query: { month: requestedMonth, whole_tl: true },
        },
    );
    const { data } = resource;

    useShownDays(data?.start_date, data?.end_date);

    const monthRefused = resource.invalidFields.includes("month");
    const resetMonth = useEffectEvent(() => {
        if (monthRefused && requestedMonth) {
            replaceCurrent({ month: undefined, day: undefined });
        }
    });
    useEffect(() => {
        resetMonth();
    }, [monthRefused, requestedMonth]);

    useEffect(() => {
        if (!selectedDay && lastClosed.current) {
            const button = rowButtons.current.get(lastClosed.current);
            lastClosed.current = null;
            button?.focus();
        }
    }, [selectedDay]);

    const currentMonth = data?.month ?? requestedMonth ?? latestMonth;
    const prevMonth = shiftMonth(currentMonth, -1);
    const nextMonth = shiftMonth(currentMonth, 1);
    const canGoNext = nextMonth <= latestMonth;
    const canGoPrev = prevMonth >= "2020-01";

    function chooseMonth(next: string) {
        show({ view: "error-cost", month: next, day: undefined });
    }

    function openDay(date: string) {
        keep({ view: "error-cost", month: currentMonth, day: date });
    }

    function closeDay() {
        if (selectedDay) lastClosed.current = selectedDay;
        keep({ view: "error-cost", month: currentMonth, day: undefined });
    }

    const dayIsOpen = Boolean(
        data && selectedDay && data.days.some((d) => d.date === selectedDay),
    );
    const hideExcel =
        !data ||
        data.quarter_hour_unsupported ||
        ((data.rates_missing_all || data.plan_mode === "no_plan") &&
            !data.days.some((d) => d.hours.length > 0));

    return (
        <section className="error-cost">
            {!dayIsOpen && (
                <header className="error-cost-header">
                    <div className="error-cost-month-bar">
                        <h2 className="error-cost-title">
                            {formatMonthTitle(currentMonth, locale)}
                            {data?.is_partial_month && (
                                <span className="error-cost-partial">
                                    {" · "}
                                    {t("through_day", {
                                        day: dayNumber(data.end_date),
                                    })}
                                </span>
                            )}
                        </h2>
                        <div className="error-cost-actions">
                            <div className="error-cost-nav-arrows">
                                <button
                                    type="button"
                                    className="button secondary icon-button"
                                    disabled={!canGoPrev}
                                    aria-label={t("previous_month")}
                                    onClick={() => chooseMonth(prevMonth)}
                                >
                                    ‹
                                </button>
                                <button
                                    type="button"
                                    className="button secondary icon-button"
                                    disabled={!canGoNext}
                                    aria-label={t("next_month")}
                                    onClick={() => chooseMonth(nextMonth)}
                                >
                                    ›
                                </button>
                            </div>
                            {!hideExcel && (
                                <ErrorCostExport
                                    scope={scope}
                                    month={currentMonth}
                                    unavailable={false}
                                />
                            )}
                        </div>
                    </div>
                </header>
            )}

            <Resource resource={resource} loading={t("loading")}>
                {(loaded) => {
                    const showPlan = loaded.plan_mode !== "unpublished_2027";
                    const openableDays = loaded.days
                        .toReversed()
                        .filter((d) => d.hours.length > 0);
                    const activeDay = selectedDay
                        ? loaded.days.find((d) => d.date === selectedDay)
                        : undefined;
                    const activeIdx = activeDay
                        ? openableDays.findIndex(
                              (d) => d.date === activeDay.date,
                          )
                        : -1;

                    if (activeDay) {
                        return (
                            <ErrorCostDayView
                                day={activeDay}
                                basis={loaded.production_basis}
                                planMode={loaded.plan_mode}
                                timezone={loaded.timezone}
                                showPlan={showPlan}
                                previousDay={
                                    activeIdx >= 0
                                        ? openableDays[activeIdx + 1]?.date
                                        : undefined
                                }
                                nextDay={
                                    activeIdx > 0
                                        ? openableDays[activeIdx - 1]?.date
                                        : undefined
                                }
                                onSelectDay={openDay}
                                onClose={closeDay}
                            />
                        );
                    }

                    return (
                        <ErrorCostMonthBody
                            loaded={loaded}
                            locale={locale}
                            metric={metric}
                            onMetric={setMetric}
                            onOpenDay={openDay}
                            rowButtons={rowButtons}
                        />
                    );
                }}
            </Resource>
        </section>
    );
}
