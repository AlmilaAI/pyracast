import type { ReactNode } from "react";
import type { MarketRule } from "@/lib/market-rules";
import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import type { Charge, KupstRules } from "@/lib/kupst";
import copy from "./kupst-calculator.tr.json";
import styles from "./market-page.module.css";
import { RuleSource } from "./rule-source";

function Step({
    name,
    formula,
    result,
    rule,
}: {
    name: string;
    formula: ReactNode;
    result: string;
    rule?: MarketRule;
}) {
    return (
        <li>
            <span className={styles.stepName}>{name}</span>
            <span>
                {formula} = <strong>{result}</strong>
            </span>
            {rule && <RuleSource rule={rule} />}
        </li>
    );
}

export function KupstSteps({
    charge,
    rules,
}: {
    charge: Charge;
    rules: KupstRules;
}) {
    const { steps } = copy;
    const { priceFloor, tolerance, coefficient } = rules;
    const prices = [
        priceFloor.value,
        charge.dayAheadPrice,
        charge.systemMarginalPrice,
    ];
    return (
        <ol className={styles.steps}>
            <Step
                name={steps.deviation}
                formula={`|${decimal(charge.producedMwh)} − ${decimal(charge.planMwh)}|`}
                result={energy(charge.deviationMwh)}
            />
            <Step
                name={steps.tolerance}
                formula={`${decimal(charge.planMwh)} × ${percent(tolerance.value)}`}
                result={energy(charge.toleranceMwh)}
                rule={tolerance}
            />
            <Step
                name={steps.beyond}
                formula={
                    charge.beyondToleranceMwh > 0
                        ? `${decimal(charge.deviationMwh)} − ${decimal(charge.toleranceMwh)}`
                        : steps.within
                }
                result={energy(charge.beyondToleranceMwh)}
            />
            <Step
                name={steps.price}
                formula={`${steps.highest} (${prices.map(decimal).join("; ")})`}
                result={energyPrice(charge.price)}
                rule={priceFloor}
            />
            <Step
                name={steps.amount}
                formula={`${decimal(charge.beyondToleranceMwh)} × ${decimal(charge.price)} × ${percent(coefficient.value)}`}
                result={money(charge.amount)}
                rule={coefficient}
            />
        </ol>
    );
}
