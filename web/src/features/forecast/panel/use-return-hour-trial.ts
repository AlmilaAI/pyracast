"use client";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocale } from "next-intl";
import { useLayoutEffect, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOwner } from "@/lib/api/query";

import type { components } from "@/lib/schema";
import { useExportPlant } from "@/ui/export-plant";

import { selectedFigureQuery } from "./model";

const returnHoursPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/return-hours/";

export type ReturnHourTrialData =
    components["schemas"]["ReturnHourTrialOutput"];

function choicesMatch(
    trial: ReturnHourTrialData | null,
    chosen: readonly string[] | null,
): boolean {
    if (!trial) return false;
    if (!chosen) return true;
    return (
        trial.outages.length === chosen.length &&
        trial.outages.every((outage, index) => outage.choice === chosen[index])
    );
}

function trialView(
    active: boolean,
    activeChoices: readonly string[] | null,
    query: {
        isError: boolean;
        isFetching: boolean;
        isPlaceholderData: boolean;
        data: ReturnHourTrialData | null | undefined;
    },
) {
    const shell = active && !query.isError ? (query.data ?? null) : null;
    const matched = choicesMatch(shell, activeChoices);
    const pending = Boolean(
        active &&
        !query.isError &&
        (query.isFetching || query.isPlaceholderData || !matched),
    );
    return {
        pending,
        failed: active && query.isError,
        shell,
        data: !pending && matched ? shell : null,
        choices:
            activeChoices ??
            shell?.outages.map((outage) => outage.choice) ??
            [],
    };
}

function useFigureIdentity(forecast: Forecast, resolutionMinutes: 15 | 60) {
    const owner = useOwner();
    const plant = useExportPlant();
    const plantId = forecast.plant_id ?? plant.id;
    const selection = forecast.selection;
    const selectionKey = JSON.stringify([
        owner,
        plant.tenantId,
        plant.regionId,
        plantId,
        forecast.date,
        selection?.mode,
        selection?.mode === "manual" ? selection.forecast_id : null,
    ]);
    const figureKey = JSON.stringify([
        selectionKey,
        selection?.forecast_id,
        forecast.figure_stamp,
        resolutionMinutes,
    ]);
    // Keep a rejection with the cached figure, even across a day or language switch.
    const rejectionKey = [
        owner,
        plant.tenantId,
        "rejected-forecast",
        figureKey,
    ];
    const rejected =
        useQuery<boolean>({ queryKey: rejectionKey, queryFn: skipToken })
            .data === true;
    return { plant, plantId, selectionKey, figureKey, rejectionKey, rejected };
}

export function useReturnHourTrial({
    forecast,
    issued,
    resolutionMinutes,
    onRefresh,
}: {
    forecast: Forecast;
    issued: boolean;
    resolutionMinutes: 15 | 60;
    onRefresh?: () => void;
}) {
    const queryClient = useQueryClient();
    const { plant, plantId, selectionKey, figureKey, rejectionKey, rejected } =
        useFigureIdentity(forecast, resolutionMinutes);
    const allowed = Boolean(
        issued &&
        forecast.return_hours_available &&
        forecast.other_figure?.assumption === "outage_over" &&
        forecast.forecast_update?.state !== "updating",
    );
    const scopeKey = JSON.stringify([
        figureKey,
        useLocale(),
        forecast.forecast_update?.state,
        forecast.other_figure?.assumption,
        allowed,
    ]);
    const [picked, setPicked] = useState<{
        key: string;
        choices: string[] | null;
    } | null>(null);
    const [retiredScope, setRetiredScope] = useState<string | null>(null);
    if (picked && picked.key !== scopeKey) setPicked(null);
    if (retiredScope && retiredScope !== scopeKey) setRetiredScope(null);
    const retired = rejected || retiredScope === scopeKey;
    const open = Boolean(allowed && !retired && picked?.key === scopeKey);
    const activeChoices = open ? (picked?.choices ?? null) : null;
    const returnAt = activeChoices?.length
        ? activeChoices.join(",")
        : undefined;
    const params = {
        ...selectedFigureQuery(forecast, resolutionMinutes),
        ...(returnAt ? { return_at: returnAt } : {}),
    };

    const current = useRef<{ figureKey: string; scopeKey: string } | null>(
        null,
    );
    useLayoutEffect(() => {
        current.current = { figureKey, scopeKey };
        return () => {
            current.current = null;
        };
    }, [figureKey, scopeKey]);

    const queryKey = ["return-hours", scopeKey];
    function rejectFigure() {
        if (
            current.current?.figureKey !== figureKey ||
            queryClient.getQueryData(rejectionKey)
        )
            return false;
        queryClient.setQueryData(rejectionKey, true);
        queryClient.removeQueries({
            queryKey: ["return-hours", current.current.scopeKey],
        });
        setPicked(null);
        onRefresh?.();
        return true;
    }

    const query = useQuery({
        queryKey: [...queryKey, params],
        enabled: open,
        staleTime: 0,
        retry: false,
        refetchOnWindowFocus: false,
        placeholderData: (previous, previousQuery) =>
            !retired && previousQuery?.queryKey[1] === scopeKey
                ? previous
                : undefined,
        queryFn: async () => {
            try {
                const answer = await api.get(returnHoursPath, {
                    path: {
                        tenant_id: plant.tenantId,
                        region_id: plant.regionId,
                        plant_id: plantId,
                    },
                    query: params,
                });
                if (!answer.trial && current.current?.scopeKey === scopeKey) {
                    queryClient.removeQueries({ queryKey });
                    setRetiredScope(scopeKey);
                    setPicked(null);
                    onRefresh?.();
                }
                return answer.trial ?? null;
            } catch (error) {
                if (error instanceof ApiError && error.status === 409) {
                    rejectFigure();
                    return null;
                }
                throw error;
            }
        },
    });

    const view = trialView(open, activeChoices, query);
    return {
        allowed,
        open,
        retired,
        ...view,
        toggle: () => setPicked(open ? null : { key: scopeKey, choices: null }),
        select: (index: number, value: string) => {
            setPicked((prev) => {
                const base =
                    prev?.key === scopeKey && prev.choices
                        ? prev.choices
                        : view.choices;
                const next = [...base];
                next[index] = value;
                return { key: scopeKey, choices: next };
            });
        },
        retry: () => void query.refetch(),
        selectionKey,
        figureKey,
        rejected,
        rejectFigure,
    };
}
