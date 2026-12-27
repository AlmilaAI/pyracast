"use client";

import { useId } from "react";
import { useClientEnabled } from "@/features/public-site/calculator-parts";
import styles from "./instrument.module.css";

export function InlineNumber({
    label,
    value,
    problem,
    onChange,
    onSettle,
}: {
    label: string;
    value: string;
    problem?: string;
    onChange: (value: string) => void;
    onSettle: () => void;
}) {
    const id = useId();
    return (
        <>
            <input
                className={styles.inlineField}
                type="text"
                inputMode="decimal"
                autoComplete="off"
                aria-label={label}
                aria-invalid={!!problem}
                aria-describedby={problem && id}
                readOnly={!useClientEnabled()}
                value={value}
                onFocus={(event) => event.target.select()}
                onChange={(event) => onChange(event.target.value)}
                onBlur={onSettle}
            />
            {problem && (
                <small id={id} className={styles.inlineProblem}>
                    {problem}
                </small>
            )}
        </>
    );
}
