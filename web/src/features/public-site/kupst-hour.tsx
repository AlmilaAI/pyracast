"use client";

import { useId, useState, type ReactNode } from "react";
import { money } from "@/lib/content/figures";
import type { ActiveRuleReview } from "@/lib/content/impact";
import {
    exampleHour,
    kupstOfHour,
    type Charge,
    type Hour,
    type KupstRules,
    type PlantKind,
} from "@/lib/kupst";
import { QuarantineBanner } from "./checked-on";
import copy from "./kupst-calculator.tr.json";
import {
    countsConsumption,
    hourName,
    readDay,
    readHour,
    type HourField,
    type HourText,
} from "./kupst-input";
import { KupstSteps } from "./kupst-steps";
import styles from "./market-page.module.css";

function initialFields(hour: Hour): HourText {
    const input = (v: number) => String(v).replace(".", ",");
    return {
        planMwh: input(hour.planMwh),
        producedMwh: input(hour.producedMwh),
        dayAheadPrice: input(hour.dayAheadPrice),
        systemMarginalPrice: input(hour.systemMarginalPrice),
    };
}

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

function Total({
    label,
    plantName,
    amount,
    reviews,
}: {
    label: string;
    plantName: string;
    amount: number;
    reviews?: readonly ActiveRuleReview[];
}) {
    return (
        <>
            <p className={styles.total}>
                <span>{label}</span>
                <output aria-label={`${plantName} ${label}`}>
                    {money(amount)}
                </output>
            </p>
            {reviews && <QuarantineBanner reviews={reviews} compact />}
        </>
    );
}

function HourResult({
    plantName,
    charge,
    rules,
    foldedSteps,
    reviews,
}: {
    plantName: string;
    charge: Charge;
    rules: KupstRules;
    foldedSteps: boolean;
    reviews?: readonly ActiveRuleReview[];
}) {
    return (
        <>
            <Total
                label={copy.result}
                plantName={plantName}
                amount={charge.amount}
                reviews={reviews}
            />
            {foldedSteps ? (
                <details>
                    <summary
                        aria-label={`${plantName} ${copy.stepsHeading.toLocaleLowerCase("tr-TR")}`}
                    >
                        {copy.stepsHeading}
                    </summary>
                    <KupstSteps charge={charge} rules={rules} />
                </details>
            ) : (
                <KupstSteps charge={charge} rules={rules} />
            )}
        </>
    );
}

export function StaticHour({
    kind,
    rules,
    hour,
    foldedSteps,
    reviews,
}: {
    kind: PlantKind;
    rules: KupstRules;
    hour: Hour;
    foldedSteps: boolean;
    reviews?: readonly ActiveRuleReview[];
}) {
    const fields = initialFields(hour);
    const items: [string, string][] = [
        [copy.fields.planMwh, fields.planMwh],
        [
            countsConsumption(kind)
                ? copy.fields.netMwh
                : copy.fields.producedMwh,
            fields.producedMwh,
        ],
        [copy.fields.dayAheadPrice, fields.dayAheadPrice],
        [copy.fields.systemMarginalPrice, fields.systemMarginalPrice],
    ];
    return (
        <>
            <dl className={styles.pair}>
                {items.map(([label, value]) => (
                    <div key={label} className={styles.staticField}>
                        <dt>{label}</dt>
                        <dd>{value}</dd>
                    </div>
                ))}
            </dl>
            <HourResult
                plantName={copy.kinds[kind].name}
                charge={kupstOfHour(hour, rules)}
                rules={rules}
                foldedSteps={foldedSteps}
                reviews={reviews}
            />
        </>
    );
}

export function OneHour({
    kind,
    rules,
    initial,
    reviews,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
    initial?: Hour;
    reviews?: readonly ActiveRuleReview[];
}) {
    const [typed, setTyped] = useState(() =>
        initialFields(initial ?? exampleHour),
    );
    const read = readHour(typed, kind);
    const problems = "problems" in read ? read.problems : {};
    const field = (name: HourField, label: string) => (
        <Labelled
            label={label}
            problem={problems[name] && copy.problems[problems[name]]}
        >
            {(control) => (
                <input
                    {...control}
                    type="text"
                    inputMode={
                        name === "producedMwh" && countsConsumption(kind)
                            ? "text"
                            : "decimal"
                    }
                    autoComplete="off"
                    value={typed[name]}
                    onFocus={(e) => e.target.select()}
                    onChange={(e) =>
                        setTyped({ ...typed, [name]: e.target.value })
                    }
                />
            )}
        </Labelled>
    );
    const charge = rules && "hour" in read && kupstOfHour(read.hour, rules);
    return (
        <>
            <div className={styles.pair}>
                {field("planMwh", copy.fields.planMwh)}
                {field(
                    "producedMwh",
                    countsConsumption(kind)
                        ? copy.fields.netMwh
                        : copy.fields.producedMwh,
                )}
                {field("dayAheadPrice", copy.fields.dayAheadPrice)}
                {field("systemMarginalPrice", copy.fields.systemMarginalPrice)}
            </div>
            {!initial && <p className={styles.hint}>{copy.planHint}</p>}
            {rules && charge && (
                <HourResult
                    plantName={copy.kinds[kind].name}
                    charge={charge}
                    rules={rules}
                    foldedSteps={Boolean(initial)}
                    reviews={reviews}
                />
            )}
        </>
    );
}

export function WholeDay({
    kind,
    rules,
    reviews,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
    reviews?: readonly ActiveRuleReview[];
}) {
    const [typed, setTyped] = useState("");
    const read = typed.trim() ? readDay(typed, kind) : undefined;
    const problem =
        read && "problem" in read
            ? [read.row && `${read.row}. satır:`, copy.problems[read.problem]]
                  .filter(Boolean)
                  .join(" ")
            : undefined;
    const charges =
        rules && read && "hours" in read
            ? read.hours.map((hour) => kupstOfHour(hour, rules))
            : undefined;
    const totalLabel =
        charges && charges.length === 24
            ? copy.dayResult
            : charges
              ? `${copy.partialDayResult} (${charges.length} ${copy.hoursUnit})`
              : copy.dayResult;
    return (
        <>
            <Labelled
                label={copy.paste}
                hint={`${copy.pasteHint} ${copy.planHint}`}
                problem={problem}
            >
                {(control) => (
                    <textarea
                        {...control}
                        rows={8}
                        value={typed}
                        onChange={(e) => setTyped(e.target.value)}
                    />
                )}
            </Labelled>
            {rules && charges && (
                <>
                    <Total
                        label={totalLabel}
                        plantName={copy.kinds[kind].name}
                        amount={charges.reduce(
                            (sum, { amount }) => sum + amount,
                            0,
                        )}
                        reviews={reviews}
                    />
                    {charges.map((charge, index) => (
                        <details key={index} className={styles.hour}>
                            <summary className={styles.hourName}>
                                <span>{hourName(index, charges.length)}</span>
                                <strong>{money(charge.amount)}</strong>
                            </summary>
                            <KupstSteps charge={charge} rules={rules} />
                        </details>
                    ))}
                </>
            )}
        </>
    );
}
