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
    type ErrorCostData,
    type ErrorCostHour,
} from "./error-cost-format";

export function OpenTag() {
    const t = useTranslations("ErrorCost");
    return <small className="error-cost-open">{t("not_final_tag")}</small>;
}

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
    const isCalculated =
        hour.group !== "not_calculated" ||
        hour.plan_kupst_tl != null ||
        hour.forecast_kupst_tl != null;

    const hasForecastSum =
        hour.forecast_imbalance_tl != null || hour.forecast_kupst_tl != null;

    return (
        <details className="error-cost-hour-card">
            <summary className="error-cost-hour-summary">
                <span className="error-cost-hour-top">
                    <span className="error-cost-hour-title">
                        <span className="error-cost-hour-clock">
                            <time dateTime={hour.start}>
                                {clock(hour.start)}
                            </time>
                            –<time dateTime={hour.end}>{clock(hour.end)}</time>
                        </span>
                        <GroupNote hour={hour} />
                    </span>
                    <span
                        className="error-cost-chevron error-cost-hour-chevron"
                        aria-hidden="true"
                    >
                        ›
                    </span>
                </span>
                {isCalculated && (
                    <span
                        className={`error-cost-hour-sums${showPlan && hasForecastSum ? " is-pair" : ""}`}
                    >
                        <span
                            className="error-cost-hour-sum-head fine"
                            aria-hidden="true"
                        >
                            <span />
                            {showPlan && <span>{t("plan_short")}</span>}
                            {hasForecastSum && (
                                <span>{t("forecast_short")}</span>
                            )}
                        </span>
                        <span className="error-cost-hour-sum-row">
                            <span className="fine">{t("imbalance_short")}</span>
                            {showPlan && (
                                <span className="error-cost-num">
                                    <MoneyCell
                                        value={hour.plan_imbalance_tl}
                                        locale={locale}
                                    />
                                </span>
                            )}
                            {hasForecastSum && (
                                <strong className="error-cost-num">
                                    <MoneyCell
                                        value={hour.forecast_imbalance_tl}
                                        locale={locale}
                                    />
                                </strong>
                            )}
                        </span>
                        <span className="error-cost-hour-sum-row">
                            <span className="fine">{t("kupst_short")}</span>
                            {showPlan && (
                                <span className="error-cost-num">
                                    <MoneyCell
                                        value={hour.plan_kupst_tl}
                                        locale={locale}
                                    />
                                </span>
                            )}
                            {hasForecastSum && (
                                <strong className="error-cost-num">
                                    <MoneyCell
                                        value={hour.forecast_kupst_tl}
                                        locale={locale}
                                    />
                                </strong>
                            )}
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
    basis,
    planMode,
    timezone,
    showPlan,
    previousDay,
    nextDay,
    onSelectDay,
    onClose,
}: {
    day: ErrorCostDay;
    basis: ErrorCostData["production_basis"];
    planMode: ErrorCostData["plan_mode"];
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
                <p className="fine">
                    {day.compared_hours > 0
                        ? t("day_compared_count", { count: day.compared_hours })
                        : t("day_no_compared")}
                    {day.forecast_calculated_afterwards &&
                        ` · ${t("day_calculated_afterwards")}`}
                </p>
                <p className="fine">
                    {day.provisional_production
                        ? t("basis_provisional")
                        : basis === "settled"
                          ? t("basis_settled")
                          : t("basis_estimated")}{" "}
                    {planMode === "unpublished_2027"
                        ? t("plan_unpublished_2027")
                        : planMode === "paired" && t("basis_first_plan")}{" "}
                    {t("past_outages")}{" "}
                    {day.outage_hours > 0 &&
                        t("outage_count", { count: day.outage_hours })}
                </p>
                <dl className="error-cost-rows">
                    {(
                        [
                            [
                                t("by_plan"),
                                showPlan ? day.compared_plan : null,
                                day.compared_plan_imbalance_open,
                            ],
                            [
                                t("by_forecast"),
                                day.compared_forecast,
                                day.compared_forecast_imbalance_open,
                            ],
                            [
                                t("col_diff"),
                                showPlan ? day.compared_difference : null,
                                day.compared_plan_imbalance_open ||
                                    day.compared_forecast_imbalance_open,
                            ],
                            [
                                t("plan_only", {
                                    count: day.no_forecast_hours,
                                }),
                                showPlan ? day.no_forecast_plan : null,
                                day.no_forecast_imbalance_open,
                            ],
                        ] as const
                    ).map(
                        ([label, pair, open]) =>
                            pair && (
                                <div className="error-cost-row" key={label}>
                                    <dt>{label}</dt>
                                    <dd className="error-cost-num">
                                        {t("excluded_amounts", {
                                            imbalance: formatWholeTl(
                                                wholeTl(pair.imbalance_tl),
                                                locale,
                                            ),
                                            kupst: formatWholeTl(
                                                wholeTl(pair.kupst_tl),
                                                locale,
                                            ),
                                        })}
                                        {open && <OpenTag />}
                                    </dd>
                                </div>
                            ),
                    )}
                </dl>
            </header>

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
                                                        hour.forecast_kupst_tl !=
                                                            null ||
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
