"use client";
import { useLocale, useTranslations } from "next-intl";
import { useLayoutEffect, useRef, useState } from "react";
import {
    ambiguousThousandsDot,
    type ThousandsDotIssue,
} from "@/lib/format/number";
import { contactEmail } from "@/lib/public-metadata";
import { Field } from "@/ui/form";
import type { DisplayUnits } from "@/ui/plant-units";
import {
    ThousandsDotWarning,
    useEquivalentHint,
} from "@/ui/thousands-dot-warning";
import { decimalValue } from "./decimal";

export { decimalValue };

export type CapacityValues = {
    dc_capacity_mw: string;
    export_limit_mw: string;
};

function PositiveExportLimitField({
    value,
    unit,
    hint,
    warningHint,
    allowEmpty,
    onChange,
}: {
    value: string;
    unit: string;
    hint: string | undefined;
    warningHint: boolean;
    allowEmpty: boolean;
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
            label={t("exportLimitLabel", { unit })}
            inputMode="decimal"
            value={value}
            hint={hint}
            warningHint={warningHint}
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
    units,
    initialValues,
    confirmedDecimals,
    dotIssues,
    onChange,
    onConfirmDecimal,
    exportLimitReadOnly,
    exportLimitOptional,
    exportLimitHint,
}: {
    values: CapacityValues;
    units: DisplayUnits;
    initialValues: CapacityValues;
    confirmedDecimals: Partial<Record<keyof CapacityValues, string>>;
    dotIssues: Partial<Record<keyof CapacityValues, ThousandsDotIssue>>;
    onChange: (field: keyof CapacityValues, value: string) => void;
    onConfirmDecimal: (field: keyof CapacityValues, typed: string) => void;
    exportLimitReadOnly: string | undefined;
    exportLimitOptional: boolean;
    exportLimitHint: string | undefined;
}) {
    const t = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const panels = decimalValue(values.dc_capacity_mw);
    const limit = decimalValue(values.export_limit_mw);
    const dcDotPending = ambiguousThousandsDot(
        values.dc_capacity_mw,
        units.scale,
        initialValues.dc_capacity_mw,
        confirmedDecimals.dc_capacity_mw,
        locale,
    );
    const exportDotPending = ambiguousThousandsDot(
        values.export_limit_mw,
        units.scale,
        initialValues.export_limit_mw,
        confirmedDecimals.export_limit_mw,
        locale,
    );
    const dcEquivalent = useEquivalentHint(
        panels,
        units.dc_power,
        dcDotPending !== null,
    );
    const exportEquivalent = useEquivalentHint(
        limit,
        units.power,
        exportDotPending !== null,
    );
    const effectivePanels = dcDotPending === null ? panels : undefined;
    const effectiveLimit = exportDotPending === null ? limit : undefined;
    const limitAboveHint =
        effectivePanels !== undefined &&
        effectiveLimit !== undefined &&
        effectiveLimit > effectivePanels
            ? t("limitAbovePanels")
            : undefined;
    const exportWarningHint = limitAboveHint ?? exportLimitHint;
    const thousandsWarning = (field: keyof CapacityValues, unit: string) => {
        const issue = dotIssues[field];
        return (
            issue && (
                <ThousandsDotWarning
                    issue={issue}
                    unit={unit}
                    onUseWhole={(whole) => onChange(field, whole)}
                    onConfirm={(typed) => onConfirmDecimal(field, typed)}
                />
            )
        );
    };
    return (
        <>
            {exportLimitReadOnly !== undefined ? (
                <div className="field">
                    <span className="field-label">
                        {t("exportLimitLabel", { unit: units.power })}
                    </span>
                    <p className="field-static">{exportLimitReadOnly}</p>
                    <span className="field-hint">
                        {t("exportLimitSetByPyracast", {
                            contact: contactEmail,
                        })}
                    </span>
                </div>
            ) : (
                <div>
                    <PositiveExportLimitField
                        value={values.export_limit_mw}
                        unit={units.power}
                        hint={exportWarningHint ?? exportEquivalent}
                        warningHint={
                            exportWarningHint !== undefined &&
                            (!exportLimitOptional || limit !== undefined)
                        }
                        allowEmpty={exportLimitOptional}
                        onChange={(value) => onChange("export_limit_mw", value)}
                    />
                    {exportWarningHint && exportEquivalent && (
                        <p className="field-hint">{exportEquivalent}</p>
                    )}
                    {thousandsWarning("export_limit_mw", units.power)}
                </div>
            )}
            <div>
                <Field
                    name="dc_capacity_mw"
                    label={t("dcCapacityLabel", { unit: units.dc_power })}
                    inputMode="decimal"
                    value={values.dc_capacity_mw}
                    hint={dcEquivalent}
                    onChange={(event) =>
                        onChange("dc_capacity_mw", event.currentTarget.value)
                    }
                />
                {thousandsWarning("dc_capacity_mw", units.dc_power)}
            </div>
        </>
    );
}
