"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { RevertOutcome } from "@/lib/production";
import type { DisplayUnits } from "./plant-units";

type Bounds = { starts_at: string; ends_at: string };

export function useRevertOutcomeText(
    units: Pick<DisplayUnits, "energy" | "scale" | "hourly_decimals">,
) {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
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
                    items: outcome.entries
                        .map((entry) => {
                            const values = {
                                interval: intervalLabel(entry),
                                value: format.hourlyQuantity(
                                    entry.energy_mwh,
                                    units,
                                ),
                            };
                            return entry.source_kind === "earlier_entered"
                                ? t("revert_item_earlier_entered", values)
                                : t("revert_item_meter", values);
                        })
                        .join("; "),
                });
            case "none":
                return t("revert_none");
        }
    };
}
