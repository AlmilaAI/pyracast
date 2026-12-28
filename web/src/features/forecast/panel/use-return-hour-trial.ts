"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import type { Forecast } from "@/lib/api";
import { useFormat } from "@/lib/format/use-format";
import { useExportPlant } from "@/ui/export-plant";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import type { ActiveTrialSummary } from "./forecast-summary";
import type { ReturnHourStates, TrialChoice } from "./return-hour-trial";

type TrialModule = typeof import("./return-hour-trial-panel");
type TrialHelpers = TrialModule["trialHelpers"];

const returnHoursPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/return-hours/";

type TrialState = {
    scopeKey: string;
    open: boolean;
    loading: boolean;
    failed: boolean;
    states: ReturnHourStates | null;
    module: TrialModule | null;
    selected: string[];
};

const closedTrial = (scopeKey: string): TrialState => ({
    scopeKey,
    open: false,
    loading: false,
    failed: false,
    states: null,
    module: null,
    selected: [],
});

function buildChoiceSummary(
    helpers: TrialHelpers,
    states: ReturnHourStates,
    selected: readonly string[],
    labelByValue: Map<string, string>,
    startLabel: string,
    formatPanels: (mw: number) => string,
    t: ReturnType<typeof useTranslations<"Forecast">>,
): string {
    const picked = states.outages.map(
        (_, index) =>
            labelByValue.get(selected[index] ?? "start") ?? startLabel,
    );
    if (states.outages.length === 1) return picked[0]!;
    return helpers
        .outageControlLabels(states.outages, {
            formatPanels,
            fullLabel: t("trialOutageFull"),
            stationsLabel: (count, numbers) =>
                t("trialOutageStations", { count, numbers }),
            panelsLabel: (panels) => t("trialOutagePanels", { panels }),
        })
        .map((label, index) => `${label}: ${picked[index]}`)
        .join(", ");
}

function returnHoursQuery(
    forecast: Forecast,
    resolutionMinutes: 15 | 60,
): {
    date: string;
    resolution_minutes: 15 | 60;
    forecast_id?: number;
    selection_mode?: "best";
    expected_stamp?: string;
} {
    const selection = forecast.selection;
    const manualId =
        selection?.mode === "manual" && selection.forecast_id != null
            ? selection.forecast_id
            : undefined;
    const selectionMode =
        manualId === undefined && selection?.mode === "best"
            ? "best"
            : undefined;
    return {
        date: forecast.date,
        resolution_minutes: resolutionMinutes,
        ...(manualId !== undefined ? { forecast_id: manualId } : {}),
        ...(selectionMode !== undefined
            ? { selection_mode: selectionMode }
            : {}),
        ...(forecast.figure_stamp
            ? { expected_stamp: forecast.figure_stamp }
            : {}),
    };
}

export type ReturnHourTrialView = {
    allowed: boolean;
    open: boolean;
    loading: boolean;
    failed: boolean;
    states: ReturnHourStates | null;
    Body: TrialModule["ReturnHourTrialBody"] | null;
    choices: TrialChoice[];
    selected: string[];
    totalMwh: number | null;
    summary: ActiveTrialSummary | null;
    rows: Interval[];
    toggle: () => void;
    select: (index: number, value: string) => void;
    retry: () => void;
    invalidate: () => void;
};

