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
    calculatedAfterwardsRange,
    planIsComparedForecast,
    provisionalRange,
    type ComparisonDayData,
    type MarkedRange,
    type Performance,
} from "./comparison-figures";
import { ComparisonPeriod } from "./comparison-period";
import { ErrorCard } from "./comparison-scores";
import { DailyComparison } from "./daily-comparison";
import { ForecastTimeControl } from "./forecast-time";

function answerKey(data: Performance, forecastInterval: number) {
    return `${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}/${displayUnitsKey(data.display_units)}/${forecastInterval}`;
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
    const timePicker = useRef<HTMLDivElement>(null);
    const { start: first, end: last, time } = address;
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
                forecast_time: time,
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
    const times = known?.forecast_times ?? [];
    const choices = (
        time && !times.includes(time) ? [...times, time] : times
    ).map((clock) => ({ value: clock, label: clock }));
    const rangeRefused = resource.invalidFields.some(
        (field) => field === "start_date" || field === "end_date",
    );
    const timeRefused = resource.invalidFields.includes("forecast_time");
    const reset = useEffectEvent(() => {
        if (rangeRefused && first && last)
            replaceCurrent({
                start: undefined,
                end: undefined,
                time: undefined,
                day: undefined,
            });
        else if (timeRefused && time !== undefined)
            replaceCurrent({ time: undefined });
    });
    useEffect(() => {
        if (!navigationPending) reset();
    }, [first, last, time, rangeRefused, timeRefused, navigationPending]);
    function chooseTime(next: string) {
        if (
            next === "" &&
            times.length < 2 &&
            timePicker.current?.contains(document.activeElement)
        )
            periodPicker.current?.focus();
        show({
            start: first ?? data?.start_date,
            end: last ?? data?.end_date,
            time: next || undefined,
        });
    }
    function showDay(day?: string) {
        startTransition(() => {
            setSelectedDay(day);
            keep({ day });
        });
    }
    const timeControl = (period || data) &&
        (times.length > 1 || time !== undefined) && (
            <div className="comparison-time" ref={timePicker}>
                <ForecastTimeControl
                    choices={choices}
                    value={time}
                    onChoose={chooseTime}
                />
            </div>
        );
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
                        time: undefined,
                    })
                }
            >
                {timeControl}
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
    const { days, timezone } = data;
    const single = days.length === 1 ? days[0] : undefined;

    if (single) {
        return (
            <div className="comparison-results">
                <ComparisonDay
                    scope={scope}
                    day={single}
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
    const allUncompared =
        firstDay?.reason != null &&
        days.every((day) => day.compared_intervals === 0);
    const soleReason = allUncompared
        ? days.every((day) => day.reason === firstDay.reason)
            ? reason(firstDay.reason)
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
    const coverageKind =
        data.compared_days < data.requested_days ? "partial" : "all";
    const intervals =
        data.compared_intervals < data.daylight_intervals ? "partial" : "all";
    const baseCoverage =
        data.comparison_interval_minutes === 15
            ? t("coverage_quarters", {
                  coverage: coverageKind,
                  intervals,
                  daylight: data.daylight_intervals,
                  days: data.compared_days,
                  requested: data.requested_days,
                  count: data.compared_intervals,
              })
            : t("coverage_hours", {
                  coverage: coverageKind,
                  intervals,
                  daylight: data.daylight_intervals,
                  days: data.compared_days,
                  requested: data.requested_days,
                  hours: data.compared_intervals,
              });
    const copiedDays = days.filter(planIsComparedForecast).length;
    const everyPlanCopied = copiedDays > 0 && copiedDays === data.compared_days;
    const provisional = provisionalRange(days);
    const calculatedAfterwards = calculatedAfterwardsRange(days);
    const markEachDay = (range: MarkedRange) =>
        data.compared_days === 0 || range.kind === "scattered";
    const coverageText = [
        baseCoverage,
        calculatedAfterwards.kind === "all" && t("calculated_afterwards"),
        calculatedAfterwards.kind === "until" &&
            t("calculated_afterwards_until", {
                date: format.day(calculatedAfterwards.date),
            }),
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
                            sameAsCompared={everyPlanCopied}
                        />
                        {copiedDays > 0 && !everyPlanCopied && (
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
                    </>
                )}
            </div>
            <DailyComparison
                scope={scope}
                data={data}
                markProvisional={markEachDay(provisional)}
                markCalculatedAfterwards={markEachDay(calculatedAfterwards)}
                caption={dates}
                selectedDay={selectedDay}
                onChooseDay={onChooseDay}
                onCloseDay={onCloseDay}
            />
        </div>
    );
}
