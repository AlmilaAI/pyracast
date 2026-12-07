"use client";
import { useTranslations } from "next-intl";
import { Field } from "@/ui/form";

export function decimalValue(text: string): number | undefined {
    const value = text.trim();
    if (!value) return undefined;
    if (!/^-?(?:\d+(?:[.,]\d+)?|[.,]\d+)$/.test(value)) return Number.NaN;
    const number = Number(value.replace(",", "."));
    return Number.isFinite(number) ? number : Number.NaN;
}

export type CapacityValues = {
    dc_capacity_mw: string;
    export_limit_mw: string;
};

export function CapacityValueFields({
    values,
    onChange,
    exportFirst = false,
}: {
    values: CapacityValues;
    onChange: (field: keyof CapacityValues, value: string) => void;
    exportFirst?: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const panels = decimalValue(values.dc_capacity_mw);
    const limit = decimalValue(values.export_limit_mw);
    const fields = exportFirst
        ? (["export_limit_mw", "dc_capacity_mw"] as const)
        : (["dc_capacity_mw", "export_limit_mw"] as const);
    return fields.map((field) => (
        <Field
            key={field}
            name={field}
            label={t(
                field === "dc_capacity_mw"
                    ? "dcCapacityLabel"
                    : "exportLimitLabel",
            )}
            inputMode="decimal"
            value={values[field]}
            hint={
                field === "export_limit_mw" &&
                panels !== undefined &&
                limit !== undefined &&
                limit > panels
                    ? t("limitAbovePanels")
                    : undefined
            }
            warningHint
            onChange={(event) => onChange(field, event.currentTarget.value)}
        />
    ));
}
