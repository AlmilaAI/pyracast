import {
    marketRules,
    ruleOnOrAfter,
    type MarketRule,
    type MarketRuleId,
} from "@/lib/market-rules";
import { formatPercent } from "@/lib/format/number";
import { formatDay } from "@/lib/format/time";
import { exampleHour, kupstOfHour, type KupstRules } from "./kupst";

const language = "tr";
const unitSpace = "\u00a0";

export const decimal = (value: number) =>
    new Intl.NumberFormat(language, { maximumFractionDigits: 6 }).format(value);
export const percent = (ratio: number) => formatPercent(language, ratio, 2);
export const energy = (mwh: number) => `${decimal(mwh)}${unitSpace}MWh`;
export const energyPrice = (price: number) =>
    `${decimal(price)}${unitSpace}TL/MWh`;
export const money = (amount: number) =>
    `${new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(amount)}${unitSpace}TL`;

function ruleFigure({ value, unit }: MarketRule): string {
    switch (unit) {
        case "ratio":
            return percent(value);
        case "TL/MWh":
            return energyPrice(value);
        case "minutes":
            return `${value}${unitSpace}dakika`;
        case "count":
            return String(value);
    }
}

function ruleNamed(name: string, day: string): MarketRule {
    if (!(name in marketRules)) throw new Error(`No market rule ${name}.`);
    return ruleOnOrAfter(name as MarketRuleId, day);
}

export function example(day: string) {
    const rules: KupstRules = {
        priceFloor: ruleOnOrAfter("kupst.priceFloor", day),
        tolerance: ruleOnOrAfter("kupst.tolerance.licensed", day),
        coefficient: ruleOnOrAfter("kupst.coefficient.licensed", day),
    };
    return { rules, charge: kupstOfHour(exampleHour, rules) };
}

function exampleFigure(name: string, day: string): string {
    const { rules, charge } = example(day);
    switch (name) {
        case "plan":
            return energy(charge.planMwh);
        case "produced":
            return energy(charge.producedMwh);
        case "dayAheadPrice":
            return energyPrice(charge.dayAheadPrice);
        case "systemMarginalPrice":
            return energyPrice(charge.systemMarginalPrice);
        case "amountWithoutFloor": {
            const priceFloor = { ...rules.priceFloor, value: 0 };
            return money(
                kupstOfHour(exampleHour, { ...rules, priceFloor }).amount,
            );
        }
        default:
            throw new Error(`No example figure ${name}.`);
    }
}

// Fills {rule:id}, {from:id} and {example:name}: the text of a page holds no figure of its own.
export function withFigures(text: string, day: string): string {
    return text.replaceAll(
        /\{(rule|from|example):([\w.]+)\}/g,
        (_, kind: string, name: string) => {
            if (kind === "example") return exampleFigure(name, day);
            const rule = ruleNamed(name, day);
            return kind === "rule"
                ? ruleFigure(rule)
                : formatDay(language, rule.validFrom);
        },
    );
}
