"use client";

import styles from "./instrument.module.css";

export function DragRange({
    label,
    min,
    max,
    step = 1,
    value,
    valueText,
    onChange,
    className,
}: {
    label: string;
    min: number;
    max: number;
    step?: number;
    value: number;
    valueText?: string;
    onChange: (value: number) => void;
    className?: string;
}) {
    return (
        <input
            className={
                className ? `${styles.range} ${className}` : styles.range
            }
            type="range"
            aria-label={label}
            aria-valuetext={valueText}
            min={min}
            max={max}
            step={step}
            value={value}
            onChange={(event) => onChange(event.currentTarget.valueAsNumber)}
        />
    );
}
