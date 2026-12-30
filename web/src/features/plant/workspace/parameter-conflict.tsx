"use client";
import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { ChangedFields } from "@/ui/changed-fields";
import { usePlantUnits } from "@/ui/plant-units";
import type { Conflict, ValueField, Values } from "./parameters-draft";

const LABELS = {
    name: "plantName",
    production_start: "productionStart",
    inverter_capacity_mw: "inverterCapacityLabel",
    measurement_basis: "measurementPoint",
    mounting_type: "mountingType",
} as const satisfies Record<ValueField, string>;

const CHOICES = {
    net_export: "netExport",
    ac_generation: "acGeneration",
    fixed: "fixed",
    tracking: "tracking",
    dual_axis: "dual_axis",
} as const;

export function ParameterConflict({ conflict }: { conflict: Conflict }) {
    const t = useTranslations("PlantWorkspace");
    const fields = useTranslations("PlantConfiguration");
    const format = useFormat();
    const units = usePlantUnits();
    const label = (field: ValueField) =>
        field === "inverter_capacity_mw"
            ? fields(LABELS[field], { unit: units.ac_power })
            : fields(LABELS[field]);
    const show = (values: Values, field: ValueField): string => {
        if (field === "name") return values.name || MISSING;
        if (field === "measurement_basis")
            return fields(CHOICES[values.measurement_basis]);
        if (field === "mounting_type")
            return values.mounting_type === null
                ? MISSING
                : fields(CHOICES[values.mounting_type]);
        if (field === "production_start")
            return format.day(values.production_start);
        return format.recordedScaled(values.inverter_capacity_mw, units.scale);
    };
    if (conflict.changed.length === 0) return null;
    return (
        <div className="notice">
            <p>{t("serverChanges")}</p>
            <ChangedFields
                changes={conflict.changed.map((field) => ({
                    field,
                    label: label(field),
                    before: show(conflict.before, field),
                    after: show(conflict.current, field),
                    note: conflict.contested.includes(field)
                        ? t("editKept", { value: show(conflict.typed, field) })
                        : undefined,
                }))}
            />
        </div>
    );
}
