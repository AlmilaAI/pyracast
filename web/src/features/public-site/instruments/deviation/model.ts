import Decimal from "big.js";
import { imbalanceDecimals, imbalanceRules } from "@/lib/imbalance";
import { kupstDecimals, kupstRules } from "@/lib/kupst";
import type { MarketMonth } from "@/lib/market-month";
import { ruleOn } from "@/lib/market-rules";
import { expected, type Energy } from "./input";

type Gap =
    | "sold"
    | "plan"
    | "output"
    | "ptf"
    | "smf"
    | "direction"
    | "rules"
    | "quarter";
type Cost = { loss: Decimal; kupst: Decimal; combined: Decimal };
export type Hour = {
    day: string;
    clock: string;
    energy: Energy;
    gaps: Gap[];
    cost: Cost | null;
};
export type Summary = { priced: number; count: number; cost: Cost | null };
export type Plant = { kind: "licensed"; faults: number } | { kind: "storage" };

function summarize(hours: Hour[]): Summary {
    let loss = new Decimal(0);
    let kupst = new Decimal(0);
    let priced = 0;
    for (const { cost } of hours) {
        if (!cost) continue;
        priced++;
        loss = loss.plus(cost.loss);
        kupst = kupst.plus(cost.kupst);
    }
    return {
        priced,
        count: hours.length,
        cost: priced ? { loss, kupst, combined: loss.plus(kupst) } : null,
    };
}

export const kurus = (value: Decimal) =>
    value.round(2, Decimal.roundHalfUp).toNumber();

function priceHour(
    market: MarketMonth,
    day: string,
    index: number,
    plant: Plant,
    energy: Energy,
): Hour {
    const clock = String(index % 24).padStart(2, "0") + ":00";
    const [soldMwh, planMwh, producedMwh] = energy;
    const [dayAheadPrice, systemMarginalPrice, direction] = market.rows[index]!;
    const { rules } = market;
    const threshold = ruleOn(rules, "kupst.manyFaults", day);
    const many =
        plant.kind === "licensed" &&
        !!threshold &&
        plant.faults >= threshold.value;
    const deviation = kupstRules(rules, plant.kind, many, day);
    const imbalance = direction && imbalanceRules(rules, direction, day);
    const gaps: Gap[] = [];
    if (soldMwh === null) gaps.push("sold");
    if (planMwh === null) gaps.push("plan");
    if (producedMwh === null) gaps.push("output");
    const outside = (price: string | null) =>
        price === null ||
        (imbalance &&
            (new Decimal(price).lt(imbalance.priceFloor.value) ||
                new Decimal(price).gt(imbalance.priceCeiling.value)));
    if (outside(dayAheadPrice)) gaps.push("ptf");
    if (outside(systemMarginalPrice)) gaps.push("smf");
    if (!direction) gaps.push("direction");
    if (ruleOn(rules, "balancing.quarterHour", day)) gaps.push("quarter");
    else if (
        !deviation ||
        (plant.kind === "licensed" && !threshold) ||
        (direction
            ? !imbalance
            : !ruleOn(rules, "imbalance.formula", day) ||
              !ruleOn(rules, "market.priceFloor", day) ||
              !ruleOn(rules, "market.priceCeiling", day))
    )
        gaps.push("rules");
    let cost: Cost | null = null;
    if (
        !gaps.length &&
        deviation &&
        imbalance &&
        soldMwh &&
        planMwh &&
        producedMwh &&
        dayAheadPrice &&
        systemMarginalPrice
    ) {
        const common = { producedMwh, dayAheadPrice, systemMarginalPrice };
        const loss = imbalanceDecimals(
            { ...common, soldMwh, inGroup: false },
            imbalance,
        ).netLoss;
        const kupst = kupstDecimals({ ...common, planMwh }, deviation).amount;
        cost = { loss, kupst, combined: loss.plus(kupst) };
    }
    return { day, clock, energy, gaps, cost };
}

export function calculate(
    market: MarketMonth,
    period: string,
    plant: Plant,
    values: Map<number, Energy>,
) {
    if (period.slice(0, 7) !== market.month) throw new Error("Period mismatch");
    const offset =
        period.length === 7 ? 0 : (Number(period.slice(-2)) - 1) * 24;
    const hours = Array.from({ length: expected(period) }, (_, i) => {
        const index = i + offset;
        const day =
            market.month +
            "-" +
            String(Math.floor(index / 24) + 1).padStart(2, "0");
        return priceHour(
            market,
            day,
            index,
            plant,
            values.get(i) ?? [null, null, null],
        );
    });
    const days = Array.from({ length: hours.length / 24 }, (_, i) => {
        const rows = hours.slice(24 * i, 24 * i + 24);
        return { day: rows[0]!.day, hours: rows, summary: summarize(rows) };
    });
    const highest = hours
        .filter((hour) => hour.cost)
        .sort((a, b) => b.cost!.combined.cmp(a.cost!.combined))
        .slice(0, 5);
    const provisional = days.some(
        ({ day }) =>
            ruleOn(market.rules, "imbalance.formula", day)?.isFinal === false,
    );
    return {
        period,
        plant,
        checked: market.checked,
        settled: market.settled,
        provisional,
        days,
        highest,
        summary: summarize(hours),
    };
}
export type Result = ReturnType<typeof calculate>;
