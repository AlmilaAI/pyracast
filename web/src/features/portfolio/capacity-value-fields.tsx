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
    allowEmpty = false,
    onChange,
}: {
    value: string;
    unit: string;
    hint?: string;
    warningHint?: boolean;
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
            label={t("exportLimitLabel", { unit })}
            inputMode="decimal"
            value={value}
            hint={hint}
            warningHint={
                warningHint ??
                (!allowEmpty || Boolean(hint && parsed !== undefined))
            }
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
    exportFirst = false,
    exportLimitReadOnly,
    requirePositiveExportLimit = false,
    exportLimitUnknown = false,
}: {
    values: CapacityValues;
    units: DisplayUnits;
    initialValues?: Partial<CapacityValues>;
    confirmedDecimals?: Partial<Record<keyof CapacityValues, string>>;
    dotIssues?: Partial<Record<keyof CapacityValues, ThousandsDotIssue>>;
    onChange: (field: keyof CapacityValues, value: string) => void;
    onConfirmDecimal?: (field: keyof CapacityValues, typed: string) => void;
    exportFirst?: boolean;
    exportLimitReadOnly?: string;
    requirePositiveExportLimit?: boolean;
    exportLimitUnknown?: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const panels = decimalValue(values.dc_capacity_mw);
    const limit = decimalValue(values.export_limit_mw);
    const dcDotPending = ambiguousThousandsDot(
        values.dc_capacity_mw,
        units.scale,
        initialValues?.dc_capacity_mw,
        confirmedDecimals?.dc_capacity_mw,
        locale,
    );
    const exportDotPending = ambiguousThousandsDot(
        values.export_limit_mw,
        units.scale,
        initialValues?.export_limit_mw,
        confirmedDecimals?.export_limit_mw,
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
    const exportWarningHint =
        limitAboveHint ??
        (exportLimitUnknown ? t("exportLimitUnknownHint") : undefined);
    const fields = exportFirst
        ? (["export_limit_mw", "dc_capacity_mw"] as const)
        : (["dc_capacity_mw", "export_limit_mw"] as const);
    return fields.map((field) => {
        const isDc = field === "dc_capacity_mw";
        const unit = isDc ? units.dc_power : units.power;
        const dotIssue = dotIssues?.[field];
        const equivalent = isDc ? dcEquivalent : exportEquivalent;
        if (field === "export_limit_mw" && exportLimitReadOnly !== undefined) {
            return (
                <div key={field} className="field">
                    <span className="field-label">
                        {t("exportLimitLabel", { unit })}
                    </span>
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
                <div key={field}>
                    <PositiveExportLimitField
                        value={values.export_limit_mw}
                        unit={unit}
                        hint={exportWarningHint ?? equivalent}
                        warningHint={
                            exportWarningHint !== undefined &&
                            (!exportLimitUnknown || limit !== undefined)
                        }
                        allowEmpty={exportLimitUnknown}
                        onChange={(value) => onChange(field, value)}
                    />
                    {exportWarningHint && equivalent && (
                        <p className="field-hint">{equivalent}</p>
                    )}
                    {dotIssue && onConfirmDecimal && (
                        <ThousandsDotWarning
                            issue={dotIssue}
                            unit={unit}
                            onUseWhole={(whole) => onChange(field, whole)}
                            onConfirm={(typed) =>
                                onConfirmDecimal(field, typed)
                            }
                        />
                    )}
                </div>
            );
        }
        const warning =
            field === "export_limit_mw" ? limitAboveHint : undefined;
        return (
            <div key={field}>
                <Field
                    name={field}
                    label={t(isDc ? "dcCapacityLabel" : "exportLimitLabel", {
                        unit,
                    })}
                    inputMode="decimal"
                    value={values[field]}
                    hint={warning ?? equivalent}
                    warningHint={warning !== undefined}
                    onChange={(event) =>
                        onChange(field, event.currentTarget.value)
                    }
                />
                {warning && equivalent && (
                    <p className="field-hint">{equivalent}</p>
                )}
                {dotIssue && onConfirmDecimal && (
                    <ThousandsDotWarning
                        issue={dotIssue}
                        unit={unit}
                        onUseWhole={(whole) => onChange(field, whole)}
                        onConfirm={(typed) => onConfirmDecimal(field, typed)}
                    />
                )}
            </div>
        );
    });
}
