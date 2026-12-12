"use client";
import { useId } from "react";

export type ChoiceCardOption<T extends string> = {
    value: T;
    label: string;
    description?: string;
};

export function ChoiceCards<T extends string>({
    name,
    legend,
    hint,
    options,
    value,
    onChange,
    error,
    columns = 1,
    hideLegend = false,
}: {
    name: string;
    legend: string;
    hint?: string;
    options: readonly ChoiceCardOption<T>[];
    value: T | "";
    onChange: (next: T) => void;
    error?: string;
    columns?: 1 | 2;
    hideLegend?: boolean;
}) {
    const id = useId();
    const describedBy =
        [hint && `${id}-hint`, error && `${id}-error`]
            .filter(Boolean)
            .join(" ") || undefined;
    return (
        <fieldset className="choice-cards" aria-describedby={describedBy}>
            <legend className={hideLegend ? "sr-only" : undefined}>
                {legend}
            </legend>
            {hint && (
                <p className="field-hint" id={`${id}-hint`}>
                    {hint}
                </p>
            )}
            <div
                className={
                    columns === 2
                        ? "choice-cards-grid direction-grid"
                        : "choice-cards-grid"
                }
            >
                {options.map((option) => {
                    const checked = value === option.value;
                    return (
                        <label
                            key={option.value}
                            className={
                                checked
                                    ? "choice-card choice-card-selected"
                                    : "choice-card"
                            }
                        >
                            <input
                                type="radio"
                                name={name}
                                value={option.value}
                                checked={checked}
                                aria-describedby={
                                    error ? `${id}-error` : describedBy
                                }
                                onChange={() => onChange(option.value)}
                            />
                            <span className="choice-card-text">
                                <span className="choice-card-title">
                                    {option.label}
                                </span>
                                {option.description && (
                                    <span className="choice-card-help">
                                        {option.description}
                                    </span>
                                )}
                            </span>
                        </label>
                    );
                })}
            </div>
            {error && (
                <span className="field-error" id={`${id}-error`} role="alert">
                    {error}
                </span>
            )}
        </fieldset>
    );
}
