"use client";
import { invalidPrice } from "@/lib/market-rules";
import { PriceSources } from "./price-sources";
import { priceMessage } from "@/lib/content/price-message";

import { useState } from "react";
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
import { Labelled, NumberField, StaticFields } from "./calculator-parts";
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
import { formatInputNumber } from "./number-input";

function initialFields(hour: Hour): HourText {
    return {
        planMwh: formatInputNumber(hour.planMwh),
        producedMwh: formatInputNumber(hour.producedMwh),
        dayAheadPrice: formatInputNumber(hour.dayAheadPrice),
        systemMarginalPrice: formatInputNumber(hour.systemMarginalPrice),
    };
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
    const invalid = invalidPrice(hour, rules.limits);
    if (invalid) return <p>{priceMessage(invalid, rules.limits)}</p>;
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
            <StaticFields items={items} />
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
    const read = readHour(typed, kind, rules?.limits);
    const problems = "problems" in read ? read.problems : {};
    const field = (name: HourField, label: string) => (
        <NumberField
            label={label}
            value={typed[name]}
            problem={
                problems[name] === "priceOutOfRange" && rules
                    ? priceMessage(name, rules.limits)
                    : problems[name] && copy.problems[problems[name]]
            }
            inputMode={
                name === "producedMwh" && countsConsumption(kind)
                    ? "text"
                    : "decimal"
            }
            onChange={(value) => setTyped({ ...typed, [name]: value })}
        />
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
            {rules && <PriceSources limits={rules.limits} />}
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
    const read = typed.trim() ? readDay(typed, kind, rules?.limits) : undefined;
    const problem =
        read && "problem" in read
            ? [
                  read.row && `${read.row}. satır:`,
                  read.problem === "priceOutOfRange" && rules
                      ? priceMessage(read.field!, rules.limits)
                      : copy.problems[read.problem],
              ]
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
