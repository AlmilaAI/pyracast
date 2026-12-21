import { useTranslations } from "next-intl";
import type { Ref } from "react";
import { useFormat } from "@/lib/format/use-format";
import { useCodeLabel } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { headToHead, type ComparisonDayData } from "./comparison-figures";
import { DayScores } from "./comparison-scores";
import { ForecastBasisLine } from "./panel/forecast-basis";
import { HourlyComparison } from "./hourly-comparison";

type DayNavigation = {
    previous: boolean;
    next: boolean;
    step: (direction: -1 | 1) => void;
    back: () => void;
};

export function useComparisonReason() {
    const t = useTranslations("ForecastPerformance");
    const forecastT = useTranslations("Forecast");
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    const { manage } = useWorkspaceCapabilities();
    return (reason: ComparisonDayData["reason"], help = false) => {
        const fallback = t("production_or_reference_data_is_unavailable");
        const label = reason ? reasonLabel(reason, fallback) : fallback;
        return help && reason === "outage_impact_unknown" && manage
            ? `${label}. ${forecastT("outageHelp")}`
            : label;
    };
}

export function ComparisonDay({
    day,
    hasPlan,
    timezone,
    provisional,
    productionNotice,
    hourlyFallbackNotice,
    heading,
    navigation,
    showReason,
}: {
    day: ComparisonDayData;
    hasPlan: boolean;
    timezone: string;
    provisional?: boolean;
    productionNotice?: string;
    hourlyFallbackNotice?: string;
    heading?: Ref<HTMLHeadingElement>;
    navigation?: DayNavigation;
    showReason: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const reason = useComparisonReason();
    const slot = day.forecast_slot_at ?? day.issue?.slot_at;
    const showScores =
        day.measured_energy_mwh != null || day.matched_intervals > 0;
    const plan = day.plan_comparison;
    const showHours =
        day.hours.length > 0 ||
        plan?.hours.some((hour) => hour.planned_energy_mwh != null);
    return (
        <section className="comparison-day">
            <div className="comparison-day-heading">
                <h3
                    ref={heading}
                    tabIndex={navigation ? -1 : undefined}
                    aria-live={navigation ? "polite" : undefined}
                >
                    <time dateTime={day.date}>{format.day(day.date)}</time>
                </h3>
                {navigation && (
                    <div className="comparison-day-nav">
                        {navigation.previous && (
                            <button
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
                                type="button"
                                className="button secondary"
                                aria-label={t("next_day")}
                                onClick={() => navigation.step(-1)}
                            >
                                →
                            </button>
                        )}
                        <button
                            type="button"
                            className="button secondary comparison-back"
                            onClick={navigation.back}
                        >
                            {t("back_to_days")}
                        </button>
                    </div>
                )}
                {provisional && (
                    <span className="fine">{t("provisional_production")}</span>
                )}
                {slot && (
                    <time className="fine" dateTime={slot}>
                        {t("forecast_time_value", {
                            reference: format.time(slot, timezone),
                        })}
                    </time>
                )}
            </div>
            <ForecastBasisLine
                basis={day.forecast_basis}
                plan={plan?.forecast_basis}
            />
            {productionNotice && <p className="fine">{productionNotice}</p>}
            {showScores &&
                plan?.measurement_basis_matches &&
                (slot || day.predicted_energy_mwh != null) &&
                !headToHead(day) && (
                    <p className="fine">{t("not_compared_with_plan")}</p>
                )}
            {showReason &&
                day.reason &&
                (day.matched_intervals === 0 ||
                    day.reason === "outage_impact_unknown") && (
                    <p className="fine">{reason(day.reason, true)}</p>
                )}
            {(showScores ||
                (day.reason !== "production_not_in_yet" &&
                    (plan?.planned_energy_mwh != null ||
                        day.counted_forecasts != null))) && (
                <>
                    {hourlyFallbackNotice && (
                        <p className="fine">{hourlyFallbackNotice}</p>
                    )}
                    <DayScores
                        day={day}
                        hasPlan={hasPlan}
                        timezone={timezone}
                    />
                </>
            )}
            {showHours &&
                (showScores || day.reason !== "production_not_in_yet") && (
                    <HourlyComparison day={day} timezone={timezone} />
                )}
        </section>
    );
}
