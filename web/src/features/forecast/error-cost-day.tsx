import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    CostEstimate,
    CostAmount,
    DifferenceText,
    SupportEnergy,
} from "./error-cost-estimate";
import { MissingCell } from "./missing-cell";
import {
    formatDayWithYear,
    formatPriceTl,
    type ErrorCostDay,
    type ErrorCostData,
    type ErrorCostHour,
} from "./error-cost-format";

function GroupNote({ hour }: { hour: ErrorCostHour }) {
    const t = useTranslations("ErrorCost");
    const note =
        hour.group === "compared"
            ? null
            : hour.group === "no_forecast"
              ? t("group_no_forecast")
              : hour.reason
                ? t(`reason_${hour.reason}`)
                : t("group_not_calculated");
    return (
        <>
            {hour.outage && (
                <span className="error-cost-tag">{t("group_outage")}</span>
            )}
            {note && <span className="error-cost-tag">{note}</span>}
            {hour.imbalance_open && (
                <span className="error-cost-tag">{t("not_final_tag")}</span>
            )}
        </>
    );
}

function HourSupport({ hour }: { hour: ErrorCostHour }) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    const loss = hour.support_loss;
    if (!loss) return null;
    const plan = loss.total_tl;
    if (plan == null && loss.candidate_mwh == null)
        return t("group_not_calculated");
    if (
        plan != null &&
        Number(plan) === 0 &&
        !Number(loss.forecast_tl) &&
        !Number(loss.difference_tl)
    ) {
        return (
            <span className="error-cost-hour-support">
                <CostAmount value={plan} />
            </span>
        );
    }
    return (
        <span className="error-cost-hour-support">
            <span>
                {t("support_cut")} · <SupportEnergy loss={loss} />
            </span>
            {plan != null && (
                <strong>
                    <CostAmount value={plan} lowerBound={loss.lower_bound} />
                </strong>
            )}
            {loss.forecast_tl != null && (
                <span>
                    {t("forecast_short")} ·{" "}
                    <CostAmount value={loss.forecast_tl} />
                </span>
            )}
            {loss.difference_tl != null && (
                <DifferenceText
                    difference={loss.difference_tl}
                    locale={locale}
                />
            )}
        </span>
    );
}

