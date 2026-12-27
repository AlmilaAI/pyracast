"use client";

import styles from "./instrument.module.css";

export function CaseChips<T extends string | number>({
    label,
    cases,
    selected,
    onSelect,
    className = styles.chips,
}: {
    label: string;
    cases: readonly { id: T; label: string }[];
    selected: T | null;
    onSelect: (id: T) => void;
    className?: string;
}) {
    return (
        <div
            role="group"
            aria-label={label}
            className={`${styles.controls} ${className}`}
        >
            {cases.map(({ id, label }) => (
                <button
                    key={id}
                    type="button"
                    aria-pressed={id === selected}
                    onClick={() => onSelect(id)}
                >
                    {label}
                </button>
            ))}
        </div>
    );
}
