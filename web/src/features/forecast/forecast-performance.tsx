"use client";
import { useTranslations } from "next-intl";
import {
    startTransition,
    useEffect,
    useEffectEvent,
    useOptimistic,
    useRef,
    useState,
} from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, useRefresh, type Loaded } from "@/lib/api/query";
import { plantDay, shiftDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import {
    PlantUnits,
    displayUnitsKey,
    sameDisplayUnits,
    usePlantUnits,
} from "@/ui/plant-units";
import { Resource } from "@/ui/resource";
import { Notice, ReadFailed } from "@/ui/ui";
import { useShownDays } from "@/features/plant/shown-days";
import { ComparisonDay, useComparisonReason } from "./comparison-day";
import { ComparisonExport } from "./comparison-export";
import {
    modelForecastDays,
    planIsComparedForecast,
    provisionalRange,
    type ComparisonDayData,
    type Performance,
} from "./comparison-figures";
import { ComparisonPeriod } from "./comparison-period";
import { ErrorCard, ComparisonMonths, useCoverage } from "./comparison-scores";
import { DailyComparison } from "./daily-comparison";
import { MarketChoiceControl, type MarketChoice } from "./market-choice";

function answerKey(data: Performance, forecastInterval: number) {
    return `${data.start_date}/${data.end_date}/${data.gate ?? ""}/${displayUnitsKey(data.display_units)}/${forecastInterval}`;
}

export function ForecastPerformance({
    scope,
    timezone,
    forecastInterval,
    address,
    show,
    replaceCurrent,
    navigationPending,
    keep,
}: {
    scope: PlantScope;
    timezone: string;
    forecastInterval: number;
    address: PlantAddress;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const plantUnits = usePlantUnits();
    const policyKey = displayUnitsKey(plantUnits);
    const refresh = useRefresh();
    const [recovery, setRecovery] = useState<{
        policyKey: string;
        attempt: number;
    } | null>(null);
    const [settledToken, setSettledToken] = useState<string | null>(null);
    const firedRef = useRef<string | null>(null);
    const periodPicker = useRef<HTMLSelectElement>(null);
    const { start: first, end: last, gate } = address;
    // The address reaches the screen a render later; the next step starts from the day already chosen.
    const [selectedDay, setSelectedDay] = useOptimistic(address.day);
    const latest = shiftDay(plantDay(timezone), -1);
    const period = first && last ? { start: first, end: last } : undefined;
    const resource = useApiQuery(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/performance/",
        {
            path: scope,
            query: {
                start_date: first,
                end_date: last,
                gate,
            },
        },
        { cacheKey: [forecastInterval] },
    );
    const { data } = resource;
    const hasMismatch =
        !!data && !sameDisplayUnits(data.display_units, plantUnits);
    const policyMatches = !hasMismatch;
    if (data && policyMatches && recovery !== null) {
        setRecovery(null);
        setSettledToken(null);
    } else if (hasMismatch && recovery?.policyKey !== policyKey) {
        setRecovery({ policyKey, attempt: (recovery?.attempt ?? 0) + 1 });
    }
    const recoveryToken = recovery
        ? `${recovery.policyKey}#${recovery.attempt}`
        : null;
    useEffect(() => {
        if (!recoveryToken) {
            firedRef.current = null;
            return;
        }
        if (firedRef.current === recoveryToken) return;
        firedRef.current = recoveryToken;
        let cancelled = false;
        void refresh
            .workspace(scope.tenant_id)
            .catch(() => undefined)
            .finally(() => {
                if (!cancelled) setSettledToken(recoveryToken);
            });
        return () => {
            cancelled = true;
        };
    }, [recoveryToken, refresh, scope.tenant_id]);
    const mismatchExhausted =
        hasMismatch &&
        recoveryToken !== null &&
        settledToken === recoveryToken &&
        !resource.loading;
    useShownDays(data?.start_date, data?.end_date);
    const [answered, setAnswered] = useState(data);
    if (data && data !== answered) setAnswered(data);
    const known = data ?? answered;
    const choices = known?.gates ?? [];
    const rangeRefused = resource.invalidFields.some(
        (field) => field === "start_date" || field === "end_date",
    );
    const reset = useEffectEvent(() => {
        if (rangeRefused && first && last)
            replaceCurrent({
                start: undefined,
                end: undefined,
                day: undefined,
            });
    });
    useEffect(() => {
        if (!navigationPending) reset();
    }, [first, last, rangeRefused, navigationPending]);
    function choose(choice: MarketChoice) {
        show({
            start: first ?? data?.start_date,
            end: last ?? data?.end_date,
            gate: choice === "plan" ? undefined : choice,
        });
    }
    function showDay(day?: string) {
        startTransition(() => {
            setSelectedDay(day);
            keep({ day });
        });
    }
    const canExport =
        !!data &&
        policyMatches &&
        data.days.some(
            (day) => day.compared_intervals > 0 || day.hours.length > 0,
        );
    return (
        <section className="panel">
            <h2 className="sr-only">{t("production_comparison")}</h2>
            <ComparisonPeriod
                period={period}
                defaultDay={data?.end_date ?? latest}
                latest={latest}
                firstForecast={
                    known
                        ? known.first_forecast_date
                        : address.whole
                          ? first
                          : undefined
                }
                firstDailyForecast={known?.first_daily_forecast_date}
                whole={address.whole}
                picker={periodPicker}
                onChoose={(next, whole) =>
                    show({
                        start: next?.start,
                        end: next?.end,
                        whole,
                        day: undefined,
                    })
                }
            >
                {choices.length > 1 && (
                    <MarketChoiceControl
                        choices={choices}
                        value={gate && choices.includes(gate) ? gate : "plan"}
                        onChoose={choose}
                    />
                )}
                {canExport && (
                    <ComparisonExport
                        key={answerKey(data, forecastInterval)}
                        scope={scope}
                        data={data}
                        unavailable={navigationPending}
                    />
                )}
            </ComparisonPeriod>
            <PerformanceResults
                scope={scope}
                resource={resource}
                forecastInterval={forecastInterval}
                policyMatches={policyMatches}
                mismatchExhausted={mismatchExhausted}
                onRetryMismatch={() =>
                    setRecovery({
                        policyKey,
                        attempt: (recovery?.attempt ?? 0) + 1,
                    })
                }
                selectedDay={selectedDay}
                onChooseDay={showDay}
                onCloseDay={() => showDay(undefined)}
            />
        </section>
    );
}

function PerformanceResults({
    scope,
    resource,
    forecastInterval,
    policyMatches,
    mismatchExhausted,
    onRetryMismatch,
    selectedDay,
    onChooseDay,
    onCloseDay,
}: {
    scope: PlantScope;
    resource: Loaded<Performance>;
    forecastInterval: number;
    policyMatches: boolean;
    mismatchExhausted: boolean;
    onRetryMismatch: () => void;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
    onCloseDay: () => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const common = useTranslations("Common");
    if (resource.data && !policyMatches) {
        if (resource.error && !resource.loading)
            return <ReadFailed resource={resource} />;
        if (mismatchExhausted)
            return (
                <div className="read-failed">
                    <Notice error>{t("policy_mismatch")}</Notice>
                    <button
                        className="button secondary"
                        type="button"
                        onClick={onRetryMismatch}
                    >
                        {common("retry")}
                    </button>
                </div>
            );
        return <p role="status">{t("loading_performance")}</p>;
    }
    return (
        <Resource resource={resource} loading={t("loading_performance")}>
            {(data) => (
                <PlantUnits value={data.display_units}>
                    <ComparisonResults
                        key={answerKey(data, forecastInterval)}
                        scope={scope}
                        data={data}
                        selectedDay={selectedDay}
                        onChooseDay={onChooseDay}
                        onCloseDay={onCloseDay}
                    />
                </PlantUnits>
            )}
        </Resource>
    );
}

function ComparisonResults({
    scope,
    data,
    selectedDay,
    onChooseDay,
    onCloseDay,
}: {
    scope: PlantScope;
    data: Performance;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
    onCloseDay: () => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const reason = useComparisonReason();
    const coverage = useCoverage();
    const { days, timezone } = data;
    const single = days.length === 1 ? days[0] : undefined;

    if (single) {
        return (
            <div className="comparison-results">
                <ComparisonDay
                    scope={scope}
                    day={single}
                    beside={data.beside}
                    intervalMinutes={data.comparison_interval_minutes}
                    timezone={timezone}
                    single
                />
            </div>
        );
    }

    const dates = t("date_range", {
        start: format.day(data.start_date),
        end: format.day(data.end_date),
    });
    const firstDay = days[0];
    const noProduction = (day: ComparisonDayData) =>
        day.reason === "incomplete_or_invalid_day" ||
        day.reason === "production_not_in_yet";
    const allUncompared = firstDay?.reason != null && data.compared_days === 0;
    const soleReason = allUncompared
        ? days.every((day) => day.reason === firstDay.reason)
            ? reason(firstDay.reason, data.forecast_name)
            : days.every(noProduction)
              ? reason("incomplete_or_invalid_day")
              : undefined
        : undefined;
    if (soleReason) {
        return (
            <div className="comparison-results">
                <p className="fine comparison-result-bar" role="status">
                    {dates}
                </p>
                <Notice>{soleReason}</Notice>
            </div>
        );
    }

    const dayOpen =
        selectedDay != null &&
        days.some((day) => day.date === selectedDay && day.hours.length > 0);
    const copiedDays = days.filter(planIsComparedForecast).length;
    const provisional = provisionalRange(days);
    const modelDays =
        data.forecast_name === "model" ? 0 : modelForecastDays(data);
    const coverageText = [
        coverage(data, data.comparison_interval_minutes),
        modelDays > 0 && t("model_forecast_days", { count: modelDays }),
        provisional.kind === "all" && t("provisional_production"),
        provisional.kind === "since" &&
            t("provisional_production_since", {
                date: format.day(provisional.date),
            }),
    ]
        .filter(Boolean)
        .join(" · ");

    return (
        <div
            className="comparison-results"
            data-range=""
            data-day-open={dayOpen ? "" : undefined}
        >
            <div className="comparison-range-overview">
                <p className="fine comparison-result-bar" role="status">
                    {dates}
                </p>
                {data.compared_days > 0 && (
                    <>
                        <ErrorCard
                            headingLevel="h3"
                            intervalMinutes={data.comparison_interval_minutes}
                            source={data}
                            beside={data.beside}
                        />
                        {copiedDays > 0 && (
                            <p className="fine">
                                {t("plan_same_on_days", {
                                    copied: copiedDays,
                                    days: data.compared_days,
                                })}
                            </p>
                        )}
                        <p className="fine comparison-coverage">
                            {coverageText}
                        </p>
                        <ComparisonMonths data={data} />
                    </>
                )}
            </div>
            <DailyComparison
                scope={scope}
                data={data}
                markProvisional={
                    data.compared_days === 0 || provisional.kind === "scattered"
                }
                caption={dates}
                selectedDay={selectedDay}
                onChooseDay={onChooseDay}
                onCloseDay={onCloseDay}
            />
        </div>
    );
}
