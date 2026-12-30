"use client";
import { PriceSources } from "./price-sources";
import { priceMessage, priceIssue } from "@/lib/content/price-message";

import { useState } from "react";
import type { ImbalanceInputs } from "@/lib/content/blocks";
import { energy, money, withFigures } from "@/lib/content/figures";
import type { ActiveRuleReview } from "@/lib/content/impact";
import {
    imbalanceOfHour,
    imbalanceRules,
    systemDirections,
    type ImbalanceHour,
    type ImbalanceRules,
    type ImbalanceSettlement,
    type SystemDirection,
} from "@/lib/imbalance";
import type { RuleData } from "@/lib/market-rules";
import {
    EmbeddedFrame,
    Labelled,
    NumberField,
    StaticFields,
    StatusNotice,
    useClientEnabled,
} from "./calculator-parts";
import { QuarantineBanner } from "./checked-on";
import copy from "./imbalance-calculator.tr.json";
import {
    readImbalanceHour,
    type ImbalanceField,
    type ImbalanceText,
} from "./imbalance-input";
import { ImbalanceSteps } from "./imbalance-steps";
import styles from "./market-page.module.css";
import { formatInputNumber } from "./number-input";

function initialFields(hour: ImbalanceHour): ImbalanceText {
    return {
        soldMwh: formatInputNumber(hour.soldMwh),
        producedMwh: formatInputNumber(hour.producedMwh),
        dayAheadPrice: formatInputNumber(hour.dayAheadPrice),
        systemMarginalPrice: formatInputNumber(hour.systemMarginalPrice),
    };
}

function ImbalanceResult({
    settlement: s,
    rules,
    reviews,
}: {
    settlement: ImbalanceSettlement;
    rules: ImbalanceRules;
    reviews?: readonly ActiveRuleReview[];
}) {
    const netLabel = s.inGroup
        ? copy.output.netLossIndividual
        : copy.output.netLoss;
    const epiasLabel =
        s.epiasDirection === "takes"
            ? copy.output.epiasTakes
            : s.epiasDirection === "pays"
              ? copy.output.epiasPays
              : copy.output.epiasNone;
    const dayAheadLabel =
        s.billedMwh === 0
            ? copy.output.dayAheadNone
            : s.kind === "negative"
              ? copy.output.dayAheadEarned
              : copy.output.dayAheadMissed;

    return (
        <>
            <div className={styles.total}>
                <span>
                    {netLabel}
                    {s.open && " · kesinleşmedi"}
                </span>
                <output aria-label={netLabel}>{money(s.netLoss)}</output>
                <dl>
                    <div>
                        <dt>{epiasLabel}</dt>
                        <dd>{money(s.epiasAmount)}</dd>
                    </div>
                    <div>
                        <dt>{dayAheadLabel}</dt>
                        <dd>{money(s.dayAheadAmount)}</dd>
                    </div>
                    {s.inGroup && s.absImbalanceMwh > 0 && (
                        <div>
                            <dt>
                                {s.billedMwh === 0
                                    ? copy.output.groupInsideOnly
                                    : copy.output.groupSplit}
                            </dt>
                            <dd>
                                {s.billedMwh === 0
                                    ? `${energy(s.inGroupMwh)} ≤ ${energy(s.groupLimitMwh)}`
                                    : `${energy(s.inGroupMwh)} / ${energy(s.billedMwh)}`}
                            </dd>
                        </div>
                    )}
                </dl>
            </div>
            {reviews && <QuarantineBanner reviews={reviews} compact />}
            <details>
                <summary>{copy.stepsHeading}</summary>
                <ImbalanceSteps settlement={s} rules={rules} />
            </details>
        </>
    );
}

