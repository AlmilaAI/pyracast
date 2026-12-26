"use client";
import { useTranslations } from "next-intl";
import { useId, type ReactNode } from "react";
import type { PowerUnit } from "./registration-draft";

export function PowerUnitSwitch({
    unit,
    onChange,
}: {
    unit: PowerUnit;
    onChange: (next: PowerUnit) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <fieldset className="power-unit-switch">
            <legend>{t("powerUnitLegend")}</legend>
            <div className="power-unit-options">
                {(
                    [
                        ["kW", "kW / kWp"],
                        ["MW", "MW / MWp"],
                    ] as const
                ).map(([value, label]) => (
                    <label
                        key={value}
                        className={
                            unit === value
                                ? "power-unit-option power-unit-option-selected"
                                : "power-unit-option"
                        }
                    >
                        <input
                            type="radio"
                            name="power_unit"
                            value={value}
                            checked={unit === value}
                            onChange={() => onChange(value)}
                        />
                        <span>{label}</span>
                    </label>
                ))}
            </div>
        </fieldset>
    );
}

export function NumberWithUnit({
    name,
    label,
    unit,
    value,
    onChange,
    equivalent,
    hint,
    warning,
    error,
    readings,
}: {
    name: string;
    label: string;
    unit: string;
    value: string;
    onChange: (next: string) => void;
    equivalent?: string;
    hint?: string;
    warning?: string;
    error?: string;
    readings?: ReactNode;
}) {
    const id = useId();
    const describedBy =
        [
            equivalent && `${id}-equivalent`,
            hint && `${id}-hint`,
            warning && `${id}-warning`,
            error && `${id}-error`,
        ]
            .filter(Boolean)
            .join(" ") || undefined;
    return (
        <div className="field">
            <label className="field-label" htmlFor={id}>
                {label}
            </label>
            <div className="input-with-unit">
                <input
                    id={id}
                    name={name}
                    type="text"
                    inputMode="decimal"
                    autoComplete="off"
                    value={value}
                    aria-invalid={error ? true : undefined}
                    aria-describedby={describedBy}
                    onChange={(event) => onChange(event.currentTarget.value)}
                />
                <span className="input-unit" aria-hidden="true">
                    {unit}
                </span>
            </div>
            {equivalent && (
                <span
                    className="field-hint field-equivalent"
                    id={`${id}-equivalent`}
                >
                    {equivalent}
                </span>
            )}
            {hint && (
                <span className="field-hint" id={`${id}-hint`}>
                    {hint}
                </span>
            )}
            {warning && (
                <span className="field-hint field-warning" id={`${id}-warning`}>
                    {warning}
                </span>
            )}
            {error &&
                (readings ? (
                    <div id={`${id}-error`}>{readings}</div>
                ) : (
                    <span
                        className="field-error"
                        id={`${id}-error`}
                        role="alert"
                    >
                        {error}
                    </span>
                ))}
        </div>
    );
}

export function PowerAnswer({
    legend,
    unit,
    mode,
    text,
    onModeChange,
    onTextChange,
    equivalent,
    warning,
    error,
    readings,
    notSureNotice,
}: {
    legend: string;
    unit: PowerUnit;
    mode: "enter" | "not_sure" | "";
    text: string;
    onModeChange: (next: "enter" | "not_sure") => void;
    onTextChange: (next: string) => void;
    equivalent?: string;
    warning?: string;
    error?: string;
    readings?: ReactNode;
    notSureNotice?: ReactNode;
}) {
    const t = useTranslations("PlantOnboarding");
    const id = useId();
    const enterLabel = t("enterPowerInUnit", { unit });
    const fieldsetDescribedBy =
        [warning && `${id}-warning`, error && `${id}-error`]
            .filter(Boolean)
            .join(" ") || undefined;
    const inputDescribedBy =
        [
            equivalent && `${id}-equivalent`,
            warning && `${id}-warning`,
            error && `${id}-error`,
        ]
            .filter(Boolean)
            .join(" ") || undefined;
    return (
        <fieldset
            className="choice-cards"
            aria-describedby={fieldsetDescribedBy}
        >
            <legend>{legend}</legend>
            <div className="choice-cards-grid">
                <label
                    htmlFor={`${id}-enter`}
                    className={
                        mode === "enter"
                            ? "choice-card choice-card-selected"
                            : "choice-card"
                    }
                >
                    <input
                        id={`${id}-enter`}
                        type="radio"
                        name="permitted_power_mode"
                        value="enter"
                        checked={mode === "enter"}
                        onChange={() => onModeChange("enter")}
                    />
                    <span className="choice-card-title">{enterLabel}</span>
                </label>
                {mode === "enter" && (
                    <div className="field power-answer-input">
                        <div className="input-with-unit">
                            <input
                                id={`${id}-value`}
                                name="permitted_power_text"
                                type="text"
                                inputMode="decimal"
                                autoComplete="off"
                                aria-label={`${legend} (${unit})`}
                                value={text}
                                aria-invalid={error ? true : undefined}
                                aria-describedby={inputDescribedBy}
                                onChange={(event) =>
                                    onTextChange(event.currentTarget.value)
                                }
                            />
                            <span className="input-unit" aria-hidden="true">
                                {unit}
                            </span>
                        </div>
                        {equivalent && (
                            <span
                                className="field-hint field-equivalent"
                                id={`${id}-equivalent`}
                            >
                                {equivalent}
                            </span>
                        )}
                        {warning && (
                            <span
                                className="field-hint field-warning"
                                id={`${id}-warning`}
                            >
                                {warning}
                            </span>
                        )}
                        {error &&
                            (readings ? (
                                <div id={`${id}-error`}>{readings}</div>
                            ) : (
                                <span
                                    className="field-error"
                                    id={`${id}-error`}
                                    role="alert"
                                >
                                    {error}
                                </span>
                            ))}
                    </div>
                )}
                <label
                    htmlFor={`${id}-not-sure`}
                    className={
                        mode === "not_sure"
                            ? "choice-card choice-card-selected"
                            : "choice-card"
                    }
                >
                    <input
                        id={`${id}-not-sure`}
                        type="radio"
                        name="permitted_power_mode"
                        value="not_sure"
                        checked={mode === "not_sure"}
                        onChange={() => onModeChange("not_sure")}
                    />
                    <span className="choice-card-title">{t("notSure")}</span>
                </label>
                {mode === "not_sure" && notSureNotice}
            </div>
            {mode !== "enter" && error && (
                <span className="field-error" id={`${id}-error`} role="alert">
                    {error}
                </span>
            )}
        </fieldset>
    );
}
