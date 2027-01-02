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
import {
    CostEstimate,
    SupportFigures,
    SupportEnergy,
    DifferenceText,
    OpenTag,
    CostAmount,
} from "./error-cost-estimate";
import { ErrorCostDayView } from "./error-cost-day";
import { ErrorCostExport } from "./error-cost-export";
import {
    dayNumber,
    formatDayShort,
    formatMonthTitle,
    formatWholeTl,
    shiftMonth,
    wholeTl,
    type CostMetric,
    type ErrorCostData,
    type ErrorCostDay,
    type MonthRateNote,
} from "./error-cost-format";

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

function dayAmounts(day: ErrorCostDay, metric: CostMetric) {
    if (metric === "support") {
        const loss = day.support_loss;
        return {
            plan: loss?.total_tl ?? null,
            forecast: loss?.forecast_tl,
            difference: loss?.difference_tl,
            lowerBound: loss?.lower_bound,
        };
    }
    const amount = `${metric}_tl` as const;
    const hours = `${metric}_hours` as const;
    const excluded = day.no_forecast_plan;
    return {
        plan: day.compared_plan?.[amount] ?? null,
        forecast: day.compared_forecast?.[amount],
        difference: day.compared_difference?.[amount],
        count: day.compared_plan?.[hours] ?? day.compared_hours,
        lowerBound: metric === "kupst" && day.compared_plan?.kupst_lower_bound,
        excludedAmount: excluded?.[amount],
        excludedCount: excluded?.[hours],
        excludedLowerBound: metric === "kupst" && excluded?.kupst_lower_bound,
    };
}

function SupportDayCoverage({ loss }: { loss: ErrorCostDay["support_loss"] }) {
    const t = useTranslations("ErrorCost");
    if (loss?.plan_mwh == null) return null;
    return (
        <span className="error-cost-day-coverage fine">
            <SupportEnergy loss={loss} /> ·{" "}
            {t("counted_hours", { count: loss.priced_hours })}
            {loss.forecast_tl != null && loss.plan_only_hours > 0 && (
                <>
                    {" "}
                    · {t("day_compared_count", { count: loss.hours })} ·{" "}
                    {t("support_plan")} <CostAmount value={loss.plan_tl} />
                </>
            )}
        </span>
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
    const support = metric === "support";
    const hasPlan = support || showPlan;
    const showComparison = !support || data.support_loss?.forecast_tl != null;
    const planTitle = support
        ? t(
              data.support_loss?.total_tl == null
                  ? "support_volume"
                  : "support_title",
          )
        : t("plan_short");
    const days = data.days.toReversed();
    const visibleDays = days.filter((day) =>
        support
            ? day.support_loss != null
            : day.compared_hours > 0 ||
              day.outage_hours > 0 ||
              day.no_forecast_hours > 0 ||
              day.hours.length > 0,
    );
    if (visibleDays.length === 0) return null;

    function dayStatus(day: ErrorCostDay) {
        if (support) return t("group_not_calculated");
        if (day.compared_hours === 0 && day.no_forecast_hours > 0) {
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
                {(["imbalance", "kupst", "support"] as const).map(
                    (name) =>
                        (name !== "support" || data.support_loss) && (
                            <button
                                key={name}
                                type="button"
                                className={`button secondary error-cost-metric-btn${metric === name ? " is-active" : ""}`}
                                aria-pressed={metric === name}
                                onClick={() => onMetric(name)}
                            >
                                {t(
                                    name === "support"
                                        ? "support_title"
                                        : `${name}_short`,
                                )}
                            </button>
                        ),
                )}
            </div>

            <div className="error-cost-days-list">
                <div className="error-cost-days-header" aria-hidden="true">
                    <span>{t("col_day")}</span>
                    {hasPlan && <span>{planTitle}</span>}
                    {showComparison && <span>{t("forecast_short")}</span>}
                    {showComparison && hasPlan && <span>{t("col_diff")}</span>}
                    <span />
                </div>
                {visibleDays.map((day) => {
                    const planOpen =
                        metric === "imbalance" &&
                        day.compared_plan_imbalance_open;
                    const forecastOpen =
                        metric === "imbalance" &&
                        day.compared_forecast_imbalance_open;
                    const {
                        plan,
                        forecast,
                        difference,
                        count,
                        lowerBound,
                        excludedAmount,
                        excludedCount,
                        excludedLowerBound,
                    } = dayAmounts(day, metric);
                    const loss = support ? day.support_loss : undefined;
                    const hasValue =
                        forecast != null ||
                        plan != null ||
                        loss?.candidate_mwh != null;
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
                            {hasValue ? (
                                <>
                                    {hasPlan && (
                                        <span className="error-cost-num error-cost-day-val">
                                            <span className="error-cost-mobile-label">
                                                {planTitle}
                                            </span>
                                            {loss && plan == null ? (
                                                <SupportEnergy loss={loss} />
                                            ) : (
                                                <CostAmount
                                                    value={plan}
                                                    lowerBound={lowerBound}
                                                />
                                            )}
                                            {planOpen && <OpenTag />}
                                        </span>
                                    )}
                                    {forecast != null && (
                                        <span className="error-cost-num error-cost-day-val">
                                            <span className="error-cost-mobile-label">
                                                {t("forecast_short")}
                                            </span>
                                            {formatWholeTl(
                                                wholeTl(forecast),
                                                locale,
                                            )}
                                            {forecastOpen && <OpenTag />}
                                        </span>
                                    )}
                                    {hasPlan && forecast != null && (
                                        <span className="error-cost-num error-cost-day-diff">
                                            <DifferenceText
                                                difference={difference}
                                                locale={locale}
                                            />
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
                            {support ? (
                                <SupportDayCoverage loss={loss} />
                            ) : (
                                <span className="error-cost-day-coverage fine">
                                    {count != null &&
                                        t("day_compared_count", { count })}
                                    {showPlan &&
                                        excludedCount != null &&
                                        excludedAmount != null && (
                                            <>
                                                {" "}
                                                ·{" "}
                                                {t("plan_only", {
                                                    count: excludedCount,
                                                })}{" "}
                                                <CostAmount
                                                    value={excludedAmount}
                                                    lowerBound={
                                                        excludedLowerBound
                                                    }
                                                />
                                                {metric === "imbalance" &&
                                                    day.no_forecast_imbalance_open && (
                                                        <OpenTag />
                                                    )}
                                            </>
                                        )}
                                </span>
                            )}
                        </button>
                    );
                })}
            </div>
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
                <SupportFigures
                    loaded={loaded}
                    segments={loaded.support_billing ?? []}
                />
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

    return (
        <div className="error-cost-body">
            <CostEstimate data={loaded} />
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
    const [requestedMetric, setMetric] = useState<CostMetric>("imbalance");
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
                        .filter(
                            (d) =>
                                d.hours.length > 0 &&
                                (requestedMetric !== "support" ||
                                    !loaded.support_loss ||
                                    d.support_loss),
                        );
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
                                data={loaded}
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
                            metric={
                                requestedMetric === "support" &&
                                !loaded.support_loss
                                    ? "imbalance"
                                    : requestedMetric
                            }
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
