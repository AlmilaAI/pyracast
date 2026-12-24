"use client";
import { useId } from "react";
import { useFieldError } from "./form";

export function RadioGroup<T extends string>({
    name,
    legend,
    value,
    options,
    hint,
    required = false,
    onChange,
}: {
    name: string;
    legend: string;
    value: T | "";
    options: readonly (readonly [T, string])[];
    hint?: string;
    required?: boolean;
    onChange: (next: T) => void;
}) {
    const id = useId();
    const error = useFieldError(name);
    const errorId = error ? `${id}-error` : undefined;
    const hintId = hint && `${id}-hint`;
    return (
        <fieldset
            className="mounting-field"
            aria-describedby={
                [hintId, errorId].filter(Boolean).join(" ") || undefined
            }
        >
            <legend>{legend}</legend>
            <div className="mounting-options">
                {options.map(([val, text]) => (
                    <label key={val || "unset"} className="check-field">
                        <input
                            type="radio"
                            name={name}
                            value={val}
                            checked={value === val}
                            required={required}
                            aria-describedby={errorId}
                            onChange={() => onChange(val)}
                        />
                        {text}
                    </label>
                ))}
            </div>
            {hint && (
                <p className="field-hint" id={hintId}>
                    {hint}
                </p>
            )}
            {error && (
                <span className="field-error" id={errorId}>
                    {error}
                </span>
            )}
        </fieldset>
    );
}
