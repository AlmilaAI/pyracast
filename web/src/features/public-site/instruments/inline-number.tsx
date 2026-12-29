"use client";

import { useId } from "react";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import styles from "./instrument.module.css";

export function InlineNumber({
    label,
    name,
    value,
    problem,
    onChange,
    onSettle,
}: {
    label: string;
    name?: string;
    value: string;
    problem?: string;
    onChange: (value: string) => void;
    onSettle: () => void;
}) {
    const id = useId();
    const errorId = `${id}-problem`;
    return (
        <>
            <input
                id={id}
                name={name}
                className={styles.inlineField}
                type="text"
                inputMode="decimal"
                autoComplete="off"
                aria-label={label}
                aria-invalid={!!problem}
                aria-describedby={problem ? errorId : undefined}
                readOnly={!useClientEnabled()}
                value={value}
                onFocus={(event) => event.target.select()}
                onChange={(event) => onChange(event.target.value)}
                onBlur={onSettle}
            />
            {problem && (
                <small id={errorId} className={styles.inlineProblem}>
                    {problem}
                </small>
            )}
        </>
    );
}
