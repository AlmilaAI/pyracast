"use client";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocale } from "next-intl";
import { useEffect, useRef, useState } from "react";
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

function trialScope(forecast: Forecast, plantId: number, issued: boolean) {
    const allowed = Boolean(
        issued &&
        forecast.return_hours_available &&
        forecast.other_figure?.assumption === "outage_over" &&
        forecast.forecast_update?.state !== "updating",
    );
    const stamp = forecast.figure_stamp ?? "";
    const scopeKey = `${plantId}|${forecast.date}|${stamp}|${forecast.forecast_update?.state ?? ""}|${forecast.other_figure?.assumption ?? ""}|${allowed ? "1" : "0"}`;
    return { allowed, scopeKey };
}

function trialView(
    open: boolean,
    retired: boolean,
    activeChoices: readonly string[] | null,
    query: {
        isError: boolean;
        isFetching: boolean;
        isPlaceholderData: boolean;
        data: ReturnHourTrialData | null | undefined;
    },
) {
    const active = open && !retired;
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
    const owner = useOwner();
    const plant = useExportPlant();
    const plantId = forecast.plant_id ?? plant.id;
    const { allowed, scopeKey: figure } = trialScope(forecast, plantId, issued);
    const locale = useLocale();
    const scopeKey = JSON.stringify([
        owner,
        plant.tenantId,
        plant.regionId,
        figure,
        locale,
        forecast.selection?.mode,
        forecast.selection?.forecast_id,
        resolutionMinutes,
    ]);
    const [picked, setPicked] = useState<{
        key: string;
        choices: string[] | null;
    } | null>(null);
    const [retiredScope, setRetiredScope] = useState<string | null>(null);
    if (picked && picked.key !== scopeKey) setPicked(null);
    if (retiredScope && retiredScope !== scopeKey) setRetiredScope(null);
    const retired = retiredScope === scopeKey;
    const open = Boolean(allowed && !retired && picked?.key === scopeKey);
    const activeChoices = open && !retired ? (picked?.choices ?? null) : null;
    const returnAt = activeChoices?.length
        ? activeChoices.join(",")
        : undefined;
    const params = {
        ...selectedFigureQuery(forecast, resolutionMinutes),
        ...(returnAt ? { return_at: returnAt } : {}),
    };

    const currentScope = useRef(scopeKey);
    useEffect(() => {
        currentScope.current = scopeKey;
    }, [scopeKey]);

    const queryKey = ["return-hours", scopeKey];
    const retire = () => {
        queryClient.removeQueries({ queryKey });
        if (currentScope.current !== scopeKey) return false;
        setRetiredScope(scopeKey);

        setPicked((prev) => (prev?.key === scopeKey ? null : prev));
        return true;
    };

    const query = useQuery({
        queryKey: [...queryKey, params],
        enabled: open && !retired,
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
                if (!answer.trial && retire()) onRefresh?.();
                return answer.trial ?? null;
            } catch (error) {
                if (error instanceof ApiError && error.status === 409) {
                    if (retire()) onRefresh?.();
                    return null;
                }
                throw error;
            }
        },
    });

    const view = trialView(open, retired, activeChoices, query);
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
        retire,
    };
}
