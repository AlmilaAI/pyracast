"use client";
import { useLocale, useTranslations } from "next-intl";
import { useLayoutEffect, useRef, useState } from "react";
import {
    ambiguousThousandsDot,
    type ExistingPlantUnit,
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

export function exportLimitUnit(units: DisplayUnits): ExistingPlantUnit {
    return units.regime === "licensed"
        ? units.scale === 1
            ? "MWe"
            : "kWe"
        : units.power;
}

function PositiveExportLimitField({
    value,
    label,
    positiveError,
    hint,
    warningHint,
    allowEmpty,
    onChange,
}: {
    value: string;
    label: string;
    positiveError: string;
    hint: string | undefined;
    warningHint: boolean;
    allowEmpty: boolean;
    onChange: (value: string) => void;
}) {
    const input = useRef<HTMLInputElement>(null);
    const [blocked, setBlocked] = useState(false);
    const parsed = decimalValue(value);
    const refusal =
        allowEmpty && parsed === undefined
            ? ""
            : parsed === undefined || Number.isNaN(parsed) || parsed <= 0
              ? positiveError
              : "";
    useLayoutEffect(() => input.current?.setCustomValidity(refusal), [refusal]);
    return (
        <Field
            ref={input}
            name="export_limit_mw"
            label={label}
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
    /** Given where the limit may stay empty. */
    exportLimitHint: string | undefined;
}) {
    const t = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const limitUnit = exportLimitUnit(units);
    const limitLabel = t("exportLimitLabel", { unit: limitUnit });
    const licensedHint =
        units.regime === "licensed" ? t("licensedExportLimitHint") : undefined;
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
        limitUnit,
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
    const exportHint = exportWarningHint ?? exportEquivalent ?? licensedHint;
    const extraExportHints = [
        exportWarningHint ? exportEquivalent : undefined,
        exportHint !== licensedHint ? licensedHint : undefined,
    ].filter((value): value is string => Boolean(value));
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
                    <span className="field-label">{limitLabel}</span>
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
                        label={limitLabel}
                        positiveError={t("positiveExportLimit")}
                        hint={exportHint}
                        warningHint={!!exportWarningHint && limit !== undefined}
                        allowEmpty={!!exportLimitHint}
                        onChange={(value) => onChange("export_limit_mw", value)}
                    />
                    {extraExportHints.map((hint) => (
                        <p key={hint} className="field-hint">
                            {hint}
                        </p>
                    ))}
                    {thousandsWarning("export_limit_mw", limitUnit)}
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
