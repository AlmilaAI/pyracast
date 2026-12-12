"use client";
import { useTranslations } from "next-intl";
import { useLayoutEffect, useRef, useState } from "react";
import { contactEmail } from "@/lib/public-metadata";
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

function PositiveExportLimitField({
    value,
    hint,
    allowEmpty = false,
    onChange,
}: {
    value: string;
    hint?: string;
    allowEmpty?: boolean;
    onChange: (value: string) => void;
}) {
    const t = useTranslations("PlantConfiguration");
    const input = useRef<HTMLInputElement>(null);
    const [blocked, setBlocked] = useState(false);
    const parsed = decimalValue(value);
    const refusal =
        allowEmpty && parsed === undefined
            ? ""
            : parsed === undefined || Number.isNaN(parsed) || parsed <= 0
              ? t("positiveExportLimit")
              : "";
    useLayoutEffect(() => input.current?.setCustomValidity(refusal), [refusal]);
    return (
        <Field
            ref={input}
            name="export_limit_mw"
            label={t("exportLimitLabel")}
            inputMode="decimal"
            value={value}
            hint={hint}
            warningHint={!allowEmpty || Boolean(hint && parsed !== undefined)}
            feedback={
                blocked && refusal
                    ? { message: refusal, status: "invalid" }
                    : undefined
            }
            onChange={(event) => onChange(event.currentTarget.value)}
            onInvalid={() => setBlocked(true)}
        />
    );
}

export function CapacityValueFields({
    values,
    onChange,
    exportFirst = false,
    exportLimitReadOnly,
    requirePositiveExportLimit = false,
    exportLimitUnknown = false,
}: {
    values: CapacityValues;
    onChange: (field: keyof CapacityValues, value: string) => void;
    exportFirst?: boolean;
    exportLimitReadOnly?: string;
    requirePositiveExportLimit?: boolean;
    exportLimitUnknown?: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const panels = decimalValue(values.dc_capacity_mw);
    const limit = decimalValue(values.export_limit_mw);
    const limitAboveHint =
        panels !== undefined && limit !== undefined && limit > panels
            ? t("limitAbovePanels")
            : undefined;
    const exportHint =
        limitAboveHint ??
        (exportLimitUnknown ? t("exportLimitUnknownHint") : undefined);
    const fields = exportFirst
        ? (["export_limit_mw", "dc_capacity_mw"] as const)
        : (["dc_capacity_mw", "export_limit_mw"] as const);
    return fields.map((field) => {
        if (field === "export_limit_mw" && exportLimitReadOnly !== undefined) {
            return (
                <div key={field} className="field">
                    <span className="field-label">{t("exportLimitLabel")}</span>
                    <p className="field-static">{exportLimitReadOnly}</p>
                    <span className="field-hint">
                        {t("exportLimitSetByPyracast", {
                            contact: contactEmail,
                        })}
                    </span>
                </div>
            );
        }
        if (
            field === "export_limit_mw" &&
            (requirePositiveExportLimit || exportLimitUnknown)
        ) {
            return (
                <PositiveExportLimitField
                    key={field}
                    value={values.export_limit_mw}
                    hint={exportHint}
                    allowEmpty={exportLimitUnknown}
                    onChange={(value) => onChange(field, value)}
                />
            );
        }
        return (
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
                hint={field === "export_limit_mw" ? limitAboveHint : undefined}
                warningHint
                onChange={(event) => onChange(field, event.currentTarget.value)}
            />
        );
    });
}
