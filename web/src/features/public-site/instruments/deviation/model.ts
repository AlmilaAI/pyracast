import Decimal from "big.js";
import {
    imbalanceDecimals,
    imbalanceRules,
    type SystemDirection,
} from "@/lib/imbalance";
import { kupstDecimals, kupstRules } from "@/lib/kupst";
import type { MarketMonth } from "@/lib/market-month";
import {
    invalidPrices,
    priceLimits,
    ruleOn,
    type PriceLimits,
} from "@/lib/market-rules";
import { expected, type Energy } from "./input";

export type Gap =
    | "sold"
    | "plan"
    | "output"
    | "ptf"
    | "ptfRange"
    | "smf"
    | "smfRange"
    | "direction"
    | "rules"
    | "quarter";
type Cost = { loss: Decimal; kupst: Decimal; combined: Decimal };
export type Hour = {
    index: number;
    day: string;
    clock: string;
    energy: Energy;
    ptf: string | null;
    smf: string | null;
    direction: SystemDirection | null;
    gaps: Gap[];
    unpublished: boolean;
    imbalanceProvisional: boolean;
    // The official texts leave the imbalance amount of the hour open.
    imbalanceOpen: boolean;
    kupstProvisional: boolean;
    hourlyKupst: Decimal | null;
    cost: Cost | null;
};
export type Summary = {
    priced: number;
    count: number;
    producedMwh: Decimal;
    cost: Cost | null;
    // A priced hour in the sum is open.
    open: boolean;
};
// `manyFaults` is the coefficient band of the month, which storage-backed plants do not have.
export type Plant = { kind: "licensed" | "storage"; manyFaults: boolean };
export const assumedPlant: Plant = { kind: "licensed", manyFaults: false };

function summarize(hours: Hour[]): Summary {
    let loss = new Decimal(0);
    let kupst = new Decimal(0);
    let producedMwh = new Decimal(0);
    let priced = 0;
    let open = false;
    for (const { cost, energy, imbalanceOpen } of hours) {
        if (!cost) continue;
        priced++;
        open ||= imbalanceOpen;
        loss = loss.plus(cost.loss);
        kupst = kupst.plus(cost.kupst);
        if (energy[2] !== null) producedMwh = producedMwh.plus(energy[2]);
    }
    return {
        priced,
        count: hours.length,
        producedMwh,
        cost: priced ? { loss, kupst, combined: loss.plus(kupst) } : null,
        open,
    };
}

export const kurus = (value: Decimal) =>
    value.round(2, Decimal.roundHalfUp).toNumber();

// Whole lira on screen: the two shown charges always add up to the shown total.
export function lira(sale: Decimal, plan: Decimal): [number, number, number] {
    const all = sale.plus(plan).round(0, Decimal.roundHalfUp).toNumber();
    const s = sale.round(0, Decimal.roundHalfUp).toNumber();
    const p = plan.round(0, Decimal.roundHalfUp).toNumber();
    const d = all - s - p;
    if (!d) return [s, p, all];
    return sale.minus(s).times(d).gte(plan.minus(p).times(d))
        ? [s + d, p, all]
        : [s, p + d, all];
}

function limitsProvisional(limits: PriceLimits | undefined) {
    return (
        !!limits &&
        [
            limits.priceFloor,
            limits.priceCeiling,
            limits.balancingPriceCeiling,
        ].some((rule) => rule.isFinal === false)
    );
}

