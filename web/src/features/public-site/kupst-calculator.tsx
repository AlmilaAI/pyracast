"use client";

import { useId, useState, useSyncExternalStore, type ReactNode } from "react";
import { money, withFigures } from "./figures";
import {
    exampleHour,
    kupstOfHour,
    kupstRules,
    plantKinds,
    type Hour,
    type KupstRules,
    type PlantKind,
} from "./kupst";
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
    const input = (value: number) => String(value).replace(".", ",");
    return {
        planMwh: input(hour.planMwh),
        producedMwh: input(hour.producedMwh),
        dayAheadPrice: input(hour.dayAheadPrice),
        systemMarginalPrice: input(hour.systemMarginalPrice),
    };
}

function Labelled({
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

function Total({ label, amount }: { label: string; amount: number }) {
    return (
        <p className={styles.total}>
            <span>{label}</span>
            <output>{money(amount)}</output>
        </p>
    );
}

function OneHour({
    kind,
    rules,
    initial,
    readOnly = false,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
    initial?: Hour;
    readOnly?: boolean;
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
                    readOnly={readOnly}
                    value={typed[name]}
                    onFocus={(event) => event.target.select()}
                    onChange={(event) =>
                        setTyped({ ...typed, [name]: event.target.value })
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
                <>
                    <Total label={copy.result} amount={charge.amount} />
                    {initial ? (
                        <details>
                            <summary>Hesap adımları</summary>
                            <KupstSteps charge={charge} rules={rules} />
                        </details>
                    ) : (
                        <KupstSteps charge={charge} rules={rules} />
                    )}
                </>
            )}
        </>
    );
}

export type KupstInputs = {
    kind: "kupst";
    plant: PlantKind;
    plan: number;
    actual: number;
    ptf: number;
    smf: number;
};

const subscribe = () => () => {};

export function KupstBlock({
    inputs,
    folded,
    day,
    title,
}: {
    inputs: KupstInputs;
    folded?: boolean;
    day: string;
    title: string;
}) {
    const { plant, plan, actual, ptf, smf } = inputs;
    const enabled = useSyncExternalStore(
        subscribe,
        () => true,
        () => false,
    );
    const [manyFaults, setManyFaults] = useState(false);
    const rules = kupstRules(plant, manyFaults, day);
    return (
        <form
            className={styles.embedded}
            aria-label={title}
            onSubmit={(event) => event.preventDefault()}
        >
            {!folded && <h2>{title}</h2>}
            <p>{copy.kinds[plant].name}</p>
            {!enabled && (
                <p>
                    Örnek hesap. Değerleri değiştirmek için JavaScript gerekir.
                </p>
            )}
            {plant === "licensed" && (
                <label>
                    <input
                        type="checkbox"
                        disabled={!enabled}
                        checked={manyFaults}
                        onChange={(event) =>
                            setManyFaults(event.target.checked)
                        }
                    />
                    {withFigures(copy.manyFaults, day)}
                </label>
            )}
            {plant !== "licensed" && <p>{copy.kinds[plant].note}</p>}
            {rules ? (
                <OneHour
                    kind={plant}
                    rules={rules}
                    readOnly={!enabled}
                    initial={{
                        planMwh: plan,
                        producedMwh: actual,
                        dayAheadPrice: ptf,
                        systemMarginalPrice: smf,
                    }}
                />
            ) : (
                <p>{withFigures(copy.noRule, day)}</p>
            )}
        </form>
    );
}

function WholeDay({
    kind,
    rules,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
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
                        onChange={(event) => setTyped(event.target.value)}
                    />
                )}
            </Labelled>
            {rules && charges && (
                <>
                    <Total
                        label={copy.dayResult}
                        amount={charges.reduce(
                            (total, { amount }) => total + amount,
                            0,
                        )}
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

export function KupstCalculator({ today }: { today: string }) {
    const [kind, setKind] = useState<PlantKind>("licensed");
    const [manyFaults, setManyFaults] = useState(false);
    const [day, setDay] = useState(today);
    const [span, setSpan] = useState<"hour" | "day">("hour");
    const spanName = useId();
    const rules = kupstRules(kind, manyFaults, day);
    const Span = span === "hour" ? OneHour : WholeDay;
    return (
        <form
            className={styles.calculator}
            aria-label={copy.form}
            onSubmit={(event) => event.preventDefault()}
        >
            <Labelled label={copy.kind} hint={copy.kinds[kind].note}>
                {(control) => (
                    <select
                        {...control}
                        value={kind}
                        onChange={(event) =>
                            setKind(event.target.value as PlantKind)
                        }
                    >
                        {plantKinds.map((value) => (
                            <option key={value} value={value}>
                                {copy.kinds[value].name}
                            </option>
                        ))}
                    </select>
                )}
            </Labelled>
            {kind === "licensed" && (
                <label className="check-field">
                    <input
                        type="checkbox"
                        checked={manyFaults}
                        onChange={(event) =>
                            setManyFaults(event.target.checked)
                        }
                    />
                    {withFigures(copy.manyFaults, day)}
                </label>
            )}
            <Labelled
                label={copy.day}
                problem={rules ? undefined : withFigures(copy.noRule, today)}
            >
                {(control) => (
                    <input
                        {...control}
                        type="date"
                        value={day}
                        onChange={(event) => setDay(event.target.value)}
                    />
                )}
            </Labelled>
            <fieldset className={styles.span}>
                <legend>{copy.span}</legend>
                {(["hour", "day"] as const).map((value) => (
                    <label key={value}>
                        <input
                            type="radio"
                            name={spanName}
                            checked={span === value}
                            onChange={() => setSpan(value)}
                        />
                        {value === "hour" ? copy.oneHour : copy.wholeDay}
                    </label>
                ))}
            </fieldset>
            <Span kind={kind} rules={rules} />
        </form>
    );
}
