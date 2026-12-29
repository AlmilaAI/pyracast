"use client";

import { useId, useSyncExternalStore, type ReactNode } from "react";
import type { MarketRule } from "@/lib/market-rules";
import styles from "./market-page.module.css";
import { RuleSource } from "./rule-source";

const subscribe = () => () => {};

export const useClientEnabled = () =>
    useSyncExternalStore(
        subscribe,
        () => true,
        () => false,
    );

export function Labelled({
    label,
    hint,
    problem,
    children,
}: {
    label: string;
    hint?: string;
    problem?: string;
    children: (control: {
        id: string;
        "aria-describedby": string | undefined;
        "aria-invalid": boolean;
    }) => ReactNode;
}) {
    const id = useId();
    const note = problem ?? hint;
    return (
        <div className={`field ${styles.field}`}>
            <label htmlFor={id}>{label}</label>
            {children({
                id,
                "aria-describedby": note ? `${id}-note` : undefined,
                "aria-invalid": Boolean(problem),
            })}
            {note && (
                <span
                    id={`${id}-note`}
                    className={problem ? "field-error" : "field-hint"}
                >
                    {note}
                </span>
            )}
        </div>
    );
}

export function NumberField({
    label,
    name,
    value,
    problem,
    inputMode = "decimal",
    onChange,
}: {
    label: string;
    name?: string;
    value: string;
    problem?: string;
    inputMode?: "decimal" | "text";
    onChange: (value: string) => void;
}) {
    return (
        <Labelled label={label} problem={problem}>
            {(control) => (
                <input
                    {...control}
                    name={name ?? control.id}
                    type="text"
                    inputMode={inputMode}
                    autoComplete="off"
                    value={value}
                    onFocus={(e) => e.target.select()}
                    onChange={(e) => onChange(e.target.value)}
                />
            )}
        </Labelled>
    );
}

export function StaticFields({
    items,
}: {
    items: readonly (readonly [string, string])[];
}) {
    return (
        <dl className={styles.pair}>
            {items.map(([label, value]) => (
                <div key={label} className={styles.staticField}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                </div>
            ))}
        </dl>
    );
}

export function Step({
    name,
    formula,
    result,
    rule,
    extraRule,
}: {
    name: string;
    formula: ReactNode;
    result?: string;
    rule?: MarketRule;
    extraRule?: MarketRule;
}) {
    return (
        <li>
            <span className={styles.stepName}>{name}</span>
            <span>
                {formula}
                {result !== undefined && (
                    <>
                        {" = "}
                        <strong>{result}</strong>
                    </>
                )}
            </span>
            {rule && <RuleSource rule={rule} />}
            {extraRule && <RuleSource rule={extraRule} />}
        </li>
    );
}

export function StepList({ children }: { children: ReactNode }) {
    return <ol className={styles.steps}>{children}</ol>;
}

export function EmbeddedFrame({
    enabled,
    title,
    children,
}: {
    enabled: boolean;
    title: string;
    children: ReactNode;
}) {
    return enabled ? (
        <form
            className={styles.embedded}
            aria-label={title}
            onSubmit={(e) => e.preventDefault()}
        >
            {children}
        </form>
    ) : (
        <div className={styles.embedded} role="region" aria-label={title}>
            {children}
        </div>
    );
}

export function StatusNotice({
    enabled,
    staticText,
    interactiveText,
}: {
    enabled: boolean;
    staticText: string;
    interactiveText: string;
}) {
    return (
        <p className={styles.status}>
            <span
                className={enabled ? styles.hiddenSlot : undefined}
                aria-hidden={enabled || undefined}
            >
                {staticText}
            </span>
            <span
                className={!enabled ? styles.hiddenSlot : undefined}
                aria-hidden={!enabled || undefined}
            >
                {interactiveText}
            </span>
        </p>
    );
}