export function ErrorCostDayView({
    day,
    data,
    timezone,
    showPlan,
    previousDay,
    nextDay,
    onSelectDay,
    onClose,
}: {
    day: ErrorCostDay;
    data: ErrorCostData;
    timezone: string;
    showPlan: boolean;
    previousDay?: string;
    nextDay?: string;
    onSelectDay: (date: string) => void;
    onClose: () => void;
}) {
    const t = useTranslations("ErrorCost");
    const locale = useLocale();
    const format = useFormat();
    const units = usePlantUnits();
    const headingRef = useRef<HTMLHeadingElement>(null);

    useEffect(() => {
        headingRef.current?.focus({ preventScroll: true });
    }, [day.date]);

    const last = data.kupst_plan === "last" || day.support_loss != null;
    const lowerBound = Boolean(
        day.compared_plan?.kupst_lower_bound ||
        day.no_forecast_plan?.kupst_lower_bound,
    );
    const clock = format.intervals(
        timezone,
        day.hours.map((hour) => [hour.start, hour.end] as const),
    );

    const unit = { unit: units.energy };
    const headings = [
        t("actual", unit),
        ...(showPlan ? [t("plan", unit)] : []),
        ...(last ? [t("last_plan", unit)] : []),
        t("forecast", unit),
        t("ptf"),
        t("smf"),
        t("system_direction"),
    ];
    const energy = (value?: number | null) =>
        value == null ? null : format.hourly(value, units);
    const rows = day.hours.map((hour) => ({
        hour,
        title: (
            <>
                <span className="error-cost-hour-clock">
                    <time dateTime={hour.start}>{clock(hour.start)}</time>–
                    <time dateTime={hour.end}>{clock(hour.end)}</time>
                </span>
                <GroupNote hour={hour} />
            </>
        ),
        details: [
            energy(hour.actual_energy_mwh),
            ...(showPlan ? [energy(hour.planned_energy_mwh)] : []),
            ...(last ? [energy(hour.final_plan_mwh)] : []),
            energy(hour.forecast_energy_mwh),
            formatPriceTl(hour.ptf, locale),
            formatPriceTl(hour.smf, locale),
            hour.direction ? t(`direction_${hour.direction}`) : null,
        ],
        costs: (["imbalance", "kupst"] as const).map((metric) => ({
            metric,
            plan: (
                <CostAmount
                    value={hour[`plan_${metric}_tl`]}
                    lowerBound={metric === "kupst" && lowerBound}
                />
            ),
            forecast: <CostAmount value={hour[`forecast_${metric}_tl`]} />,
        })),
        hasForecast:
            hour.forecast_imbalance_tl != null ||
            hour.forecast_kupst_tl != null,
    }));

    return (
        <section
            className="error-cost-day"
            aria-labelledby="error-cost-day-heading"
        >
            <header className="error-cost-day-header">
                <div className="error-cost-day-bar">
                    <button
                        type="button"
                        className="back-button"
                        onClick={onClose}
                    >
                        {t("back_to_month")}
                    </button>
                    <h2
                        id="error-cost-day-heading"
                        className="error-cost-title error-cost-day-title"
                        ref={headingRef}
                        tabIndex={-1}
                    >
                        {formatDayWithYear(day.date, locale)}
                    </h2>
                    <div className="error-cost-nav-arrows">
                        <button
                            type="button"
                            className="button secondary icon-button"
                            disabled={!previousDay}
                            aria-label={t("previous_day")}
                            onClick={() =>
                                previousDay && onSelectDay(previousDay)
                            }
                        >
                            ‹
                        </button>
                        <button
                            type="button"
                            className="button secondary icon-button"
                            disabled={!nextDay}
                            aria-label={t("next_day")}
                            onClick={() => nextDay && onSelectDay(nextDay)}
                        >
                            ›
                        </button>
                    </div>
                </div>
                <CostEstimate data={data} day={day} />
            </header>

            {day.hours.length === 0 ? (
                <p className="fine">{t("day_empty")}</p>
            ) : (
                <>
                    <div className="error-cost-mobile-hours">
                        {rows.map(
                            ({ hour, title, details, costs, hasForecast }) => (
                                <details
                                    key={hour.start}
                                    className="error-cost-hour-card"
                                >
                                    <summary className="error-cost-hour-summary">
                                        <span className="error-cost-hour-top">
                                            <span className="error-cost-hour-title">
                                                {title}
                                            </span>
                                            <span
                                                className="error-cost-chevron error-cost-hour-chevron"
                                                aria-hidden="true"
                                            >
                                                ›
                                            </span>
                                        </span>
                                        {(hour.group !== "not_calculated" ||
                                            hour.plan_kupst_tl != null ||
                                            hasForecast) && (
                                            <span
                                                className={`error-cost-hour-sums${showPlan && hasForecast ? " is-pair" : ""}`}
                                            >
                                                <span
                                                    className="error-cost-hour-sum-head fine"
                                                    aria-hidden="true"
                                                >
                                                    <span />
                                                    {showPlan && (
                                                        <span>
                                                            {t("plan_short")}
                                                        </span>
                                                    )}
                                                    {hasForecast && (
                                                        <span>
                                                            {t(
                                                                "forecast_short",
                                                            )}
                                                        </span>
                                                    )}
                                                </span>
                                                {costs.map(
                                                    ({
                                                        metric,
                                                        plan,
                                                        forecast,
                                                    }) => (
                                                        <span
                                                            key={metric}
                                                            className="error-cost-hour-sum-row"
                                                        >
                                                            <span className="fine">
                                                                {t(
                                                                    `${metric}_short`,
                                                                )}
                                                            </span>
                                                            {showPlan && (
                                                                <span className="error-cost-num">
                                                                    {plan}
                                                                </span>
                                                            )}
                                                            {hasForecast && (
                                                                <strong className="error-cost-num">
                                                                    {forecast}
                                                                </strong>
                                                            )}
                                                        </span>
                                                    ),
                                                )}
                                            </span>
                                        )}
                                        {hour.support_loss && (
                                            <span className="error-cost-hour-sum-row">
                                                <span className="fine">
                                                    {t("support_title")}
                                                </span>
                                                <HourSupport hour={hour} />
                                            </span>
                                        )}
                                    </summary>
                                    <dl className="error-cost-hour-details">
                                        {headings.map((heading, i) => (
                                            <div key={heading}>
                                                <dt>{heading}</dt>
                                                <dd>
                                                    {details[i] ?? (
                                                        <MissingCell />
                                                    )}
                                                </dd>
                                            </div>
                                        ))}
                                    </dl>
                                </details>
                            ),
                        )}
                    </div>
                    <div className="error-cost-desktop-hours">
                        <ScrollRegion label={t("hours_table_label")}>
                            <table className="comparison-values error-cost-hours-table">
                                <thead>
                                    <tr>
                                        {[
                                            t("col_hour"),
                                            ...headings,
                                            t("col_imbalance"),
                                            t("col_kupst"),
                                            ...(day.support_loss
                                                ? [t("support_title")]
                                                : []),
                                        ].map((label) => (
                                            <th key={label} scope="col">
                                                {label}
                                            </th>
                                        ))}
                                    </tr>
                                </thead>
                                <tbody>
                                    {rows.map(
                                        ({ hour, title, details, costs }) => (
                                            <tr
                                                key={hour.start}
                                                className={
                                                    hour.group !== "compared"
                                                        ? "error-cost-row-muted"
                                                        : undefined
                                                }
                                            >
                                                <th scope="row">{title}</th>
                                                {headings.map((heading, i) => (
                                                    <td key={heading}>
                                                        {details[i] ?? (
                                                            <MissingCell />
                                                        )}
                                                    </td>
                                                ))}
                                                {costs.map(
                                                    ({
                                                        metric,
                                                        plan,
                                                        forecast,
                                                    }) => (
                                                        <td key={metric}>
                                                            {showPlan && (
                                                                <div className="error-cost-cell-pair">
                                                                    <span className="fine">
                                                                        {t(
                                                                            "plan_short",
                                                                        )}
                                                                    </span>{" "}
                                                                    {plan}
                                                                </div>
                                                            )}
                                                            {(hour.group ===
                                                                "compared" ||
                                                                hour[
                                                                    `forecast_${metric}_tl`
                                                                ] != null ||
                                                                !showPlan) && (
                                                                <div className="error-cost-cell-pair">
                                                                    <span className="fine">
                                                                        {t(
                                                                            "forecast_short",
                                                                        )}
                                                                    </span>{" "}
                                                                    {forecast}
                                                                </div>
                                                            )}
                                                        </td>
                                                    ),
                                                )}
                                                {day.support_loss && (
                                                    <td>
                                                        <HourSupport
                                                            hour={hour}
                                                        />
                                                    </td>
                                                )}
                                            </tr>
                                        ),
                                    )}
                                </tbody>
                            </table>
                        </ScrollRegion>
                    </div>
                </>
            )}
        </section>
    );
}
