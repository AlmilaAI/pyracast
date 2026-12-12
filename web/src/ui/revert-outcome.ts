"use client";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { RevertOutcome } from "@/lib/production";

export function useRevertOutcomeText() {
    const t = useTranslations("ProductionHistory");
    const format = useFormat();
    return (outcome: RevertOutcome) => {
        switch (outcome.kind) {
            case "earlier_entered":
                return t("revert_earlier_entered", {
                    value: format.recordedQuantity(outcome.energy, "MWh"),
                });
            case "meter":
                return t("revert_meter", {
                    value: format.recordedQuantity(outcome.energy, "MWh"),
                });
            case "none":
                return t("revert_none");
        }
    };
}
