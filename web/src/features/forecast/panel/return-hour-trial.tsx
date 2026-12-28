"use client";
import { useQuery } from "@tanstack/react-query";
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
import styles from "./return-hour-trial.module.css";

const returnHoursPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/return-hours/";

export type ReturnHourTrialData =
    components["schemas"]["ReturnHourTrialOutput"];

function returnHoursQuery(
    forecast: Forecast,
    resolutionMinutes: 15 | 60,
    stamp: string,
    returnAt?: string,
) {
    const selection = forecast.selection;
    const manualId =
        selection?.mode === "manual" && selection.forecast_id != null
            ? selection.forecast_id
            : undefined;
    const selectionMode =
        manualId === undefined && selection?.mode === "best"
            ? ("best" as const)
            : undefined;
    return {
        date: forecast.date,
        resolution_minutes: resolutionMinutes,
        ...(manualId !== undefined ? { forecast_id: manualId } : {}),
        ...(selectionMode !== undefined
            ? { selection_mode: selectionMode }
            : {}),
        ...(stamp ? { expected_stamp: stamp } : {}),
        ...(returnAt ? { return_at: returnAt } : {}),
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
    const owner = useOwner();
    const plant = useExportPlant();
    const allowed = Boolean(
        issued &&
        forecast.return_hours_available &&
        forecast.other_figure?.assumption === "outage_over" &&
        !forecast.forecast_update?.showing_as_issued &&
        forecast.forecast_update?.state !== "updating",
    );
    const stamp = forecast.figure_stamp ?? "";
    const scopeKey = `${forecast.plant_id ?? plant.id}|${forecast.date}|${stamp}|${forecast.forecast_update?.state ?? ""}|${forecast.other_figure?.assumption ?? ""}|${allowed ? "1" : "0"}`;
    const [picked, setPicked] = useState<{
        key: string;
        choices: string[] | null;
    } | null>(null);
    if (picked && picked.key !== scopeKey) setPicked(null);
    const open = Boolean(allowed && picked?.key === scopeKey);
    const conflictStamp = useRef<string | null>(null);
    useEffect(() => {
        conflictStamp.current = null;
    }, [scopeKey]);

    const returnAt =
        open && picked?.choices?.length ? picked.choices.join(",") : undefined;
    const params = returnHoursQuery(
        forecast,
        resolutionMinutes,
        stamp,
        returnAt,
    );

    const query = useQuery({
        queryKey: [
            "return-hours",
            owner,
            forecast.plant_id ?? plant.id,
            forecast.date,
            stamp,
            params,
        ],
        enabled: open,
        staleTime: 0,
        retry: false,
        refetchOnWindowFocus: false,
        placeholderData: (previous, previousQuery) =>
            previousQuery?.queryKey[4] === stamp ? previous : undefined,
        queryFn: async () => {
            try {
                const answer = await api.get(returnHoursPath, {
                    path: {
                        tenant_id: plant.tenantId,
                        region_id: plant.regionId,
                        plant_id: forecast.plant_id ?? plant.id,
                    },
                    query: params,
                });
                conflictStamp.current = null;
                if (!answer.trial) {
                    setPicked(null);
                    onRefresh?.();
                }
                return answer.trial ?? null;
            } catch (error) {
                if (
                    error instanceof ApiError &&
                    error.status === 409 &&
                    conflictStamp.current !== stamp
                ) {
                    conflictStamp.current = stamp;
                    setPicked(null);
                    onRefresh?.();
                    return null;
                }
                throw error;
            }
        },
    });

    const data = open && !query.isError ? (query.data ?? null) : null;
    return {
        allowed,
        open,
        loading: query.isFetching,
        failed: query.isError,
        data,
        toggle: () => setPicked(open ? null : { key: scopeKey, choices: null }),
        select: (index: number, value: string) => {
            const base = data
                ? data.outages.map((o) => o.choice)
                : (picked?.choices ?? []);
            const next = [...base];
            next[index] = value;
            setPicked({ key: scopeKey, choices: next });
        },
        retry: () => void query.refetch(),
        close: () => setPicked(null),
    };
}

export function ReturnHourTrial({
    open,
    loading,
    failed,
    trial,
    onToggle,
    onSelect,
    onRetry,
}: {
    open: boolean;
    loading: boolean;
    failed: boolean;
    trial: ReturnHourTrialData | null;
    onToggle: () => void;
    onSelect: (index: number, value: string) => void;
    onRetry: () => void;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const baseId = useId();
    const panelId = `${baseId}-panel`;
    const multi = (trial?.outages.length ?? 0) > 1;
    const energy =
        trial?.result.daylight?.energy_mwh ?? trial?.result.energy_mwh;
    const totalText =
        energy != null ? format.summaryQuantity(energy, units) : null;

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
            {open && (
                <div id={panelId} className={styles.body}>
                    {loading && !trial && (
                        <p className="fine" role="status">
                            {t("trialLoading")}
                        </p>
                    )}
                    {failed && (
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
                    )}
                    {!failed && trial && trial.choices.length > 0 && (
                        <>
                            <div className={styles.controls}>
                                {trial.outages.map((outage, index) => {
                                    const selectId = `${baseId}-hour-${index}`;
                                    const label = multi
                                        ? `${outage.label} · ${t("returnHour")}`
                                        : t("returnHour");
                                    return (
                                        <label
                                            key={index}
                                            htmlFor={selectId}
                                            className={styles.field}
                                        >
                                            <span>{label}</span>
                                            <select
                                                id={selectId}
                                                value={outage.choice}
                                                onChange={(event) =>
                                                    onSelect(
                                                        index,
                                                        event.target.value,
                                                    )
                                                }
                                            >
                                                {trial.choices.map((choice) => (
                                                    <option
                                                        key={choice.value}
                                                        value={choice.value}
                                                    >
                                                        {choice.label}
                                                    </option>
                                                ))}
                                            </select>
                                        </label>
                                    );
                                })}
                            </div>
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
