"use client";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
import type { Forecast } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOwner } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { useExportPlant } from "@/ui/export-plant";
import { usePlantUnits } from "@/ui/plant-units";
import { selectedFigureQuery } from "./model";
import styles from "./return-hour-trial.module.css";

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
    return { allowed, stamp, scopeKey };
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

function useReturnHourTrial({
    forecast,
    issued,
    resolutionMinutes,
    retired: externalRetired = false,
    onRetire,
    onRefresh,
}: {
    forecast: Forecast;
    issued: boolean;
    resolutionMinutes: 15 | 60;
    retired?: boolean;
    onRetire?: () => void;
    onRefresh?: () => void;
}) {
    const queryClient = useQueryClient();
    const owner = useOwner();
    const plant = useExportPlant();
    const plantId = forecast.plant_id ?? plant.id;
    const { allowed, stamp, scopeKey } = trialScope(forecast, plantId, issued);
    const [picked, setPicked] = useState<{
        key: string;
        choices: string[] | null;
    } | null>(null);
    const [retiredScope, setRetiredScope] = useState<string | null>(null);
    const [ackedExternalRetired, setAckedExternalRetired] = useState<
        string | null
    >(null);
    if (picked && picked.key !== scopeKey) setPicked(null);
    if (retiredScope && retiredScope !== scopeKey) setRetiredScope(null);
    if (!externalRetired && ackedExternalRetired !== null) {
        setAckedExternalRetired(null);
    } else if (externalRetired && ackedExternalRetired !== scopeKey) {
        setAckedExternalRetired(scopeKey);
        if (picked?.key === scopeKey) setPicked(null);
    }
    const retired = externalRetired || retiredScope === scopeKey;
    const open = Boolean(allowed && picked?.key === scopeKey);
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

    const queryKey = ["return-hours", owner, plantId, forecast.date, stamp];
    useEffect(() => {
        if (!externalRetired) return;
        queryClient.removeQueries({
            queryKey: ["return-hours", owner, plantId, forecast.date, stamp],
        });
    }, [externalRetired, queryClient, owner, plantId, forecast.date, stamp]);

    const retire = () => {
        queryClient.removeQueries({ queryKey });
        if (currentScope.current !== scopeKey) return false;
        setRetiredScope(scopeKey);
        onRetire?.();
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
            !retired && previousQuery?.queryKey[4] === stamp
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

export type ReturnHourTrialSnapshot = {
    scopeKey: string;
    data: ReturnHourTrialData | null;
    pending: boolean;
};

export function ReturnHourTrialSection({
    forecast,
    resolutionMinutes,
    refreshing = false,
    retired = false,
    onRetire,
    onRefresh,
    onSnapshot,
}: {
    forecast: Forecast;
    resolutionMinutes: 15 | 60;
    refreshing?: boolean;
    retired?: boolean;
    onRetire?: () => void;
    onRefresh?: () => void;
    onSnapshot: (snapshot: ReturnHourTrialSnapshot) => void;
}) {
    const plant = useExportPlant();
    const plantId = forecast.plant_id ?? plant.id;
    const { scopeKey } = trialScope(forecast, plantId, true);
    const trial = useReturnHourTrial({
        forecast,
        issued: true,
        resolutionMinutes,
        retired,
        onRetire,
        onRefresh,
    });
    useEffect(() => {
        onSnapshot({
            scopeKey,
            data: trial.data,
            pending: trial.pending,
        });
    }, [scopeKey, trial.data, trial.pending, onSnapshot]);
    return (
        <ReturnHourTrial
            {...trial}
            refreshing={refreshing}
            onRefresh={onRefresh}
        />
    );
}

function ReturnHourTrial({
    open,
    retired,
    refreshing = false,
    pending,
    failed,
    shell,
    choices,
    data: trial,
    toggle: onToggle,
    select: onSelect,
    retry: onRetry,
    onRefresh,
}: ReturnType<typeof useReturnHourTrial> & {
    refreshing?: boolean;
    onRefresh?: () => void;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const baseId = useId();
    const panelId = `${baseId}-panel`;
    const multi = (shell?.outages.length ?? 0) > 1;
    const energy =
        trial?.result.daylight?.energy_mwh ?? trial?.result.energy_mwh;
    const totalText =
        !pending && energy != null
            ? format.summaryQuantity(energy, units)
            : null;
    const staleNotice = retired ? (
        refreshing ? (
            <p className="fine" role="status">
                {t("trialLoading")}
            </p>
        ) : (
            <p className="fine" role="alert">
                {t("trialChanged")}{" "}
                {onRefresh && (
                    <button
                        type="button"
                        className="text-button"
                        onClick={onRefresh}
                    >
                        {t("trialRefresh")}
                    </button>
                )}
            </p>
        )
    ) : null;

    return (
        <div className={styles.root}>
            <button
                type="button"
                className={`text-button ${styles.toggle}`}
                aria-expanded={open}
                aria-controls={panelId}
                onClick={onToggle}
            >
                <span aria-hidden="true">{open ? "▾" : "▸"}</span>{" "}
                {t("tryAnotherHour")}
            </button>
            {!open && staleNotice}
            {open && (
                <div id={panelId} className={styles.body}>
                    {retired ? (
                        staleNotice
                    ) : failed ? (
                        <p className="fine" role="alert">
                            {t("trialFailed")}{" "}
                            <button
                                type="button"
                                className="text-button"
                                onClick={onRetry}
                            >
                                {t("trialRetry")}
                            </button>
                        </p>
                    ) : (
                        <>
                            {shell && shell.choices.length > 0 && (
                                <div className={styles.controls}>
                                    {shell.outages.map((outage, index) => {
                                        const selectId = `${baseId}-hour-${index}`;
                                        return (
                                            <label
                                                key={index}
                                                htmlFor={selectId}
                                                className={styles.field}
                                            >
                                                <span>
                                                    {multi
                                                        ? `${outage.label} · ${t("returnHour")}`
                                                        : t("returnHour")}
                                                </span>
                                                <select
                                                    id={selectId}
                                                    value={
                                                        choices[index] ??
                                                        outage.choice
                                                    }
                                                    onChange={(event) =>
                                                        onSelect(
                                                            index,
                                                            event.target.value,
                                                        )
                                                    }
                                                >
                                                    {shell.choices.map(
                                                        (choice) => (
                                                            <option
                                                                key={
                                                                    choice.value
                                                                }
                                                                value={
                                                                    choice.value
                                                                }
                                                            >
                                                                {choice.label}
                                                            </option>
                                                        ),
                                                    )}
                                                </select>
                                            </label>
                                        );
                                    })}
                                </div>
                            )}
                            {pending && (
                                <p className="fine" role="status">
                                    {t("trialLoading")}
                                </p>
                            )}
                            {totalText && (
                                <p className={`fine ${styles.note}`}>
                                    {t("trialSummary", { total: totalText })}
                                </p>
                            )}
                        </>
                    )}
                </div>
            )}
        </div>
    );
}
