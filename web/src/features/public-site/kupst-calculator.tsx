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

function Total({
    label,
    plantName,
    amount,
}: {
    label: string;
    plantName: string;
    amount: number;
}) {
    return (
        <p className={styles.total}>
            <span>{label}</span>
            <output aria-label={`${plantName} ${label}`}>
                {money(amount)}
            </output>
        </p>
    );
}

function StaticHour({
    kind,
    rules,
    hour,
    foldedSteps,
}: {
    kind: PlantKind;
    rules: KupstRules;
    hour: Hour;
    foldedSteps: boolean;
}) {
    const plantName = copy.kinds[kind].name;
    const fields = initialFields(hour);
    const charge = kupstOfHour(hour, rules);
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
            <Total
                label={copy.result}
                plantName={plantName}
                amount={charge.amount}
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

function OneHour({
    kind,
    rules,
    initial,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
    initial?: Hour;
}) {
    const plantName = copy.kinds[kind].name;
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
                    <Total
                        label={copy.result}
                        plantName={plantName}
                        amount={charge.amount}
                    />
                    {initial ? (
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
    const hour: Hour = {
        planMwh: plan,
        producedMwh: actual,
        dayAheadPrice: ptf,
        systemMarginalPrice: smf,
    };
    const manyFaultsText = withFigures(copy.manyFaults, day);
    const status = (
        <p className={styles.status}>
            <span
                className={enabled ? styles.hiddenSlot : undefined}
                aria-hidden={enabled || undefined}
            >
                {copy.exampleNotice}
            </span>
            <span
                className={!enabled ? styles.hiddenSlot : undefined}
                aria-hidden={!enabled || undefined}
            >
                {folded ? copy.compareNote : copy.interactiveNotice}
            </span>
        </p>
    );
    const faults = plant === "licensed" && (
        <div className={styles.faultSlot}>
            <span className={styles.hiddenFault} aria-hidden="true">
                {manyFaultsText}
            </span>
            {enabled ? (
                <label className={styles.faultCheck}>
                    <input
                        type="checkbox"
                        checked={manyFaults}
                        onChange={(event) =>
                            setManyFaults(event.target.checked)
                        }
                    />
                    {manyFaultsText}
                </label>
            ) : (
                <p className={styles.faultText}>
                    {withFigures(copy.belowFaults, day)}
                </p>
            )}
        </div>
    );
    const body = (
        <>
            {!folded && <h2>{title}</h2>}
            <p>{copy.kinds[plant].name}</p>
            {status}
            {faults}
            {plant !== "licensed" && <p>{copy.kinds[plant].note}</p>}
            {rules ? (
                enabled ? (
                    <OneHour kind={plant} rules={rules} initial={hour} />
                ) : (
                    <StaticHour
                        kind={plant}
                        rules={rules}
                        hour={hour}
                        foldedSteps
                    />
                )
            ) : (
                <p>{withFigures(copy.noRule, day)}</p>
            )}
        </>
    );
    return enabled ? (
        <form
            className={styles.embedded}
            aria-label={title}
            onSubmit={(event) => event.preventDefault()}
        >
            {body}
        </form>
    ) : (
        <div className={styles.embedded} role="region" aria-label={title}>
            {body}
        </div>
    );
}

function WholeDay({
    kind,
    rules,
}: {
    kind: PlantKind;
    rules: KupstRules | undefined;
}) {
    const plantName = copy.kinds[kind].name;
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
                        onChange={(event) => setTyped(event.target.value)}
                    />
                )}
            </Labelled>
            {rules && charges && (
                <>
                    <Total
                        label={totalLabel}
                        plantName={plantName}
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
    const enabled = useSyncExternalStore(
        subscribe,
        () => true,
        () => false,
    );
    const [kind, setKind] = useState<PlantKind>("licensed");
    const [manyFaults, setManyFaults] = useState(false);
    const [day, setDay] = useState(today);
    const [span, setSpan] = useState<"hour" | "day">("hour");
    const spanName = useId();
    const rules = kupstRules(kind, manyFaults, day);
    if (!enabled) {
        return (
            <section className={styles.calculator} aria-label={copy.form}>
                <p className={styles.exampleBanner}>{copy.exampleNotice}</p>
                <dl className={styles.pair}>
                    <div className={styles.staticField}>
                        <dt>{copy.kind}</dt>
                        <dd>{copy.kinds[kind].name}</dd>
                    </div>
                    <div className={styles.staticField}>
                        <dt>{copy.day}</dt>
                        <dd>{day}</dd>
                    </div>
                </dl>
                {rules ? (
                    <StaticHour
                        kind={kind}
                        rules={rules}
                        hour={exampleHour}
                        foldedSteps={false}
                    />
                ) : (
                    <p>{withFigures(copy.noRule, today)}</p>
                )}
            </section>
        );
    }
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
