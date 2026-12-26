"use client";

import { useId, useState, useSyncExternalStore } from "react";
import type { KupstInputs } from "@/lib/content/blocks";
import { withFigures } from "@/lib/content/figures";
import type { ActiveRuleReview } from "@/lib/content/impact";
import {
    exampleHour,
    kupstRules,
    plantKinds,
    type Hour,
    type PlantKind,
} from "@/lib/kupst";
import type { RuleData } from "@/lib/market-rules";
import { QuarantineBanner } from "./checked-on";
import copy from "./kupst-calculator.tr.json";
import { Labelled, OneHour, StaticHour, WholeDay } from "./kupst-hour";
import styles from "./market-page.module.css";

const subscribe = () => () => {};
const useClientEnabled = () =>
    useSyncExternalStore(
        subscribe,
        () => true,
        () => false,
    );

export function KupstBlock({
    inputs,
    ruleData,
    folded,
    day,
    title,
    reviews = [],
}: {
    inputs: KupstInputs;
    ruleData: RuleData;
    folded?: boolean;
    day: string;
    title: string;
    reviews?: readonly ActiveRuleReview[];
}) {
    const { plant, plan, actual, ptf, smf } = inputs;
    const enabled = useClientEnabled();
    const [manyFaults, setManyFaults] = useState(false);
    const rules = kupstRules(ruleData.rules, plant, manyFaults, day);
    const hour: Hour = {
        planMwh: plan,
        producedMwh: actual,
        dayAheadPrice: ptf,
        systemMarginalPrice: smf,
    };
    const manyFaultsText = withFigures(copy.manyFaults, ruleData, day);
    const body = (
        <>
            {!folded && <h2>{title}</h2>}
            <QuarantineBanner reviews={reviews} compact />
            <p>{copy.kinds[plant].name}</p>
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
            {plant === "licensed" && (
                <div className={styles.faultSlot}>
                    <span className={styles.hiddenFault} aria-hidden="true">
                        {manyFaultsText}
                    </span>
                    {enabled ? (
                        <label className={styles.faultCheck}>
                            <input
                                type="checkbox"
                                checked={manyFaults}
                                onChange={(e) =>
                                    setManyFaults(e.target.checked)
                                }
                            />
                            {manyFaultsText}
                        </label>
                    ) : (
                        <p className={styles.faultText}>
                            {withFigures(copy.belowFaults, ruleData, day)}
                        </p>
                    )}
                </div>
            )}
            {plant !== "licensed" && <p>{copy.kinds[plant].note}</p>}
            {rules ? (
                enabled ? (
                    <OneHour
                        kind={plant}
                        rules={rules}
                        initial={hour}
                        reviews={reviews}
                    />
                ) : (
                    <StaticHour
                        kind={plant}
                        rules={rules}
                        hour={hour}
                        foldedSteps
                        reviews={reviews}
                    />
                )
            ) : (
                <p>{withFigures(copy.noRule, ruleData, day)}</p>
            )}
        </>
    );
    return enabled ? (
        <form
            className={styles.embedded}
            aria-label={title}
            onSubmit={(e) => e.preventDefault()}
        >
            {body}
        </form>
    ) : (
        <div className={styles.embedded} role="region" aria-label={title}>
            {body}
        </div>
    );
}

export function KupstCalculator({
    today,
    ruleData,
    reviews = [],
}: {
    today: string;
    ruleData: RuleData;
    reviews?: readonly ActiveRuleReview[];
}) {
    const enabled = useClientEnabled();
    const [kind, setKind] = useState<PlantKind>("licensed");
    const [manyFaults, setManyFaults] = useState(false);
    const [day, setDay] = useState(today);
    const [span, setSpan] = useState<"hour" | "day">("hour");
    const spanName = useId();
    const rules = kupstRules(ruleData.rules, kind, manyFaults, day);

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
                        reviews={reviews}
                    />
                ) : (
                    <p>{withFigures(copy.noRule, ruleData, today)}</p>
                )}
            </section>
        );
    }

    const Span = span === "hour" ? OneHour : WholeDay;
    return (
        <form
            className={styles.calculator}
            aria-label={copy.form}
            onSubmit={(e) => e.preventDefault()}
        >
            <Labelled label={copy.kind} hint={copy.kinds[kind].note}>
                {(control) => (
                    <select
                        {...control}
                        value={kind}
                        onChange={(e) => setKind(e.target.value as PlantKind)}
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
                        onChange={(e) => setManyFaults(e.target.checked)}
                    />
                    {withFigures(
                        copy.manyFaults,
                        ruleData,
                        rules ? day : today,
                    )}
                </label>
            )}
            <Labelled
                label={copy.day}
                problem={
                    rules
                        ? undefined
                        : withFigures(copy.noRule, ruleData, today)
                }
            >
                {(control) => (
                    <input
                        {...control}
                        type="date"
                        value={day}
                        onChange={(e) => setDay(e.target.value)}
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
            <Span kind={kind} rules={rules} reviews={reviews} />
        </form>
    );
}
