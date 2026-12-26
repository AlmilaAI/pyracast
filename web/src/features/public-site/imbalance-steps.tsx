import {
    decimal,
    energy,
    energyPrice,
    money,
    percent,
} from "@/lib/content/figures";
import type { ImbalanceRules, ImbalanceSettlement } from "@/lib/imbalance";
import { Step, StepList } from "./calculator-parts";
import copy from "./imbalance-calculator.tr.json";

export function ImbalanceSteps({
    settlement: s,
    rules,
}: {
    settlement: ImbalanceSettlement;
    rules: ImbalanceRules;
}) {
    const { steps } = copy;
    const imbalanceTag =
        s.kind === "negative"
            ? steps.negativeTag
            : s.kind === "positive"
              ? steps.positiveTag
              : steps.balancedTag;

    const basePriceStep = (() => {
        switch (s.pricingCase) {
            case "negativeCeiling":
                return {
                    formula: `${decimal(rules.priceCeiling.value)} × (1 + ${percent(rules.ceilingStep!.value)}) (${steps.ceilingStep})`,
                    rule: rules.priceCeiling,
                    extraRule: rules.ceilingStep,
                };
            case "negativeFloor":
            case "negativeStandard": {
                const prices = rules.lowPriceThreshold
                    ? [
                          rules.lowPriceThreshold.value,
                          s.dayAheadPrice,
                          s.systemMarginalPrice,
                      ]
                    : [s.dayAheadPrice, s.systemMarginalPrice];
                return {
                    formula: `${rules.lowPriceThreshold ? steps.highest : steps.highestNoThreshold} (${prices.map(decimal).join("; ")})`,
                    rule: rules.lowPriceThreshold,
                };
            }
            case "positiveLowPrice":
                return {
                    formula: `${steps.lowPriceBase} (${decimal(Math.min(s.dayAheadPrice, s.systemMarginalPrice))} < ${decimal(rules.lowPriceThreshold!.value)})`,
                    rule: rules.lowPriceThreshold,
                    extraRule: rules.lowPriceBase,
                };
            case "positiveStandard": {
                const prices = [s.dayAheadPrice, s.systemMarginalPrice];
                return {
                    formula: `${steps.lowest} (${prices.map(decimal).join("; ")})`,
                    rule: rules.lowPriceThreshold,
                };
            }
            case "none":
                return null;
        }
    })();

    const missingRuleStep = (() => {
        if (s.billedMwh === 0) return null;
        if (s.kind === "negative") {
            if (!rules.lowPriceThreshold && !rules.ceilingStep) {
                return {
                    name: steps.missingFloorAndCeilingName,
                    formula: steps.missingFloorAndCeiling,
                };
            }
            if (!rules.lowPriceThreshold) {
                return {
                    name: steps.missingFloorName,
                    formula: steps.missingFloor,
                };
            }
            if (!rules.ceilingStep) {
                return {
                    name: steps.missingCeilingName,
                    formula: steps.missingCeiling,
                };
            }
        }
        if (
            s.kind === "positive" &&
            (!rules.lowPriceThreshold || !rules.lowPriceBase)
        ) {
            return {
                name: steps.missingLowPriceDebtName,
                formula: steps.missingLowPriceDebt,
            };
        }
        return null;
    })();

    const unitPriceStep = (() => {
        if (s.kind === "negative") {
            return {
                formula: `${decimal(s.basePrice)} × (1 + ${percent(rules.k.value)})`,
                result: energyPrice(s.unitPrice),
                rule: rules.k,
            };
        }
        if (s.pricingCase === "positiveLowPrice") {
            return {
                formula: `${decimal(s.basePrice)} × (1 + ${percent(rules.l.value)})`,
                result: `${energyPrice(s.unitPrice)} (${steps.debtSuffix})`,
                rule: rules.l,
            };
        }
        if (s.pricingCase === "positiveStandard") {
            return {
                formula: `${decimal(s.basePrice)} × (1 − ${percent(rules.l.value)})`,
                result: energyPrice(s.unitPrice),
                rule: rules.l,
            };
        }
        return null;
    })();

    const netFormula =
        s.kind === "negative"
            ? `${money(s.epiasAmount)} − ${money(s.dayAheadAmount)}`
            : s.pricingCase === "positiveLowPrice"
              ? `${money(s.dayAheadAmount)} + ${money(s.epiasAmount)}`
              : `${money(s.dayAheadAmount)} − ${money(s.epiasAmount)}`;

    return (
        <StepList>
            <Step
                name={steps.imbalance}
                formula={`${decimal(s.producedMwh)} − ${decimal(s.soldMwh)}`}
                result={`${energy(s.imbalanceMwh)} (${imbalanceTag})`}
            />
            {s.inGroup && (
                <>
                    <Step
                        name={steps.groupLimit}
                        formula={`${decimal(s.marketVolumeMwh)} × ${percent(rules.groupLimit.value)}`}
                        result={energy(s.groupLimitMwh)}
                        rule={rules.groupLimit}
                    />
                    <Step
                        name={steps.billed}
                        formula={
                            s.billedMwh > 0
                                ? `${decimal(s.absImbalanceMwh)} − ${decimal(s.groupLimitMwh)}`
                                : steps.withinGroup
                        }
                        result={energy(s.billedMwh)}
                    />
                </>
            )}
            {s.billedMwh > 0 && basePriceStep && unitPriceStep && (
                <>
                    <Step
                        name={steps.basePrice}
                        formula={basePriceStep.formula}
                        result={energyPrice(s.basePrice)}
                        rule={basePriceStep.rule}
                        extraRule={basePriceStep.extraRule}
                    />
                    {missingRuleStep && (
                        <Step
                            name={missingRuleStep.name}
                            formula={missingRuleStep.formula}
                        />
                    )}
                    <Step
                        name={steps.unitPrice}
                        formula={unitPriceStep.formula}
                        result={unitPriceStep.result}
                        rule={unitPriceStep.rule}
                    />
                    <Step
                        name={
                            s.epiasDirection === "pays"
                                ? steps.epiasPays
                                : steps.epiasTakes
                        }
                        formula={`${decimal(s.billedMwh)} × ${decimal(s.unitPrice)}`}
                        result={money(s.epiasAmount)}
                    />
                    <Step
                        name={
                            s.kind === "negative"
                                ? steps.dayAheadEarned
                                : steps.dayAheadMissed
                        }
                        formula={`${decimal(s.billedMwh)} × ${decimal(s.dayAheadPrice)}`}
                        result={money(s.dayAheadAmount)}
                    />
                    <Step
                        name={steps.netLoss}
                        formula={netFormula}
                        result={money(s.netLoss)}
                    />
                </>
            )}
        </StepList>
    );
}
