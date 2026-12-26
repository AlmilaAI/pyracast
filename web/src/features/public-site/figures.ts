import {
    marketRules,
    ruleOnOrAfter,
    type MarketRule,
    type MarketRuleId,
} from "@/lib/market-rules";
import { formatPercent } from "@/lib/format/number";
import { formatDay, shiftDay } from "@/lib/format/time";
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
const proseMoney = (amount: number) =>
    Number.isInteger(amount)
        ? `${decimal(amount)}${unitSpace}TL`
        : money(amount);

// Recount from .dev/forecast-accuracy/data/{day-ahead,system-marginal}-prices.parquet (EPİAŞ PTF & SMF): Europe/Istanbul 2026 hour==12 rows (2026-01-01..2026-12-21): days = len(s), below = (np.maximum(s.ptf, s.smf) < 750).sum().
const noonBelowFloor = {
    from: "2026-01-01",
    until: "2026-12-21",
    hour: "12:00–13:00",
    days: 355,
    below: 132,
} as const;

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

const exampleDeliveryMinutes = 14 * 60;
const clock = (minutes: number) =>
    `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;

export function planWindow(day: string) {
    const gate = ruleOnOrAfter("plan.intradayGateBeforeDelivery", day);
    const update = ruleOnOrAfter("plan.updateAfterIntradayGate", day);
    const closeMinutes = exampleDeliveryMinutes - gate.value;
    const deadlineMinutes = closeMinutes + update.value;
    return {
        gateMinutes: gate.value,
        updateMinutes: update.value,
        lockedMinutes: Math.max(0, exampleDeliveryMinutes - deadlineMinutes),
        closeAt: clock(closeMinutes),
        deadlineAt: clock(deadlineMinutes),
        deliveryAt: clock(exampleDeliveryMinutes),
    };
}

export function example(day: string) {
    const rules: KupstRules = {
        priceFloor: ruleOnOrAfter("kupst.priceFloor", day),
        tolerance: ruleOnOrAfter("kupst.tolerance.licensed", day),
        coefficient: ruleOnOrAfter("kupst.coefficient.licensed", day),
    };
    const priceFloor = { ...rules.priceFloor, value: 0 };
    return {
        rules,
        charge: kupstOfHour(exampleHour, rules),
        withoutFloor: kupstOfHour(exampleHour, { ...rules, priceFloor }),
    };
}

function exampleFigure(name: string, day: string): string {
    const { charge, withoutFloor } = example(day);
    switch (name) {
        case "plan":
            return energy(charge.planMwh);
        case "produced":
            return energy(charge.producedMwh);
        case "dayAheadPrice":
            return energyPrice(charge.dayAheadPrice);
        case "systemMarginalPrice":
            return energyPrice(charge.systemMarginalPrice);
        case "amount":
            return proseMoney(charge.amount);
        case "amountWithoutFloor":
            return proseMoney(withoutFloor.amount);
        case "deliveryHour":
            return planWindow(day).deliveryAt;
        case "intradayClose":
            return planWindow(day).closeAt;
        case "lastPlanUpdate":
            return planWindow(day).deadlineAt;
        default:
            throw new Error(`No example figure ${name}.`);
    }
}

function observedFigure(name: string): string {
    switch (name) {
        case "noonFloorPeriod": {
            const start = formatDay(language, noonBelowFloor.from);
            const end = formatDay(language, noonBelowFloor.until);
            const sameYear =
                noonBelowFloor.from.slice(0, 4) ===
                noonBelowFloor.until.slice(0, 4);
            return `${sameYear ? start.replace(/ \d{4}$/, "") : start}–${end}`;
        }
        case "noonFloorHour":
            return noonBelowFloor.hour;
        case "noonFloorDays":
            return String(noonBelowFloor.days);
        case "noonFloorBelow":
            return String(noonBelowFloor.below);
        default:
            throw new Error(`No observed figure ${name}.`);
    }
}

// Fills {rule:id}, {from:id}, {before:id}, {example:name} and {obs:name}: the text of a page holds no figure of its own.
export function withFigures(text: string, day: string): string {
    return text.replaceAll(
        /\{(rule|from|before|example|obs):([\w.]+)\}/g,
        (_, kind: string, name: string) => {
            if (kind === "example") return exampleFigure(name, day);
            if (kind === "obs") return observedFigure(name);
            const rule = ruleNamed(name, day);
            if (kind === "rule") return ruleFigure(rule);
            const date =
                kind === "before"
                    ? shiftDay(rule.validFrom, -1)
                    : rule.validFrom;
            return formatDay(language, date);
        },
    );
}
