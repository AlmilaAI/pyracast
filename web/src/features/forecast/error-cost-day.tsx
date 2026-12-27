import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef } from "react";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import { MissingCell } from "./comparison-scores";
import {
    formatDayWithYear,
    formatPriceTl,
    formatWholeTl,
    wholeTl,
    type ErrorCostDay,
    type ErrorCostHour,
} from "./error-cost-format";

function MoneyCell({
    value,
    locale,
}: {
    value: string | null;
    locale: string;
}) {
    if (value == null) return <MissingCell />;
    return <>{formatWholeTl(wholeTl(value), locale)}</>;
}

function EnergyCell({ value }: { value: number | null }) {
    const format = useFormat();
    const units = usePlantUnits();
    return value == null ? <MissingCell /> : <>{format.hourly(value, units)}</>;
}

function GroupNote({ hour }: { hour: ErrorCostHour }) {
    const t = useTranslations("ErrorCost");
    if (hour.group === "compared") return null;
    if (hour.group === "outage")
        return <span className="error-cost-tag">{t("group_outage")}</span>;
    if (hour.group === "no_forecast")
        return <span className="error-cost-tag">{t("group_no_forecast")}</span>;
    const key = hour.reason
        ? (`reason_${hour.reason}` as const)
        : "group_not_calculated";
    return <span className="error-cost-tag">{t(key)}</span>;
}

function HourCard({
    hour,
    clock,
    locale,
    showPlan,
}: {
    hour: ErrorCostHour;
    clock: (instant: string) => string;
    locale: string;
    showPlan: boolean;
}) {
    const t = useTranslations("ErrorCost");
    const units = usePlantUnits();
    const ptf = formatPriceTl(hour.ptf, locale);
    const smf = formatPriceTl(hour.smf, locale);
    const dir = hour.direction ? t(`direction_${hour.direction}`) : null;
    const isCalculated = hour.group !== "not_calculated";

    return (
        <details className="error-cost-hour-card">
            <summary className="error-cost-hour-summary">
                <span className="error-cost-hour-top">
                    <span className="error-cost-hour-clock">
                        <time dateTime={hour.start}>{clock(hour.start)}</time>–
                        <time dateTime={hour.end}>{clock(hour.end)}</time>
                    </span>
                    <GroupNote hour={hour} />
                </span>
                {isCalculated && (
                    <span className="error-cost-hour-sums">
                        <span className="error-cost-hour-sum-row">
                            <span className="fine">{t("imbalance_short")}</span>
                            <span className="error-cost-num">
                                {showPlan && (
                                    <>
                                        <span className="fine">
                                            {t("plan_short")}
                                        </span>{" "}
                                        <MoneyCell
                                            value={hour.plan_imbalance_tl}
                                            locale={locale}
                                        />
                                        {hour.forecast_imbalance_tl != null &&
                                            " · "}
                                    </>
                                )}
                                {hour.forecast_imbalance_tl != null && (
                                    <>
                                        <span className="fine">
                                            {t("forecast_short")}
                                        </span>{" "}
                                        <strong>
                                            <MoneyCell
                                                value={
                                                    hour.forecast_imbalance_tl
                                                }
                                                locale={locale}
                                            />
                                        </strong>
                                    </>
                                )}
                            </span>
                        </span>
                        <span className="error-cost-hour-sum-row">
                            <span className="fine">{t("kupst_short")}</span>
                            <span className="error-cost-num">
                                {showPlan && (
                                    <>
                                        <span className="fine">
                                            {t("plan_short")}
                                        </span>{" "}
                                        <MoneyCell
                                            value={hour.plan_kupst_tl}
                                            locale={locale}
                                        />
                                        {hour.forecast_kupst_tl != null &&
                                            " · "}
                                    </>
                                )}
                                {hour.forecast_kupst_tl != null && (
                                    <>
                                        <span className="fine">
                                            {t("forecast_short")}
                                        </span>{" "}
                                        <strong>
                                            <MoneyCell
                                                value={hour.forecast_kupst_tl}
                                                locale={locale}
                                            />
                                        </strong>
                                    </>
                                )}
                            </span>
                        </span>
                    </span>
                )}
            </summary>
            <dl className="error-cost-hour-details">
                <div>
                    <dt>{t("actual", { unit: units.energy })}</dt>
                    <dd>
                        <EnergyCell value={hour.actual_energy_mwh} />
                    </dd>
                </div>
                {showPlan && (
                    <div>
                        <dt>{t("plan", { unit: units.energy })}</dt>
                        <dd>
                            <EnergyCell value={hour.planned_energy_mwh} />
                        </dd>
                    </div>
                )}
                <div>
                    <dt>{t("forecast", { unit: units.energy })}</dt>
                    <dd>
                        <EnergyCell value={hour.forecast_energy_mwh} />
                    </dd>
                </div>
                <div>
                    <dt>{t("ptf")}</dt>
                    <dd>{ptf ?? <MissingCell />}</dd>
                </div>
                <div>
                    <dt>{t("smf")}</dt>
                    <dd>{smf ?? <MissingCell />}</dd>
                </div>
                <div>
                    <dt>{t("system_direction")}</dt>
                    <dd>{dir ?? <MissingCell />}</dd>
                </div>
            </dl>
        </details>
    );
}

