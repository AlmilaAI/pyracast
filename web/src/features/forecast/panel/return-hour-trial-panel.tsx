"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import {
    applyTrialIntervals,
    outageControlLabels,
    trialChoices,
    trialDayTotal,
    trialPlanColumn,
    type ReturnHourStates,
    type TrialChoice,
} from "./return-hour-trial";
import styles from "./return-hour-trial.module.css";

export const trialHelpers = {
    applyTrialIntervals,
    outageControlLabels,
    trialChoices,
    trialDayTotal,
    trialPlanColumn,
};

export function ReturnHourTrialBody({
    panelId,
    baseId,
    loading,
    failed,
    states,
    choices,
    selected,
    totalMwh,
    onSelect,
    onRetry,
}: {
    panelId: string;
    baseId: string;
    loading: boolean;
    failed: boolean;
    states: ReturnHourStates | null;
    choices: readonly TrialChoice[];
    selected: readonly string[];
    totalMwh: number | null;
    onSelect: (index: number, value: string) => void;
    onRetry: () => void;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const units = usePlantUnits();
    const multi = (states?.outages.length ?? 0) > 1;
    const labels = states
        ? outageControlLabels(states.outages, {
              formatPanels: (mw) => format.panelPower(mw, units),
              fullLabel: t("trialOutageFull"),
              stationsLabel: (count, numbers) =>
                  t("trialOutageStations", { count, numbers }),
              panelsLabel: (panels) => t("trialOutagePanels", { panels }),
          })
        : [];
    const totalText =
        totalMwh != null ? format.summaryQuantity(totalMwh, units) : null;

    return (
        <div id={panelId} className={styles.body}>
            {loading && (
                <p className="fine" role="status">
                    {t("trialLoading")}
                </p>
            )}
            {!loading && failed && (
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
            {!loading && !failed && states && choices.length > 0 && (
                <>
                    <div className={styles.controls}>
                        {states.outages.map((_, index) => {
                            const selectId = `${baseId}-hour-${index}`;
                            const label = multi
                                ? `${labels[index]} · ${t("returnHour")}`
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
                                        value={selected[index] ?? "start"}
                                        onChange={(event) =>
                                            onSelect(index, event.target.value)
                                        }
                                    >
                                        {choices.map((choice) => (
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
    );
}
