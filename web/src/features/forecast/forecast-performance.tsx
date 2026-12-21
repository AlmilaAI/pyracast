"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, useRefresh, type Loaded } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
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
import { ComparisonPeriod } from "./comparison-period";
import { ComparisonExport } from "./comparison-export";
import { DailyComparison } from "./daily-comparison";
import { ForecastTimeControl } from "./forecast-time";
import { shiftDay } from "./date-bounds";

import { ComparisonDay, useComparisonReason } from "./comparison-day";
import { hasComparisonValues, type Performance } from "./comparison-figures";
import { RangeScores } from "./comparison-scores";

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
                plan_mode: "automatic",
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
    const [lastTimes, setLastTimes] = useState<string[]>([]);
    if (data?.forecast_times && data.forecast_times !== lastTimes) {
        setLastTimes(data.forecast_times);
    }
    const times = data?.forecast_times ?? lastTimes;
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
    return (
        <section className="panel">
            <div className="section-heading">
                <h2>{t("production_comparison")}</h2>
            </div>
            <ComparisonPeriod
                period={period}
                defaultDay={data?.end_date ?? latest}
                latest={latest}
                picker={periodPicker}
                onChoose={(next) =>
                    show({
                        start: next?.start,
                        end: next?.end,
                        day: undefined,
                        time: undefined,
                    })
                }
            >
                {timeControl}
                {data &&
                    policyMatches &&
                    data.days.some(hasComparisonValues) && (
                        <ComparisonExport
                            key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}/${displayUnitsKey(data.display_units)}/${forecastInterval}`}
                            scope={scope}
                            data={data}
                            unavailable={navigationPending}
                        />
                    )}
            </ComparisonPeriod>
            <PerformanceResults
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
                selectedDay={address.day}
                onChooseDay={(day) => keep({ day })}
            />
        </section>
    );
}

function PerformanceResults({
    resource,
    forecastInterval,
    policyMatches,
    mismatchExhausted,
    onRetryMismatch,
    selectedDay,
    onChooseDay,
}: {
    resource: Loaded<Performance>;
    forecastInterval: number;
    policyMatches: boolean;
    mismatchExhausted: boolean;
    onRetryMismatch: () => void;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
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
                        key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}/${displayUnitsKey(data.display_units)}/${forecastInterval}`}
                        data={data}
                        forecastInterval={forecastInterval}
                        selectedDay={selectedDay}
                        onChooseDay={onChooseDay}
                    />
                </PlantUnits>
            )}
        </Resource>
    );
}

function ComparisonResults({
    data,
    forecastInterval,
    selectedDay,
    onChooseDay,
}: {
    data: Performance;
    forecastInterval: number;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const reason = useComparisonReason();
    const { days, timezone } = data;
    const single = days.length === 1 ? days[0] : undefined;
    const availability = data.plan_comparison?.availability;
    const hasPlan = availability === "available";
    const actualDays = days.filter(
        (day) =>
            day.measured_energy_mwh != null ||
            day.hours.some((hour) => hour.measured_energy_mwh != null) ||
            day.plan_comparison?.hours.some(
                (hour) => hour.actual_energy_mwh != null,
            ),
    );
    const allProvisional =
        actualDays.length > 0 &&
        actualDays.every((day) => day.provisional_production === "all");
    const mixedProvisional =
        !allProvisional &&
        actualDays.some(
            (day) =>
                day.provisional_production === "some" ||
                day.provisional_production === "all",
        );
    const productionNotice = allProvisional
        ? t("all_provisional")
        : mixedProvisional
          ? t("_includes_provisional_reported_production_meter_boundary")
          : undefined;
    const missing = days.filter(
        (day) => day.status !== "matched" && !(day.matched_intervals > 0),
    );
    const reasons = Map.groupBy(missing, (day) => reason(day.reason));
    const soleReason =
        missing.length === days.length && reasons.size === 1
            ? reason(missing[0]?.reason ?? null, true)
            : undefined;
    const pendingOnly =
        soleReason &&
        days.every((day) => day.reason === "production_not_in_yet");
    const canOpen =
        !pendingOnly &&
        days.some(hasComparisonValues) &&
        (!soleReason ||
            hasPlan ||
            days.some(
                (day) =>
                    day.hours.length > 0 ||
                    day.counted_forecasts?.sale.energy_mwh != null ||
                    day.counted_forecasts?.plan.energy_mwh != null,
            ) ||
            missing.some(
                (day) =>
                    day.reason !== "forecast_not_available" &&
                    day.measured_energy_mwh != null,
            ));
    const dates = single
        ? format.day(single.date)
        : t("date_range", {
              start: format.day(data.start_date),
              end: format.day(data.end_date),
          });
    return (
        <div className="comparison-results">
            {(!single || !canOpen) && (
                <p className="fine comparison-result-bar" role="status">
                    {dates}
                </p>
            )}
            {!pendingOnly && (!single || !canOpen) && productionNotice && (
                <p className="fine">{productionNotice}</p>
            )}
            {!pendingOnly && availability === "missing_plan" && (
                <p className="fine">
                    {t("official_plan_missing", { count: days.length })}
                </p>
            )}
            {!single &&
                !soleReason &&
                forecastInterval === 15 &&
                data.comparison_interval_minutes === 60 && (
                    <p className="fine">{t("hourly_fallback_range")}</p>
                )}
            {!single && !soleReason && <RangeScores data={data} />}
            {soleReason ? (
                <Notice>{soleReason}</Notice>
            ) : (
                !single &&
                missing.length > 0 && (
                    <details open={missing.length === days.length}>
                        <summary>
                            {t("unavailable_dates", { count: missing.length })}
                        </summary>
                        <ul>
                            {[...reasons].map(([label, entries]) => (
                                <li key={label}>
                                    {t("reason_dates", {
                                        reason: label,
                                        dates: entries
                                            .map((day) => format.day(day.date))
                                            .join(", "),
                                    })}
                                </li>
                            ))}
                        </ul>
                    </details>
                )
            )}
            {canOpen &&
                (single ? (
                    <ComparisonDay
                        day={single}
                        hasPlan={hasPlan}
                        timezone={timezone}
                        productionNotice={productionNotice}
                        hourlyFallbackNotice={
                            forecastInterval === 15 &&
                            single.comparison_interval_minutes === 60 &&
                            !soleReason
                                ? t("hourly_fallback_day")
                                : undefined
                        }
                        showReason={!soleReason}
                    />
                ) : (
                    <DailyComparison
                        data={data}
                        hasPlan={hasPlan}
                        caption={dates}
                        mixedProvisional={mixedProvisional}
                        showDayReason={!soleReason}
                        selectedDay={selectedDay}
                        onChooseDay={onChooseDay}
                    />
                ))}
        </div>
    );
}