export function ErrorCostDayView({
    day,
    timezone,
    showPlan,
    previousDay,
    nextDay,
    onSelectDay,
    onClose,
}: {
    day: ErrorCostDay;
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

    const clock = format.intervals(
        timezone,
        day.hours.map((hour) => [hour.start, hour.end] as const),
    );

    return (
        <section
            className="error-cost-day"
            aria-labelledby="error-cost-day-heading"
        >
            <div className="error-cost-day-bar">
                <button type="button" className="back-button" onClick={onClose}>
                    {t("back_to_month")}
                </button>
                <div className="error-cost-nav-arrows">
                    <button
                        type="button"
                        className="button secondary icon-button"
                        disabled={!previousDay}
                        aria-label={t("previous_day")}
                        onClick={() => previousDay && onSelectDay(previousDay)}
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

            <div className="error-cost-day-head">
                <h3 id="error-cost-day-heading" ref={headingRef} tabIndex={-1}>
                    {formatDayWithYear(day.date, locale)}
                </h3>
                <p className="fine">
                    {day.compared_hours > 0
                        ? t("day_compared_count", { count: day.compared_hours })
                        : t("day_no_compared")}
                    {day.forecast_calculated_afterwards &&
                        ` · ${t("day_calculated_afterwards")}`}
                </p>
            </div>

            {day.hours.length === 0 ? (
                <p className="fine">{t("day_empty")}</p>
            ) : (
                <>
                    <div className="error-cost-mobile-hours">
                        {day.hours.map((hour) => (
                            <HourCard
                                key={hour.start}
                                hour={hour}
                                clock={clock}
                                locale={locale}
                                showPlan={showPlan}
                            />
                        ))}
                    </div>

                    <div className="error-cost-desktop-hours">
                        <ScrollRegion label={t("hours_table_label")}>
                            <table className="comparison-values error-cost-hours-table">
                                <thead>
                                    <tr>
                                        <th scope="col">{t("col_hour")}</th>
                                        <th scope="col">
                                            {t("actual", {
                                                unit: units.energy,
                                            })}
                                        </th>
                                        {showPlan && (
                                            <th scope="col">
                                                {t("plan", {
                                                    unit: units.energy,
                                                })}
                                            </th>
                                        )}
                                        <th scope="col">
                                            {t("forecast", {
                                                unit: units.energy,
                                            })}
                                        </th>
                                        <th scope="col">{t("ptf")}</th>
                                        <th scope="col">{t("smf")}</th>
                                        <th scope="col">
                                            {t("system_direction")}
                                        </th>
                                        <th scope="col">
                                            {t("col_imbalance")}
                                        </th>
                                        <th scope="col">{t("col_kupst")}</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {day.hours.map((hour) => {
                                        const ptf = formatPriceTl(
                                            hour.ptf,
                                            locale,
                                        );
                                        const smf = formatPriceTl(
                                            hour.smf,
                                            locale,
                                        );
                                        const dir = hour.direction
                                            ? t(`direction_${hour.direction}`)
                                            : null;
                                        return (
                                            <tr
                                                key={hour.start}
                                                className={
                                                    hour.group !== "compared"
                                                        ? "error-cost-row-muted"
                                                        : undefined
                                                }
                                            >
                                                <th scope="row">
                                                    <span className="error-cost-hour-clock">
                                                        <time
                                                            dateTime={
                                                                hour.start
                                                            }
                                                        >
                                                            {clock(hour.start)}
                                                        </time>
                                                        –
                                                        <time
                                                            dateTime={hour.end}
                                                        >
                                                            {clock(hour.end)}
                                                        </time>
                                                    </span>
                                                    <GroupNote hour={hour} />
                                                </th>
                                                <td>
                                                    <EnergyCell
                                                        value={
                                                            hour.actual_energy_mwh
                                                        }
                                                    />
                                                </td>
                                                {showPlan && (
                                                    <td>
                                                        <EnergyCell
                                                            value={
                                                                hour.planned_energy_mwh
                                                            }
                                                        />
                                                    </td>
                                                )}
                                                <td>
                                                    <EnergyCell
                                                        value={
                                                            hour.forecast_energy_mwh
                                                        }
                                                    />
                                                </td>
                                                <td>
                                                    {ptf ?? <MissingCell />}
                                                </td>
                                                <td>
                                                    {smf ?? <MissingCell />}
                                                </td>
                                                <td>
                                                    {dir ?? <MissingCell />}
                                                </td>
                                                <td>
                                                    {showPlan && (
                                                        <div className="error-cost-cell-pair">
                                                            <span className="fine">
                                                                {t(
                                                                    "plan_short",
                                                                )}
                                                            </span>{" "}
                                                            <MoneyCell
                                                                value={
                                                                    hour.plan_imbalance_tl
                                                                }
                                                                locale={locale}
                                                            />
                                                        </div>
                                                    )}
                                                    {(hour.group ===
                                                        "compared" ||
                                                        !showPlan) && (
                                                        <div className="error-cost-cell-pair">
                                                            <span className="fine">
                                                                {t(
                                                                    "forecast_short",
                                                                )}
                                                            </span>{" "}
                                                            <MoneyCell
                                                                value={
                                                                    hour.forecast_imbalance_tl
                                                                }
                                                                locale={locale}
                                                            />
                                                        </div>
                                                    )}
                                                </td>
                                                <td>
                                                    {showPlan && (
                                                        <div className="error-cost-cell-pair">
                                                            <span className="fine">
                                                                {t(
                                                                    "plan_short",
                                                                )}
                                                            </span>{" "}
                                                            <MoneyCell
                                                                value={
                                                                    hour.plan_kupst_tl
                                                                }
                                                                locale={locale}
                                                            />
                                                        </div>
                                                    )}
                                                    {(hour.group ===
                                                        "compared" ||
                                                        !showPlan) && (
                                                        <div className="error-cost-cell-pair">
                                                            <span className="fine">
                                                                {t(
                                                                    "forecast_short",
                                                                )}
                                                            </span>{" "}
                                                            <MoneyCell
                                                                value={
                                                                    hour.forecast_kupst_tl
                                                                }
                                                                locale={locale}
                                                            />
                                                        </div>
                                                    )}
                                                </td>
                                            </tr>
                                        );
                                    })}
                                </tbody>
                            </table>
                        </ScrollRegion>
                    </div>
                </>
            )}
        </section>
    );
}