function hourRules(
    rules: MarketMonth["rules"],
    day: string,
    plant: Plant,
    direction: SystemDirection | null,
) {
    if (ruleOn(rules, "balancing.quarterHour", day))
        return {
            gap: "quarter",
            limits: undefined,
            imbalance: undefined,
            deviation: undefined,
            imbalanceProvisional: false,
            kupstProvisional: false,
        } as const;
    const limits = priceLimits(rules, day);
    const threshold = ruleOn(rules, "kupst.manyFaults", day);
    const deviation = kupstRules(rules, plant.kind, plant.manyFaults, day);
    const imbalance = direction && imbalanceRules(rules, direction, day);
    const missing =
        !deviation ||
        !limits ||
        (plant.kind === "licensed" && !threshold) ||
        (direction ? !imbalance : !ruleOn(rules, "imbalance.formula", day));
    // The formula's standing is said at the hours it leaves open.
    const imbalanceProvisional = imbalance
        ? Object.entries(imbalance).some(
              ([name, rule]) =>
                  name !== "formula" &&
                  name !== "groupLimit" &&
                  rule.isFinal === false,
          )
        : limitsProvisional(limits);
    const kupstProvisional =
        !!deviation &&
        ((plant.kind === "licensed" && threshold?.isFinal === false) ||
            [
                deviation.priceFloor,
                deviation.tolerance,
                deviation.coefficient,
            ].some((rule) => rule.isFinal === false) ||
            limitsProvisional(deviation.limits));
    return {
        gap: missing ? "rules" : null,
        limits,
        imbalance,
        deviation,
        imbalanceProvisional,
        kupstProvisional,
    } as const;
}

function priceGaps(
    dayAheadPrice: string | null,
    systemMarginalPrice: string | null,
    direction: SystemDirection | null,
    limits: PriceLimits | undefined,
) {
    const refused = limits
        ? invalidPrices(
              {
                  dayAheadPrice: Number(dayAheadPrice ?? Number.NaN),
                  systemMarginalPrice: Number(
                      systemMarginalPrice ?? Number.NaN,
                  ),
              },
              limits,
          )
        : [];
    const gaps: Gap[] = [];
    if (dayAheadPrice === null) gaps.push("ptf");
    else if (refused.includes("dayAheadPrice")) gaps.push("ptfRange");
    if (systemMarginalPrice === null) gaps.push("smf");
    else if (refused.includes("systemMarginalPrice")) gaps.push("smfRange");
    return gaps;
}

function priceHour(
    market: MarketMonth,
    day: string,
    index: number,
    plant: Plant,
    energy: Energy,
    unpublishedTail: boolean,
): Hour {
    const clock = String(index % 24).padStart(2, "0") + ":00";
    const [soldMwh, planMwh, producedMwh] = energy;
    const [dayAheadPrice, systemMarginalPrice, direction] = market.rows[index]!;
    const {
        gap,
        limits,
        imbalance,
        deviation,
        imbalanceProvisional,
        kupstProvisional,
    } = hourRules(market.rules, day, plant, direction);
    const gaps: Gap[] = [];
    if (soldMwh === null) gaps.push("sold");
    if (planMwh === null) gaps.push("plan");
    if (producedMwh === null) gaps.push("output");
    const refused = priceGaps(
        dayAheadPrice,
        systemMarginalPrice,
        direction,
        limits,
    );
    gaps.push(...refused);
    if (!direction) gaps.push("direction");
    if (gap) gaps.push(gap);
    const unpublished =
        unpublishedTail &&
        (dayAheadPrice === null ||
            systemMarginalPrice === null ||
            direction === null);
    // Business rule: plan and sale are two figures. KÜPST follows the filed plan, imbalance the
    // energy sold; one in place of the other gives a wrong bill.
    const hourlyKupst =
        deviation &&
        !gap &&
        planMwh !== null &&
        producedMwh !== null &&
        dayAheadPrice !== null &&
        systemMarginalPrice !== null &&
        !refused.length
            ? kupstDecimals(
                  { planMwh, producedMwh, dayAheadPrice, systemMarginalPrice },
                  deviation,
              ).amount
            : null;
    let cost: Cost | null = null;
    let imbalanceOpen = false;
    if (
        !gaps.length &&
        hourlyKupst !== null &&
        imbalance &&
        soldMwh !== null &&
        producedMwh !== null &&
        dayAheadPrice !== null &&
        systemMarginalPrice !== null &&
        direction
    ) {
        const imb = imbalanceDecimals(
            {
                soldMwh,
                producedMwh,
                dayAheadPrice,
                systemMarginalPrice,
                direction,
                inGroup: false,
            },
            imbalance,
        );
        if (imb.netLoss === null) {
            gaps.push("ptfRange");
        } else {
            imbalanceOpen = imb.open;
            cost = {
                loss: imb.netLoss,
                kupst: hourlyKupst,
                combined: imb.netLoss.plus(hourlyKupst),
            };
        }
    }
    return {
        index,
        day,
        clock,
        energy,
        ptf: dayAheadPrice,
        smf: systemMarginalPrice,
        direction,
        gaps,
        unpublished,
        hourlyKupst,
        cost,
        imbalanceProvisional,
        imbalanceOpen,
        kupstProvisional,
    };
}

