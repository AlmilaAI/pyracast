"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useState } from "react";
import type { Forecast, PlantScope } from "@/lib/api";
import { LossQuestions } from "../loss-questions";
import { ZeroPriceLine } from "../zero-price-line";
import type { ReturnOutcome } from "../outage/loss-placement";
import { cadence, useApiList, type Loaded } from "@/lib/api/query";
import type { PlantAddress } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { clampDate, dateBounds } from "@/features/forecast/date-bounds";
import { DayChoice } from "@/features/forecast/day-choice";
import {
    useForecastRead,
    type ForecastQuery,
} from "@/features/forecast/forecast-read";
import { useForecastUpdatePoll } from "@/features/forecast/update-poll";
import { ForecastTimeControl } from "@/features/forecast/forecast-time";
import type { Performance } from "@/features/forecast/comparison-figures";
import { usePastDayComparison } from "@/features/forecast/past-day-comparison";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { DayNav } from "@/ui/day-nav";
import { Notice } from "@/ui/ui";
import { PlantForecast } from "./forecast-reading";
import { StopNotice } from "../stop-notice";
import styles from "./forecast-section.module.css";

type ChosenUpdate = { date: string; id: number; at: string };

function optionTime(option: components["schemas"]["ForecastOptionOutput"]) {
    return option.slot_at ?? option.fetched_at;
}

export function ForecastSection({
    scope,
    timezone,
    configurationId,
    forecastInterval,
    productionFromFiles = false,
    date,
    baseDay,
    forecast,
    show,
    replaceCurrent,
    onChanged,
    navigationPending,
}: {
    scope: PlantScope;
    timezone: string;
    configurationId: number | undefined;
    forecastInterval: number;
    productionFromFiles?: boolean;
    date: string;
    baseDay: string;
    forecast: PlantAddress["forecast"];
    show: (next: PlantAddress) => void;
    replaceCurrent: (next: PlantAddress) => boolean;
    onChanged: () => Promise<unknown>;
    navigationPending: boolean;
}) {
    const t = useTranslations("PlantWorkspace");
    const choice = useTranslations("DataSource");
    const format = useFormat();
    const today = plantDay(timezone);
    const bounds = dateBounds(today);
    const inRange = clampDate(date, bounds) === date;
    const isPast = date < today;
    const chosen = isPast ? forecast : undefined;
    // Yesterday's meter still arrives, and the forecast shown beside it follows.
    const followsArrivals = date >= plantDay(timezone, -1);
    const forecastId = typeof chosen === "number" ? chosen : undefined;
    const best = chosen === "best";
    const viewKey = `${date}|${chosen ?? ""}|${configurationId ?? ""}|${forecastInterval}`;
    const { poll, resetWait } = useForecastUpdatePoll(viewKey, followsArrivals);
    const read: ForecastQuery = {
        scope,
        date,
        forecastInterval,
        poll,
    };
    const handleChanged = () => {
        resetWait();
        return onChanged();
    };
    const [asIssuedTarget, setAsIssuedTarget] = useState<{
        viewKey: string;
        issueKey: string;
    } | null>(null);
    const asIssued = asIssuedTarget?.viewKey === viewKey;
    const automaticPast =
        isPast && inRange && chosen === undefined && !asIssued;
    const comparison = usePastDayComparison(
        scope,
        date,
        forecastInterval,
        automaticPast,
        followsArrivals && cadence.slow,
    );
    const query: ForecastQuery = { ...read, forecastId, best };
    const current = useForecastRead(query, inRange && !asIssued);
    const issued = useForecastRead(
        {
            ...query,
            poll: false,
            asIssued: true,
            issueKey: asIssuedTarget?.issueKey,
        },
        inRange && asIssued,
    );
    const shown = !asIssued
        ? current
        : issued.data || issued.denied
          ? issued
          : // The forecast on screen, and an hour being entered beside it, stay until the one as issued has arrived.
            {
                ...current,
                error: issued.error,
                invalidFields: issued.invalidFields,
                retry: issued.retry,
            };
    const refused = shown.invalidFields.some(
        (field) => field === "forecast_id" || field === "selection_mode",
    );
    const recovering =
        chosen !== undefined && !refused && !!shown.error && !shown.data;
    const automatic = useForecastRead(
        { ...read, poll: false },
        inRange && recovering,
    );
    const answer = shown.data ?? automatic.data;
    const displayedIssueKey =
        answer?.date === date &&
        (answer.selection?.forecast_id != null || answer.issue?.slot_at)
            ? `${answer.selection?.forecast_id ?? ""}|${answer.issue?.slot_at ?? ""}`
            : null;
    if (
        asIssuedTarget &&
        (asIssuedTarget.viewKey !== viewKey ||
            (shown.data?.date === date &&
                displayedIssueKey !== null &&
                displayedIssueKey !== asIssuedTarget.issueKey))
    ) {
        setAsIssuedTarget(null);
    }
    const options = answer?.selection?.options;
    const offered = shown.data?.selection?.options.find(
        (option) => option.forecast_id === forecastId,
    );
    const [selected, setSelected] = useState<{
        confirmed?: ChosenUpdate;
        picked?: ChosenUpdate;
    }>({});
    const confirmed =
        [selected.confirmed, selected.picked].find(
            (update) => update?.date === date && update.id === forecastId,
        ) ??
        (offered && {
            date,
            id: offered.forecast_id,
            at: optionTime(offered),
        });
    const picked =
        navigationPending && selected.picked !== confirmed
            ? selected.picked
            : undefined;
    if (selected.confirmed !== confirmed || selected.picked !== picked)
        setSelected({ confirmed, picked });
    const timeChanged =
        forecastId !== undefined &&
        shown.data !== undefined &&
        (!offered || confirmed?.at !== optionTime(offered));
    const forgetChoice =
        chosen !== undefined &&
        (refused ||
            timeChanged ||
            ((shown.data !== undefined ||
                (recovering && automatic.data !== undefined)) &&
                (options?.length ?? 0) < 2));
    const chooseAutomatic = useEffectEvent(() => {
        if (replaceCurrent({ forecast: undefined }) && (refused || timeChanged))
            automatic.discard();
    });
    useEffect(() => {
        if (!navigationPending && (forgetChoice || forecast !== chosen))
            chooseAutomatic();
    }, [date, forecast, chosen, forgetChoice, navigationPending]);
    const [lastOptions, setLastOptions] = useState({ date, options });
    if (
        answer &&
        !timeChanged &&
        (lastOptions.date !== date || lastOptions.options !== options)
    ) {
        setLastOptions({ date, options });
    }
    const times =
        ((!answer || timeChanged) && lastOptions.date === date
            ? lastOptions.options
            : options) ?? [];
    const choices = [
        { value: "best", label: choice("best") },
        ...times.map((option) => ({
            value: String(option.forecast_id),
            label: format.updateTime(optionTime(option), timezone, today),
        })),
    ];
    function toggleAsIssued() {
        if (asIssued && shown !== issued) issued.retry();
        else
            setAsIssuedTarget(
                asIssued || !displayedIssueKey
                    ? null
                    : { viewKey, issueKey: displayedIssueKey },
            );
    }
    function chooseTime(value: string) {
        const next =
            value === "best" ? value : value ? Number(value) : undefined;
        const option = times.find((time) => time.forecast_id === next);
        setSelected({
            confirmed,
            picked: option && {
                date,
                id: option.forecast_id,
                at: optionTime(option),
            },
        });
        show({ date, forecast: next });
    }
    function selectDay(next: string) {
        // Choosing the day again would drop a chosen forecast time.
        if (next === baseDay) return;
        show({
            date: next,
            forecast: next < today && best ? "best" : undefined,
        });
    }
    return (
        <>
            <div className="forecast-controls">
                <DayChoice date={date} today={today} onSelect={selectDay} />
                <DayNav
                    date={date}
                    stepFrom={baseDay}
                    first={bounds.min}
                    last={bounds.max}
                    onSelect={selectDay}
                />
                {isPast && times.length >= 2 && (
                    <ForecastTimeControl
                        choices={choices}
                        value={
                            chosen === undefined ? undefined : String(chosen)
                        }
                        onChoose={chooseTime}
                    />
                )}
            </div>
            {!inRange ? (
                <Notice>
                    {t("selectDateInRange", {
                        min: format.day(bounds.min),
                        max: format.day(bounds.max),
                    })}
                </Notice>
            ) : (
                <ForecastWithLosses
                    ask={date >= today}
                    scope={scope}
                    timezone={timezone}
                    productionFromFiles={productionFromFiles}
                    onChanged={handleChanged}
                    onToggleAsIssued={toggleAsIssued}
                    comparison={comparison}
                    key={`${date}-${forecastId}-${best}-${configurationId}-${forecastInterval}`}
                    resource={
                        refused && navigationPending
                            ? { ...shown, data: undefined }
                            : forgetChoice
                              ? undefined
                              : shown
                    }
                />
            )}
        </>
    );
}

