"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { useApiQuery, type Loaded } from "@/lib/api/query";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import type { PlantAddress } from "@/lib/routes";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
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
    address,
    show,
    replaceCurrent,
    navigationPending,
    keep,
}: {
    scope: PlantScope;
    timezone: string;
    address: PlantAddress;
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    navigationPending: boolean;
    keep: (next: PlantAddress) => void;
}) {
    const t = useTranslations("ForecastPerformance");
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
    );
    const { data } = resource;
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
                {data && data.days.some(hasComparisonValues) && (
                    <ComparisonExport
                        key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}`}
                        scope={scope}
                        data={data}
                        unavailable={navigationPending}
                    />
                )}
            </ComparisonPeriod>
            <PerformanceResults
                resource={resource}
                selectedDay={address.day}
                onChooseDay={(day) => keep({ day })}
            />
        </section>
    );
}

function PerformanceResults({
    resource,
    selectedDay,
    onChooseDay,
}: {
    resource: Loaded<Performance>;
    selectedDay?: string;
    onChooseDay: (day: string) => void;
}) {
    const t = useTranslations("ForecastPerformance");
    return (
        <Resource resource={resource} loading={t("loading_performance")}>
            {(data) => (
                <ComparisonResults
                    key={`${data.start_date}/${data.end_date}/${data.forecast_time ?? ""}`}
                    data={data}
                    selectedDay={selectedDay}
                    onChooseDay={onChooseDay}
                />
            )}
        </Resource>
    );
}

function ComparisonResults({
    data,
    selectedDay,
    onChooseDay,
}: {
    data: Performance;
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
        (day) => day.status !== "matched" && !(day.matched_hours > 0),
    );
    const reasons = Map.groupBy(missing, (day) => reason(day.reason));
    const soleReason =
        missing.length === days.length && reasons.size === 1
            ? reason(missing[0]?.reason ?? null)
            : undefined;
    const pendingOnly =
        soleReason &&
        days.every((day) => day.reason === "production_not_in_yet");
    const canOpen =
        !pendingOnly &&
        days.some(hasComparisonValues) &&
        (!soleReason ||
            hasPlan ||
            days.some((day) => day.hours.length > 0) ||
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
