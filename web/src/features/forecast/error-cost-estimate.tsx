import { useLocale, useTranslations } from "next-intl";
import { Notice } from "@/ui/ui";
import { MissingCell } from "./comparison-scores";
import {
    formatAbsWholeTl,
    formatDayShort,
    formatDayWithYear,
    formatWholeTl,
    wholeTl,
    type BillingSegment,
    type ErrorCostData,
    type ErrorCostDay,
} from "./error-cost-format";

export function OpenTag() {
    const t = useTranslations("ErrorCost");
    return <small className="error-cost-open">{t("not_final_tag")}</small>;
}

export function DifferenceText({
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

export function CostAmount({
    value,
    lowerBound,
}: {
    value: string | null;
    lowerBound?: boolean;
}) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    if (value == null) return <MissingCell />;
    const amount = formatWholeTl(wholeTl(value), locale);
    return lowerBound ? t("at_least", { amount }) : amount;
}

function Coverage({ count, total }: { count: number; total: number }) {
    const t = useTranslations("ErrorCost");
    return (
        <small className="fine">
            {count === total
                ? t("counted_hours", { count })
                : t("partial_hours", { count, total })}
        </small>
    );
}

function KupstTitle({ data }: { data: ErrorCostData }) {
    const t = useTranslations("ErrorCost");
    return data.plan_mode === "paired"
        ? t(data.kupst_plan === "last" ? "kupst_last" : "kupst_first")
        : t("kupst_title");
}

function CostFigures({
    title,
    hours,
    total,
    lowerBound,
    plan,
    forecast,
    difference,
    locale,
    showPlan,
    planOpen,
    forecastOpen,
}: {
    title: React.ReactNode;
    hours?: number;
    total: number;
    lowerBound?: boolean;
    planOpen?: boolean;
    forecastOpen?: boolean;
    plan: string | null;
    forecast: string | null;
    difference?: string | null;
    locale: string;
    showPlan: boolean;
}) {
    const t = useTranslations("ErrorCost");
    return (
        <section className="error-cost-figures">
            <h3>
                {title}{" "}
                {hours != null && <Coverage count={hours} total={total} />}
            </h3>
            {forecast != null && (
                <dl className="error-cost-rows">
                    {showPlan && plan != null && (
                        <div className="error-cost-row">
                            <dt>{t("plan_short")}</dt>
                            <dd className="error-cost-num">
                                <CostAmount
                                    value={plan}
                                    lowerBound={lowerBound}
                                />
                                {planOpen && <OpenTag />}
                            </dd>
                        </div>
                    )}
                    <div className="error-cost-row">
                        <dt>{t("forecast_short")}</dt>
                        <dd className="error-cost-num">
                            {formatWholeTl(wholeTl(forecast), locale)}
                            {forecastOpen && <OpenTag />}
                        </dd>
                    </div>
                    {showPlan && difference != null && (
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
            )}
        </section>
    );
}

function ScopeNote({
    basis,
    segments,
    showPlan,
}: {
    basis: ErrorCostData["production_basis"];
    segments: BillingSegment[];
    showPlan: boolean;
}) {
    const locale = useLocale();
    const t = useTranslations("ErrorCost");
    const first = segments[0];
    const parties =
        first &&
        segments.every(
            (segment) =>
                segment.seller === first.seller &&
                segment.seller_other === first.seller_other,
        )
            ? [first]
            : segments;
    const billed = parties.map((segment) => {
        const seller =
            segment.seller === "other"
                ? segment.seller_other || t("seller_other")
                : t(`seller_${segment.seller}`);
        if (parties.length === 1) return seller;
        const firstDay = formatDayShort(segment.from_day, locale);
        const span =
            segment.from_day === segment.to_day
                ? firstDay
                : `${firstDay}–${formatDayShort(segment.to_day, locale)}`;
        return t("billed_span", { span, seller });
    });
    return (
        <>
            <p className="fine error-cost-basis">
                {basis === "settled"
                    ? t("basis_settled")
                    : basis === "provisional"
                      ? t("basis_provisional")
                      : t("basis_estimated")}{" "}
                {showPlan ? t("basis_first_plan") : t("plan_unpublished_2027")}
            </p>
            <p className="fine">
                {t("billed_to", { seller: billed.join(" · ") })}{" "}
                {segments.some((s) => s.seller === "self") && t("billed_self")}{" "}
                {segments.some((s) => s.seller !== "self") && t("billed_other")}
            </p>
        </>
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
    billing,
    data,
    showPlan,
}: {
    loaded: ErrorCostData | ErrorCostDay;
    billing: BillingSegment[];
    data: ErrorCostData;
    showPlan: boolean;
}) {
    const t = useTranslations("ErrorCost");
    const hasNonCompared =
        loaded.no_forecast_hours > 0 || loaded.not_calculated_hours > 0;
    if (!hasNonCompared) return null;

    const plan = showPlan ? loaded.no_forecast_plan : null;
    return (
        <section className="error-cost-excluded">
            <h3>{showPlan ? t("excluded_title_plan") : t("excluded_title")}</h3>
            <ul className="error-cost-excluded-list">
                {loaded.no_forecast_hours > 0 && (
                    <li>
                        <span>
                            {t(
                                plan
                                    ? "excluded_plan_only"
                                    : "excluded_no_forecast",
                                {
                                    count: loaded.no_forecast_hours,
                                },
                            )}
                        </span>
                        {plan && (
                            <>
                                <ScopeNote
                                    basis={loaded.excluded_basis}
                                    segments={billing}
                                    showPlan
                                />
                                <span className="error-cost-num">
                                    {t("imbalance_short")} ·{" "}
                                    <Coverage
                                        count={plan.imbalance_hours}
                                        total={loaded.no_forecast_hours}
                                    />{" "}
                                    · <CostAmount value={plan.imbalance_tl} />
                                    {loaded.no_forecast_imbalance_open && (
                                        <OpenTag />
                                    )}
                                </span>
                                <span className="error-cost-num">
                                    <KupstTitle data={data} /> ·{" "}
                                    <Coverage
                                        count={plan.kupst_hours}
                                        total={loaded.no_forecast_hours}
                                    />{" "}
                                    ·{" "}
                                    <CostAmount
                                        value={plan.kupst_tl}
                                        lowerBound={plan.kupst_lower_bound}
                                    />
                                </span>
                            </>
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

export function CostEstimate({
    data,
    day,
}: {
    data: ErrorCostData;
    day?: ErrorCostDay;
}) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    const loaded = day ?? data;
    const showPlan = data.plan_mode !== "unpublished_2027";
    const days = day ? 1 : data.compared_days;
    const afterwards = day
        ? Number(day.forecast_calculated_afterwards)
        : data.calculated_afterwards_days;
    const sellers =
        day &&
        data.billing_segments.filter(
            (segment) =>
                segment.from_day <= day.date && day.date <= segment.to_day,
        );
    const period = day
        ? formatDayWithYear(day.date, locale)
        : new Intl.DateTimeFormat(locale, {
              day: "numeric",
              month: "long",
              year: "numeric",
              timeZone: "UTC",
          }).formatRange(new Date(data.start_date), new Date(data.end_date));
    return (
        <>
            {loaded.compared_hours > 0 && loaded.compared_forecast ? (
                <section className="error-cost-card">
                    <strong>{period}</strong>
                    <p className="fine error-cost-coverage">
                        {t("compared_coverage", {
                            hours: loaded.compared_hours,
                            days,
                        })}
                    </p>
                    {afterwards > 0 && (
                        <p className="fine">
                            {afterwards === days
                                ? t("calculated_afterwards_all")
                                : t("calculated_afterwards_some", {
                                      count: afterwards,
                                  })}
                        </p>
                    )}
                    <ScopeNote
                        basis={loaded.compared_basis}
                        segments={sellers ?? data.compared_billing}
                        showPlan={showPlan}
                    />
                    <div className="error-cost-cards">
                        <CostFigures
                            title={t("imbalance_title")}
                            hours={loaded.compared_plan?.imbalance_hours}
                            total={loaded.compared_hours}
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
                        <CostFigures
                            title={<KupstTitle data={data} />}
                            hours={loaded.compared_plan?.kupst_hours}
                            total={loaded.compared_hours}
                            lowerBound={loaded.compared_plan?.kupst_lower_bound}
                            plan={loaded.compared_plan?.kupst_tl ?? null}
                            forecast={loaded.compared_forecast.kupst_tl}
                            difference={
                                loaded.compared_difference?.kupst_tl ?? null
                            }
                            locale={locale}
                            showPlan={showPlan}
                        />
                    </div>
                </section>
            ) : (
                <Notice>
                    {day ? t("day_no_compared") : t("empty_nothing_to_compare")}
                </Notice>
            )}
            {loaded.compared_hours === 0 && !showPlan && (
                <p className="fine">{t("plan_unpublished_2027")}</p>
            )}
            <p className="fine">
                {t("past_outages")}{" "}
                {loaded.outage_hours > 0 &&
                    t("outage_count", { count: loaded.outage_hours })}
            </p>
            <ExcludedHoursSection
                loaded={loaded}
                billing={sellers ?? data.excluded_billing}
                data={data}
                showPlan={showPlan}
            />
        </>
    );
}