export function calculate(
    market: MarketMonth,
    plant: Plant,
    values: Map<number, Energy>,
    currentMonth?: string,
) {
    let lastPublished = market.rows.length - 1;
    if (currentMonth && market.month === currentMonth) {
        lastPublished = -1;
        for (let i = market.rows.length - 1; i >= 0; i--) {
            const row = market.rows[i]!;
            if (row[0] !== null && row[1] !== null && row[2] !== null) {
                lastPublished = i;
                break;
            }
        }
    }
    const hours = Array.from({ length: expected(market.month) }, (_, index) => {
        const day =
            market.month +
            "-" +
            String(Math.floor(index / 24) + 1).padStart(2, "0");
        return priceHour(
            market,
            day,
            index,
            plant,
            values.get(index) ?? [null, null, null],
            index > lastPublished,
        );
    });
    const days = Array.from({ length: hours.length / 24 }, (_, i) => {
        const rows = hours.slice(24 * i, 24 * i + 24);
        const made = rows.reduce(
            (acc, hour) =>
                hour.unpublished
                    ? acc
                    : acc + Math.max(0, Number(hour.energy[2] ?? 0)),
            0,
        );
        const measured = rows.flatMap(
            ({ unpublished, energy: [, , output] }) =>
                unpublished || output === null ? [] : [new Decimal(output)],
        );
        const missing = rows.filter(
            (hour) => !hour.unpublished && hour.gaps.length > 0,
        ).length;
        const published = rows.filter((hour) => !hour.unpublished).length;
        return {
            index: i,
            day: rows[0]!.day,
            hours: rows,
            summary: summarize(rows),
            made,
            // Null when no hour of the day has a figure; a measured zero is a sum.
            output: measured.reduce<Decimal | null>(
                (sum, value) => sum?.plus(value) ?? value,
                null,
            ),
            missing,
            published,
        };
    });
    const highest = hours
        .filter((hour) => hour.cost)
        .sort((a, b) => b.cost!.combined.cmp(a.cost!.combined))
        .slice(0, 5);
    const highestDays = days
        .filter((day) => day.summary.cost && day.summary.cost.combined.gt(0))
        .sort((a, b) => b.summary.cost!.combined.cmp(a.summary.cost!.combined))
        .slice(0, 5);
    const imbalanceProvisional = hours.some(
        (hour) => hour.imbalanceProvisional,
    );
    const kupstProvisional = hours.some((hour) => hour.kupstProvisional);
    const missing = hours.filter(
        (hour) => !hour.unpublished && hour.gaps.length > 0,
    );
    return {
        month: market.month,
        plant,
        faultThreshold:
            ruleOn(market.rules, "kupst.manyFaults", market.month + "-01")
                ?.value ?? null,
        checked: market.checked,
        settled: market.settled,
        imbalanceProvisional,
        kupstProvisional,
        hours,
        days,
        highest,
        highestDays,
        missing,
        summary: summarize(hours),
    };
}
export type Result = ReturnType<typeof calculate>;
export type DayResult = Result["days"][number];