export function ImbalanceBlock({
    inputs,
    ruleData,
    folded,
    day: initialDay,
    title,
    reviews = [],
}: {
    inputs: ImbalanceInputs;
    ruleData: RuleData;
    folded?: boolean;
    day: string;
    title: string;
    reviews?: readonly ActiveRuleReview[];
}) {
    const enabled = useClientEnabled();
    const initialHour: ImbalanceHour = {
        soldMwh: inputs.sold,
        producedMwh: inputs.actual,
        dayAheadPrice: inputs.ptf,
        systemMarginalPrice: inputs.smf,
        direction: inputs.direction,
        inGroup: inputs.group === "member",
    };
    const [typed, setTyped] = useState(() => initialFields(initialHour));
    const [direction, setDirection] = useState<SystemDirection>(
        initialHour.direction,
    );
    const [inGroup, setInGroup] = useState(initialHour.inGroup);
    const [day, setDay] = useState(initialDay);

    const activeDirection = enabled ? direction : initialHour.direction;
    const activeDay = enabled ? day : initialDay;
    const rules = imbalanceRules(ruleData.rules, activeDirection, activeDay);
    const read = readImbalanceHour(
        typed,
        rules,
        activeDirection === "balanced",
    );
    const problems = "problems" in read ? read.problems : {};
    const problemText = (name: ImbalanceField) => {
        const code = problems[name];
        if (!code) return undefined;
        if (code === "priceOutOfRange" && rules)
            return priceMessage(name, rules);
        return withFigures(
            copy.problems[code],
            ruleData,
            rules ? activeDay : initialDay,
        );
    };

    const settlement = rules
        ? enabled
            ? "values" in read
                ? imbalanceOfHour({ ...read.values, direction, inGroup }, rules)
                : undefined
            : imbalanceOfHour(initialHour, rules)
        : undefined;

    const staticItems: [string, string][] = [
        [copy.fields.soldMwh, formatInputNumber(initialHour.soldMwh)],
        [copy.fields.producedMwh, formatInputNumber(initialHour.producedMwh)],
        [
            copy.fields.dayAheadPrice,
            formatInputNumber(initialHour.dayAheadPrice),
        ],
        [
            copy.fields.systemMarginalPrice,
            formatInputNumber(initialHour.systemMarginalPrice),
        ],
        [copy.fields.direction, copy.directions[initialHour.direction]],
        [copy.fields.day, initialDay],
    ];

    return (
        <EmbeddedFrame enabled={enabled} title={title}>
            {!folded && <h2>{title}</h2>}
            <QuarantineBanner reviews={reviews} compact />
            <StatusNotice
                enabled={enabled}
                staticText={copy.exampleNotice}
                interactiveText={
                    folded ? copy.compareNote : copy.interactiveNotice
                }
            />
            {enabled ? (
                <div className={styles.pair}>
                    <NumberField
                        label={copy.fields.soldMwh}
                        value={typed.soldMwh}
                        problem={problemText("soldMwh")}
                        onChange={(v) => setTyped({ ...typed, soldMwh: v })}
                    />
                    <NumberField
                        label={copy.fields.producedMwh}
                        value={typed.producedMwh}
                        problem={problemText("producedMwh")}
                        inputMode="text"
                        onChange={(v) => setTyped({ ...typed, producedMwh: v })}
                    />
                    <NumberField
                        label={copy.fields.dayAheadPrice}
                        value={typed.dayAheadPrice}
                        problem={problemText("dayAheadPrice")}
                        onChange={(v) =>
                            setTyped({ ...typed, dayAheadPrice: v })
                        }
                    />
                    <NumberField
                        label={copy.fields.systemMarginalPrice}
                        value={typed.systemMarginalPrice}
                        problem={problemText("systemMarginalPrice")}
                        onChange={(v) =>
                            setTyped({ ...typed, systemMarginalPrice: v })
                        }
                    />
                    <Labelled label={copy.fields.direction}>
                        {(control) => (
                            <select
                                {...control}
                                value={direction}
                                onChange={(e) =>
                                    setDirection(
                                        e.target.value as SystemDirection,
                                    )
                                }
                            >
                                {systemDirections.map((value) => (
                                    <option key={value} value={value}>
                                        {copy.directions[value]}
                                    </option>
                                ))}
                            </select>
                        )}
                    </Labelled>
                    <Labelled
                        label={copy.fields.day}
                        problem={
                            rules
                                ? undefined
                                : withFigures(copy.noRule, ruleData, initialDay)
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
                </div>
            ) : (
                <StaticFields items={staticItems} />
            )}
            <div className={styles.faultSlot}>
                <span className={styles.hiddenFault} aria-hidden="true">
                    {copy.groupToggle}
                </span>
                {enabled ? (
                    <label className={styles.faultCheck}>
                        <input
                            type="checkbox"
                            checked={inGroup}
                            onChange={(e) => setInGroup(e.target.checked)}
                        />
                        {copy.groupToggle}
                    </label>
                ) : (
                    <p className={styles.faultText}>
                        {initialHour.inGroup
                            ? copy.groupMember
                            : copy.groupNone}
                    </p>
                )}
            </div>
            {rules && <PriceSources limits={rules} />}
            {settlement?.netLoss === null ? (
                <p role="status">{priceIssue[settlement.pricingCase]}</p>
            ) : rules && settlement ? (
                <ImbalanceResult
                    settlement={settlement}
                    rules={rules}
                    reviews={reviews}
                />
            ) : (
                !rules &&
                !enabled && (
                    <p>{withFigures(copy.noRule, ruleData, initialDay)}</p>
                )
            )}
        </EmbeddedFrame>
    );
}
