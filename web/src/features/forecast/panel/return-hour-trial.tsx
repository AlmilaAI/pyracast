"use client";
import { useTranslations } from "next-intl";
import { useId } from "react";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import type { useReturnHourTrial } from "./use-return-hour-trial";
import styles from "./return-hour-trial.module.css";

export function ReturnHourTrialSection({
    open,
    loadingId,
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
    loadingId: string;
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
                                <p
                                    id={loadingId}
                                    className="fine"
                                    role="status"
                                >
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