export function useReturnHourTrial({
    forecast,
    issued,
    resolutionMinutes,
    baseRows,
    onRefresh,
}: {
    forecast: Forecast;
    issued: boolean;
    resolutionMinutes: 15 | 60;
    baseRows: Interval[];
    onRefresh?: () => void;
}): ReturnHourTrialView {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const format = useFormat();
    const plant = useExportPlant();
    const allowed = Boolean(
        issued &&
        forecast.return_hours_available &&
        forecast.other_figure?.assumption === "outage_over" &&
        !forecast.forecast_update?.showing_as_issued &&
        forecast.forecast_update?.state !== "updating",
    );
    const scopeKey = `${forecast.plant_id ?? plant.id}|${forecast.date}|${forecast.figure_stamp ?? ""}|${forecast.forecast_update?.state ?? ""}|${forecast.other_figure?.assumption ?? ""}|${allowed ? "1" : "0"}`;
    const [state, setState] = useState<TrialState>(() => closedTrial(scopeKey));
    if (state.scopeKey !== scopeKey) {
        setState(closedTrial(scopeKey));
    }
    const current = state.scopeKey === scopeKey ? state : closedTrial(scopeKey);
    const requestSeq = useRef(0);
    const conflictStamp = useRef<string | null>(null);

    useEffect(() => {
        conflictStamp.current = null;
        return () => {
            requestSeq.current += 1;
        };
    }, [scopeKey]);

    function invalidate() {
        requestSeq.current += 1;
        setState(closedTrial(scopeKey));
    }

    async function load() {
        const seq = ++requestSeq.current;
        setState({
            scopeKey,
            open: true,
            loading: true,
            failed: false,
            states: null,
            module: current.module,
            selected: [],
        });
        try {
            const [answer, loadedModule] = await Promise.all([
                api.get(returnHoursPath, {
                    path: {
                        tenant_id: plant.tenantId,
                        region_id: plant.regionId,
                        plant_id: forecast.plant_id ?? plant.id,
                    },
                    query: returnHoursQuery(forecast, resolutionMinutes),
                }),
                current.module
                    ? Promise.resolve(current.module)
                    : import("./return-hour-trial-panel"),
            ]);
            if (requestSeq.current !== seq) return;
            conflictStamp.current = null;
            if (!answer.return_hours) {
                setState(closedTrial(scopeKey));
                onRefresh?.();
                return;
            }
            setState({
                scopeKey,
                open: true,
                loading: false,
                failed: false,
                states: answer.return_hours,
                module: loadedModule,
                selected: answer.return_hours.outages.map(() => "start"),
            });
        } catch (error) {
            if (requestSeq.current !== seq) return;
            if (error instanceof ApiError && error.status === 409) {
                const stamp = forecast.figure_stamp ?? "";
                if (conflictStamp.current !== stamp) {
                    conflictStamp.current = stamp;
                    setState(closedTrial(scopeKey));
                    onRefresh?.();
                    return;
                }
            }
            setState({
                scopeKey,
                open: true,
                loading: false,
                failed: true,
                states: null,
                module: current.module,
                selected: [],
            });
        }
    }

    function toggle() {
        if (current.open) {
            requestSeq.current += 1;
            setState({ ...current, open: false, loading: false });
            return;
        }
        if (current.states && current.module) {
            setState({ ...current, open: true, failed: false });
            return;
        }
        void load();
    }

    function select(index: number, value: string) {
        setState((prev) => {
            if (prev.scopeKey !== scopeKey || !prev.states) return prev;
            const next = prev.states.outages.map(
                (_, i) => prev.selected[i] ?? "start",
            );
            next[index] = value;
            return { ...prev, selected: next };
        });
    }

    const activeStates =
        allowed && current.open && !current.loading ? current.states : null;
    const helpers = current.module?.trialHelpers ?? null;
    const Body = current.module?.ReturnHourTrialBody ?? null;
    if (!activeStates || !helpers) {
        return {
            allowed,
            open: current.open,
            loading: current.loading,
            failed: current.failed,
            states: null,
            Body,
            choices: [],
            selected: current.selected,
            totalMwh: null,
            summary: null,
            rows: baseRows,
            toggle,
            select,
            retry: () => void load(),
            invalidate,
        };
    }

    const hourBounds: Array<readonly [string, string]> = activeStates.hours.map(
        (start) => [
            start,
            new Date(Date.parse(start) + 3_600_000).toISOString(),
        ],
    );
    const choices = helpers.trialChoices(
        activeStates.hours,
        format.intervals(forecast.timezone, hourBounds),
        t("startOfDay"),
    );
    const thresholdByValue = new Map(
        choices.map((choice) => [choice.value, choice.threshold]),
    );
    const labelByValue = new Map(
        choices.map((choice) => [choice.value, choice.label]),
    );
    const thresholds = activeStates.outages.map(
        (_, index) =>
            thresholdByValue.get(current.selected[index] ?? "start") ?? 0,
    );
    const rows = helpers.applyTrialIntervals(
        baseRows,
        activeStates,
        thresholds,
        {
            resolutionMinutes,
            date: forecast.date,
            timezone: forecast.timezone,
        },
    );
    const totalMwh = helpers.trialDayTotal(activeStates, thresholds);
    const summary: ActiveTrialSummary | null =
        totalMwh === null
            ? null
            : {
                  totalMwh,
                  planText: helpers.trialPlanColumn(
                      forecast,
                      activeStates,
                      thresholds,
                      plant.displayUnits,
                      locale,
                  ),
                  choiceSummary: buildChoiceSummary(
                      helpers,
                      activeStates,
                      current.selected,
                      labelByValue,
                      t("startOfDay"),
                      (mw) => format.panelPower(mw, plant.displayUnits),
                      t,
                  ),
              };

    return {
        allowed,
        open: current.open,
        loading: current.loading,
        failed: current.failed,
        states: activeStates,
        Body,
        choices,
        selected: current.selected,
        totalMwh,
        summary,
        rows,
        toggle,
        select,
        retry: () => void load(),
        invalidate,
    };
}
