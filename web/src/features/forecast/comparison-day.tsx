import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import type { Ref } from "react";
import { StopNotice } from "@/features/plant/stop-notice";
import type { PlantScope } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { DayArrows } from "@/ui/day-nav";
import { Notice } from "@/ui/ui";
import type { ComparisonDayData, Performance } from "./comparison-figures";
import { useComparisonReason } from "./comparison-reason";
import { ErrorCard } from "./comparison-scores";
import { AssumedPlantState } from "./panel/forecast-basis";
import { ProvisionalForecastNotice } from "./provisional-forecast";

const HourlyComparison = dynamic(
    () =>
        import("./hourly-comparison").then(
            (module) => module.HourlyComparison,
            sectionUnavailable,
        ),
    { loading: () => null },
);

type DayNavigation = {
    previous?: string;
    next?: string;
    select: (day: string) => void;
    back: () => void;
};

export { useComparisonReason };

export function ComparisonUpdate({ day }: { day: ComparisonDayData }) {
    const t = useTranslations("ForecastPerformance.reasons");
    if (!day.forecast_update_state || !day.compared_intervals) return null;
    return (
        <span className="fine">
            {t(
                day.forecast_update_state === "failed"
                    ? "forecast_update_failed"
                    : "forecast_updating",
            )}
        </span>
    );
}

export function ComparisonDay({
    scope,
    day,
    beside,
    intervalMinutes,
    timezone,
    single = false,
    inRange = false,
    heading,
    navigation,
}: {
    scope: PlantScope;
    day: ComparisonDayData;
    beside: Performance["beside"];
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
    const reasonText =
        day.compared_intervals === 0
            ? reason(day.reason, day.forecast_name)
            : "";
    const scored = day.score_intervals ?? day.compared_intervals;
    const coverage = t(
        intervalMinutes === 15 ? "compared_quarters" : "compared_hours",
        { compared: scored, total: day.hours.length },
    );
    // Score evidence covers scored hours only; a day without a score still shows its output.
    const provisional = scored
        ? day.evidence.provisional
        : day.provisional_production;
    const title = (
        <h3
            ref={heading}
            tabIndex={inRange ? -1 : undefined}
            aria-live={inRange ? "polite" : undefined}
        >
            <time dateTime={day.date}>{format.day(day.date)}</time>{" "}
            {provisional !== "none" && (
                <span className="fine">
                    {t(
                        provisional === "some"
                            ? "partly_provisional"
                            : "provisional_production",
                    )}
                </span>
            )}
        </h3>
    );
    return (
        <section className="comparison-day">
            <div className="comparison-day-heading">
                {navigation ? (
                    <>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={navigation.back}
                        >
                            {t("back_to_days")}
                        </button>
                        <DayArrows
                            previous={navigation.previous}
                            next={navigation.next}
                            onSelect={navigation.select}
                        >
                            {title}
                        </DayArrows>
                    </>
                ) : (
                    title
                )}
                <ComparisonUpdate day={day} />
            </div>
            {day.assumed_state && (
                <AssumedPlantState
                    state={day.assumed_state}
                    forecastDate={day.date}
                />
            )}
            <ProvisionalForecastNotice
                recordDays={day.provisional_record_days}
            />
            {reasonText &&
                (single ? (
                    <Notice>{reasonText}</Notice>
                ) : (
                    <p className="fine">{reasonText}</p>
                ))}
            {(day.compared_intervals > 0 || day.score_intervals > 0) && (
                <ErrorCard
                    headingLevel={headingLevel}
                    intervalMinutes={intervalMinutes}
                    source={day}
                    beside={beside}
                    coverage={
                        day.plan_state === "paired"
                            ? [t("paired_coverage"), coverage].join(" · ")
                            : coverage
                    }
                />
            )}
            {day.hours.length > 0 && (
                <>
                    <StopNotice
                        scope={scope}
                        timezone={timezone}
                        comparedHours={day.hours}
                    />
                    <HourlyComparison
                        key={day.date}
                        day={day}
                        beside={beside}
                        intervalMinutes={intervalMinutes}
                        timezone={timezone}
                        headingLevel={headingLevel}
                    />
                </>
            )}
        </section>
    );
}