function ForecastWithLosses({
    ask,
    scope,
    timezone,
    productionFromFiles,
    onChanged,
    onToggleAsIssued,
    resource,
    comparison,
}: {
    ask: boolean;
    scope: PlantScope;
    timezone: string;
    productionFromFiles: boolean;
    onChanged: () => Promise<unknown>;
    onToggleAsIssued: () => void;
    resource?: Loaded<Forecast>;
    comparison?: Loaded<Performance>;
}) {
    const losses = useApiList(
        "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/",
        { path: scope, query: { scope: "open_loss" } },
        { enabled: ask, poll: cadence.live },
    );
    const [outcome, setOutcome] = useState<ReturnOutcome | null>(null);
    return (
        <PlantForecast
            resource={resource}
            comparison={comparison}
            productionFromFiles={productionFromFiles}
            onToggleAsIssued={onToggleAsIssued}
            afterTotal={
                ask && (
                    <>
                        <div className={styles.losses}>
                            <LossQuestions
                                surface="forecast"
                                resource={losses}
                                scope={scope}
                                timezone={timezone}
                                onChanged={onChanged}
                                returnOutcome={outcome}
                                onReturnOutcome={setOutcome}
                            />
                        </div>
                        <StopNotice scope={scope} timezone={timezone} />
                        {losses.data?.zero_price_hours && (
                            <ZeroPriceLine
                                zeroPrice={losses.data.zero_price_hours}
                                scope={scope}
                                timezone={timezone}
                            />
                        )}
                    </>
                )
            }
        />
    );
}
