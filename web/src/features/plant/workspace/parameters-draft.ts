import type { Plant } from "@/lib/api";
import type { Configuration } from "@/features/portfolio/plant-configuration-fields";
import type { DisplayUnits } from "@/ui/plant-units";

export type EditableParameters = Omit<
    Configuration,
    "forecast_unavailable_reason"
>;
export type Values = EditableParameters & { name: string };
export type ValueField = keyof Values;

const VALUE_FIELDS = [
    "name",
    "mounting_type",
    "production_start",
    "inverter_capacity_mw",
    "measurement_basis",
] as const satisfies readonly ValueField[];

export type Conflict = {
    before: Values;
    current: Values;
    typed: Values;
    changed: ValueField[];
    contested: ValueField[];
};

// The fields show `values` and remount when `key` changes; `server` holds the server's
// values of revision `base`, so an edit is what differs from them.
export type Draft = {
    key: number;
    base: number;
    server: Values;
    values: Values;
    edited: boolean;
    inputUnits: DisplayUnits;
    conflict: Conflict | null;
};

function plantValues(plant: Plant, parameters: EditableParameters): Values {
    return {
        name: plant.name,
        mounting_type: parameters.mounting_type,
        production_start: parameters.production_start,
        inverter_capacity_mw: parameters.inverter_capacity_mw,
        measurement_basis: parameters.measurement_basis,
    };
}

export function loadedDraft(
    plant: Plant,
    parameters: EditableParameters,
    key: number,
): Draft {
    const server = plantValues(plant, parameters);
    return {
        key,
        base: plant.parameters_revision,
        server,
        values: server,
        edited: false,
        inputUnits: plant.display_units,
        conflict: null,
    };
}

export function conflictDraft(
    draft: Draft,
    typed: Values,
    current: Plant,
    parameters: EditableParameters,
): Draft {
    const now = plantValues(current, parameters);
    const before = draft.conflict?.before ?? draft.server;
    const edits = VALUE_FIELDS.filter(
        (field) => typed[field] !== draft.server[field],
    );
    const values: Values = { ...now };
    for (const field of edits) Object.assign(values, { [field]: typed[field] });
    const changed = VALUE_FIELDS.filter(
        (field) => before[field] !== now[field],
    );
    return {
        key: draft.key + 1,
        base: current.parameters_revision,
        server: now,
        values,
        edited: true,
        inputUnits: current.display_units,
        conflict: {
            before,
            current: now,
            typed,
            changed,
            contested: changed.filter(
                (field) => edits.includes(field) && typed[field] !== now[field],
            ),
        },
    };
}
