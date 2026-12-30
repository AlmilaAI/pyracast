import type { PlantRegimeSummary } from "@/ui/export-plant";
import type { DisplayUnits } from "@/ui/plant-units";

function inForceLicenceKind(
    regimeRows: readonly PlantRegimeSummary[],
    day: string,
): "licensed" | "unlicensed" | "missing" {
    let active: PlantRegimeSummary | undefined;
    for (const row of regimeRows) {
        if (
            row.first_day <= day &&
            (!active || row.first_day > active.first_day)
        ) {
            active = row;
        }
    }
    return active ? active.licence_kind : "missing";
}

export function canShowFiledPlanAction({
    date,
    live,
    issued,
    hasPlanDeadlines,
    regimeRows,
    displayUnitsRegime,
    keep,
    manage,
    propose,
}: {
    date: string;
    live: boolean;
    issued: boolean;
    hasPlanDeadlines: boolean;
    regimeRows?: readonly PlantRegimeSummary[] | null;
    displayUnitsRegime: DisplayUnits["regime"];
    keep: boolean;
    manage: boolean;
    propose: boolean;
}): boolean {
    if (!keep || !(manage || propose)) return false;
    if (!issued || !live || !hasPlanDeadlines) return false;
    if (regimeRows != null) {
        return inForceLicenceKind(regimeRows, date) === "licensed";
    }
    return displayUnitsRegime !== "unlicensed";
}
