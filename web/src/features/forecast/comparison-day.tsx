import { useTranslations } from "next-intl";
import type { Ref } from "react";
import { useFormat } from "@/lib/format/use-format";
import { Notice } from "@/ui/ui";
import { useCodeLabel } from "@/ui/vocabulary";
import type { ComparisonDayData } from "./comparison-figures";
import { ErrorCard } from "./comparison-scores";
import { HourlyComparison } from "./hourly-comparison";

type DayNavigation = {
    previous: boolean;
    next: boolean;
    step: (direction: -1 | 1) => void;
    back: () => void;
};

export function useComparisonReason() {
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    return (reason: ComparisonDayData["reason"]) =>
        reason ? reasonLabel(reason, "") : "";
}

export function ComparisonDay({
    day,
    intervalMinutes,
    timezone,
    single = false,
    inRange = false,
    heading,
    navigation,
}: {
    day: ComparisonDayData;
    intervalMinutes: number;
    timezone: string;
    single?: boolean;
    inRange?: boolean;
    heading?: Ref<HTMLHeadingElement>;
    navigation?: DayNavigation;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const reason = useComparisonReason();
    const headingLevel = single ? "h3" : "h4";
    const reasonText = day.compared_intervals === 0 ? reason(day.reason) : "";
    return (
        <section className="comparison-day">
            <div className="comparison-day-heading">
                <h3
                    ref={heading}
                    tabIndex={inRange ? -1 : undefined}
                    aria-live={inRange ? "polite" : undefined}
                >
                    <time dateTime={day.date}>{format.day(day.date)}</time>
                </h3>
                {navigation && (
                    <div className="comparison-day-nav">
                        <button
                            key="back"
                            type="button"
                            className="button secondary comparison-back"
                            onClick={navigation.back}
                        >
                            {t("back_to_days")}
                        </button>
                        {navigation.previous && (
                            <button
                                key="previous"
                                type="button"
                                className="button secondary"
                                aria-label={t("previous_day")}
                                onClick={() => navigation.step(1)}
                            >
                                ←
                            </button>
                        )}
                        {navigation.next && (
                            <button
                                key="next"
                                type="button"
                                className="button secondary"
                                aria-label={t("next_day")}
                                onClick={() => navigation.step(-1)}
                            >
                                →
                            </button>
                        )}
                    </div>
                )}
                {day.provisional_production !== "none" && (
                    <span className="fine">{t("provisional_production")}</span>
                )}
                {day.forecast_slot_at && (
                    <time className="fine" dateTime={day.forecast_slot_at}>
                        {t("forecast_time_value", {
                            reference: format.time(
                                day.forecast_slot_at,
                                timezone,
                            ),
                        })}
                    </time>
                )}
            </div>
            {reasonText &&
                (single ? (
                    <Notice>{reasonText}</Notice>
                ) : (
                    <p className="fine">{reasonText}</p>
                ))}
            {day.compared_intervals > 0 && (
                <ErrorCard
                    headingLevel={headingLevel}
                    intervalMinutes={intervalMinutes}
                    planState={day.plan_state}
                    forecastTotal={day.forecast_error_total_mwh}
                    forecastAverage={day.forecast_error_average_mwh}
                    planTotal={day.plan_error_total_mwh}
                    planAverage={day.plan_error_average_mwh}
                    lowerError={day.lower_error}
                />
            )}
            {day.hours.length > 0 && (
                <HourlyComparison
                    day={day}
                    intervalMinutes={intervalMinutes}
                    timezone={timezone}
                    headingLevel={headingLevel}
                />
            )}
        </section>
    );
}
