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
import { ForecastTimeControl } from "@/features/forecast/forecast-time";
import { plantDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { ControlField } from "@/ui/form";
import { Notice } from "@/ui/ui";
import {
    PlantForecast,
    useForecastRead,
    type ForecastQuery,
} from "./forecast-reading";
import { StopNotice } from "./stop-notice";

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
    const offersBest = date < today;
    const read: ForecastQuery = {
        scope,
        date,
        forecastInterval,
        poll: date >= plantDay(timezone, -1) ? cadence.live : false,
    };
    const forecastId = typeof forecast === "number" ? forecast : undefined;
    const best = offersBest && forecast === "best";
    const viewKey = `${date}|${forecast ?? ""}|${configurationId ?? ""}|${forecastInterval}`;
    const [asIssuedTarget, setAsIssuedTarget] = useState<{
        viewKey: string;
        issueKey: string;
    } | null>(null);
    const asIssued = asIssuedTarget?.viewKey === viewKey;
    const query: ForecastQuery = { ...read, forecastId, best, asIssued };
    const shown = useForecastRead(query, inRange);
    const refused = shown.invalidFields.some(
        (field) => field === "forecast_id" || field === "selection_mode",
    );
    const recovering =
        forecast !== undefined && !refused && !!shown.error && !shown.data;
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
        forecast !== undefined &&
        (refused ||
            timeChanged ||
            (forecast === "best" && !offersBest) ||
            ((shown.data !== undefined ||
                (recovering && automatic.data !== undefined)) &&
                (options?.length ?? 0) < 2));
    const chooseAutomatic = useEffectEvent(() => {
        if (replaceCurrent({ forecast: undefined }) && (refused || timeChanged))
            automatic.discard();
    });
    useEffect(() => {
        if (!navigationPending && forgetChoice) chooseAutomatic();
    }, [date, forecast, forgetChoice, navigationPending]);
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
        ...(offersBest ? [{ value: "best", label: choice("best") }] : []),
        ...times.map((option) => ({
            value: String(option.forecast_id),
            label: format.updateTime(optionTime(option), timezone, today),
        })),
    ];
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
    return (
        <>
            <div className="forecast-controls plant-forecast-controls">
                <ControlField label={t("forecastDate")}>
                    <input
                        type="date"
                        value={date}
                        min={bounds.min}
                        max={bounds.max}
                        onChange={(event) => {
                            const next = event.target.value;
                            show({
                                date: next,
                                forecast:
                                    next && next < today && best
                                        ? "best"
                                        : undefined,
                            });
                        }}
                    />
                </ControlField>
                {times.length >= 2 && (
                    <ForecastTimeControl
                        choices={choices}
                        value={
                            forecast === undefined
                                ? undefined
                                : String(forecast)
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
                    onChanged={onChanged}
                    onToggleAsIssued={() =>
                        setAsIssuedTarget((current) =>
                            current?.viewKey === viewKey
                                ? null
                                : displayedIssueKey
                                  ? { viewKey, issueKey: displayedIssueKey }
                                  : null,
                        )
                    }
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
}: {
    ask: boolean;
    scope: PlantScope;
    timezone: string;
    productionFromFiles: boolean;
    onChanged: () => Promise<unknown>;
    onToggleAsIssued: () => void;
    resource?: Loaded<Forecast>;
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
            productionFromFiles={productionFromFiles}
            onToggleAsIssued={onToggleAsIssued}
            afterSummary={
                ask && (
                    <>
                        <StopNotice scope={scope} timezone={timezone} />
                        {losses.data?.zero_price_hours && (
                            <ZeroPriceLine
                                zeroPrice={losses.data.zero_price_hours}
                                scope={scope}
                                timezone={timezone}
                            />
                        )}
                        <LossQuestions
                            surface="forecast"
                            resource={losses}
                            scope={scope}
                            timezone={timezone}
                            onChanged={onChanged}
                            returnOutcome={outcome}
                            onReturnOutcome={setOutcome}
                        />
                    </>
                )
            }
        />
    );
}
