import { useLocale, useTranslations } from "next-intl";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { routes } from "@/lib/routes";
import { Notice } from "@/ui/ui";
import { MissingCell } from "./missing-cell";
import {
    formatAbsWholeTl,
    formatDayShort,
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
    support = false,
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
    support?: boolean;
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
            {(forecast != null || plan != null) && (
                <dl className="error-cost-rows">
                    {showPlan && plan != null && (
                        <div className="error-cost-row">
                            <dt>
                                {t(support ? "support_plan" : "plan_short")}
                            </dt>
                            <dd className="error-cost-num">
                                <CostAmount
                                    value={plan}
                                    lowerBound={lowerBound}
                                />
                                {planOpen && <OpenTag />}
                            </dd>
                        </div>
                    )}
                    {forecast != null && (
                        <div className="error-cost-row">
                            <dt>{t("forecast_short")}</dt>
                            <dd className="error-cost-num">
                                {formatWholeTl(wholeTl(forecast), locale)}
                                {forecastOpen && <OpenTag />}
                            </dd>
                        </div>
                    )}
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

type Scope = {
    basis: ErrorCostData["production_basis"];
    segments: BillingSegment[];
};

function ScopeNote({
    basis,
    support = false,
    segments,
    showPlan,
    previous,
}: Scope & {
    support?: boolean;
    showPlan: boolean;
    previous?: Scope;
}) {
    const locale = useLocale();
    const t = useTranslations("ErrorCost");
    function billedTo(segments: BillingSegment[]) {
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
        return parties
            .map((segment) => {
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
            })
            .join(" · ");
    }
    const billed = billedTo(segments);
    return (
        <>
            {basis !== previous?.basis && (
                <p className="fine error-cost-basis">
                    {basis === "settled"
                        ? t("basis_settled")
                        : basis === "provisional"
                          ? t("basis_provisional")
                          : t("basis_estimated")}{" "}
                    {!support &&
                        !previous &&
                        (showPlan
                            ? t("basis_first_plan")
                            : t("plan_unpublished_2027"))}
                </p>
            )}
            {segments.length > 0 &&
                (!previous || billed !== billedTo(previous.segments)) && (
                    <p className="fine">
                        {t("billed_to", { seller: billed })}{" "}
                        {!support &&
                            segments.some((s) => s.seller === "self") &&
                            t("billed_self")}{" "}
                        {segments.some((s) => s.seller !== "self") &&
                            t("billed_other")}
                    </p>
                )}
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

type Loss = NonNullable<ErrorCostData["support_loss"]>;

export function SupportEnergy({
    loss,
    value = loss.candidate_mwh ?? loss.plan_mwh,
}: {
    loss: Loss;
    value?: number | null;
}) {
    const locale = useLocale();
    const t = useTranslations("ErrorCost");
    if (value == null) return null;
    const amount =
        new Intl.NumberFormat(locale, { maximumFractionDigits: 4 }).format(
            value,
        ) + " MWh";
    return loss.lower_bound ? t("at_least", { amount }) : amount;
}

function PriceLink() {
    const plant = useExportPlant();
    const t = useTranslations("ErrorCost");
    return plant.canEditSales ? (
        <AppLink
            href={routes.plant(plant.tenantId, plant.regionId, "settings", {
                view: "sales",
            })}
        >
            {t("support_enter")}
        </AppLink>
    ) : null;
}

export function SupportFigures({
    loaded,
    segments,
    previous,
}: {
    previous?: Scope;
    loaded: ErrorCostData | ErrorCostDay;
    segments: BillingSegment[];
}) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    const loss = loaded.support_loss;
    if (!loss)
        return loaded.support_pending ? (
            <p className="fine">{t("caveat_support")}</p>
        ) : null;
    const covered =
        "days" in loaded ? loaded.days.filter((d) => d.support_loss) : [];
    const first = covered.at(0);
    const last = covered.at(-1);
    const range =
        first &&
        last &&
        "days" in loaded &&
        (first.date !== loaded.start_date || last.date !== loaded.end_date)
            ? new Intl.DateTimeFormat(locale, {
                  day: "numeric",
                  month: "long",
                  timeZone: "UTC",
              }).formatRange(new Date(first.date), new Date(last.date))
            : null;
    const reasons = [
        ...NOT_CALCULATED_ORDER,
        "missing_final",
        "missing_direction",
        "missing_exchange_rate",
        "missing_support_price",
    ] as const;
    const exclusions = reasons.flatMap((reason) => {
        const count = loss.not_calculated_by_reason[reason];
        return count ? [t(`excluded_${reason}`, { count })] : [];
    });
    return (
        <section className="error-cost-support">
            <div className="error-cost-figures">
                <h3>
                    {t("support_title")}
                    {range && <small className="fine">{range}</small>}
                </h3>
                {loss.total_tl != null && (
                    <p className="error-cost-support-total">
                        <strong>
                            <CostAmount
                                value={loss.total_tl}
                                lowerBound={loss.lower_bound}
                            />
                        </strong>
                        {" · "}
                        <SupportEnergy loss={loss} value={loss.plan_mwh} />
                        {" · "}
                        {t("counted_hours", { count: loss.priced_hours })}
                    </p>
                )}
                {loss.candidate_mwh != null && (
                    <p>
                        {t("support_volume")} · <SupportEnergy loss={loss} />
                        <PriceLink />
                    </p>
                )}
                {loss.forecast_tl != null && (
                    <CostFigures
                        support
                        title={t("day_compared_count", { count: loss.hours })}
                        total={loss.hours}
                        plan={loss.plan_only_hours ? loss.plan_tl : null}
                        forecast={loss.forecast_tl}
                        difference={loss.difference_tl}
                        showPlan
                        locale={locale}
                    />
                )}
            </div>
            <div className="error-cost-support-detail">
                <p>{t("support_rule")}</p>
                {exclusions.length > 0 && (
                    <p className="fine">
                        {t("group_not_calculated")} · {exclusions.join(" · ")}
                    </p>
                )}
                {(loss.plan_mwh != null || loss.candidate_mwh != null) && (
                    <ScopeNote
                        support
                        showPlan
                        previous={previous}
                        basis={loss.provisional ? "provisional" : "settled"}
                        segments={segments}
                    />
                )}
            </div>
        </section>
    );
}

function ExcludedHoursSection({
    loaded,
    billing,
    previous,
    data,
    showPlan,
}: {
    loaded: ErrorCostData | ErrorCostDay;
    billing: BillingSegment[];
    previous?: Scope;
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
                                    previous={previous}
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

function costScopes(data: ErrorCostData, day?: ErrorCostDay) {
    const loaded = day ?? data;
    const sellers =
        day &&
        data.billing_segments.filter(
            (segment) =>
                segment.from_day <= day.date && day.date <= segment.to_day,
        );
    const compared =
        loaded.compared_hours > 0 && loaded.compared_forecast
            ? {
                  basis: loaded.compared_basis,
                  segments: sellers ?? data.compared_billing,
              }
            : undefined;
    const excluded = {
        basis: loaded.excluded_basis,
        segments: sellers ?? data.excluded_billing,
    };
    return {
        compared,
        excluded,
        support: sellers ?? data.support_billing ?? [],
    };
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
    const { compared, excluded, support } = costScopes(data, day);
    const period = day
        ? null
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
                    {period && <strong>{period}</strong>}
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
                        segments={compared?.segments ?? []}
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
            ) : loaded.support_loss ? null : (
                <Notice>
                    {day ? t("day_no_compared") : t("empty_nothing_to_compare")}
                </Notice>
            )}
            <SupportFigures
                loaded={loaded}
                segments={support}
                previous={
                    compared ?? (loaded.no_forecast_plan ? excluded : undefined)
                }
            />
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
                billing={excluded.segments}
                previous={compared}
                data={data}
                showPlan={showPlan}
            />
        </>
    );
}
