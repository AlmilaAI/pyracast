"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { RevertOutcome } from "@/lib/production";
import type { DisplayUnits } from "./plant-units";

type Bounds = { starts_at: string; ends_at: string };

function useMultipleItemsText(
    units: Pick<DisplayUnits, "energy" | "scale" | "hourly_decimals">,
) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    return (
        entries: readonly Extract<
            RevertOutcome,
            { kind: "multiple" }
        >["entries"][number][],
        intervalLabel: (bounds: Bounds) => string,
    ) =>
        entries
            .map((entry) => {
                const values = {
                    interval: intervalLabel(entry),
                    value: format.hourlyQuantity(entry.energy_mwh, units),
                };
                return entry.source_kind === "earlier_entered"
                    ? t("revert_item_earlier_entered", values)
                    : t("revert_item_meter", values);
            })
            .join("; ");
}

export function useRevertOutcomeText(
    units: Pick<DisplayUnits, "energy" | "scale" | "hourly_decimals">,
) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    const multipleItems = useMultipleItemsText(units);
    return (
        outcome: RevertOutcome,
        intervalLabel: (bounds: Bounds) => string,
    ) => {
        switch (outcome.kind) {
            case "earlier_entered":
                return t("revert_earlier_entered", {
                    value: format.hourlyQuantity(outcome.energy, units),
                });
            case "meter":
                return t("revert_meter", {
                    value: format.hourlyQuantity(outcome.energy, units),
                });
            case "bounded": {
                const values = {
                    interval: intervalLabel(outcome.entry),
                    value: format.hourlyQuantity(
                        outcome.entry.energy_mwh,
                        units,
                    ),
                };
                return outcome.entry.source_kind === "earlier_entered"
                    ? t("revert_earlier_entered_interval", values)
                    : t("revert_meter_interval", values);
            }
            case "multiple":
                return t("revert_multiple", {
                    items: multipleItems(outcome.entries, intervalLabel),
                });
            case "none":
                return t("revert_none");
        }
    };
}

export function useGroupRemovalText(
    units: Pick<DisplayUnits, "energy" | "scale" | "hourly_decimals">,
) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    const multipleItems = useMultipleItemsText(units);
    const outcomeSentence = (
        outcome: RevertOutcome,
        intervalLabel: (bounds: Bounds) => string,
        hour?: string,
    ) => {
        switch (outcome.kind) {
            case "earlier_entered":
                return hour
                    ? t("group_applies_earlier_entered_interval", {
                          interval: hour,
                          value: format.hourlyQuantity(outcome.energy, units),
                      })
                    : t("group_applies_earlier_entered", {
                          value: format.hourlyQuantity(outcome.energy, units),
                      });
            case "meter":
                return hour
                    ? t("group_applies_meter_interval", {
                          interval: hour,
                          value: format.hourlyQuantity(outcome.energy, units),
                      })
                    : t("group_applies_meter", {
                          value: format.hourlyQuantity(outcome.energy, units),
                      });
            case "bounded": {
                const values = {
                    interval: intervalLabel(outcome.entry),
                    value: format.hourlyQuantity(
                        outcome.entry.energy_mwh,
                        units,
                    ),
                };
                return outcome.entry.source_kind === "earlier_entered"
                    ? t("group_applies_earlier_entered_interval", values)
                    : t("group_applies_meter_interval", values);
            }
            case "multiple":
                return t("group_applies_multiple", {
                    items: multipleItems(outcome.entries, intervalLabel),
                });
            case "none":
                return hour
                    ? t("group_applies_none_interval", { interval: hour })
                    : t("group_applies_none");
        }
    };
    return {
        summary: (
            hour: string,
            count: number,
            outcome: RevertOutcome | null,
            intervalLabel: (bounds: Bounds) => string,
        ) => {
            const lead = t("group_removed_hour", { hour, count });
            return outcome
                ? `${lead} ${outcomeSentence(outcome, intervalLabel)}`
                : lead;
        },
        confirmation: (
            hour: string,
            outcome: RevertOutcome,
            intervalLabel: (bounds: Bounds) => string,
        ) => outcomeSentence(outcome, intervalLabel, hour),
    };
}
