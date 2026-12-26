import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import type { Charge, KupstRules } from "@/lib/kupst";
import { Step, StepList } from "./calculator-parts";
import copy from "./kupst-calculator.tr.json";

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
        <StepList>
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
        </StepList>
    );
}
