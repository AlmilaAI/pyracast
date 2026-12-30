import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { freshRegister } from "../content-tools/fresh-register";
import { marketRates } from "@/lib/content/market-file";
import { plantDay } from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import { invalidPrice, ruleOn } from "@/lib/market-rules";

type Case = Record<
    "id" | "start" | "day" | "ptf" | "smf" | "sold" | "plan" | "produced",
    string
> & {
    direction: "short" | "surplus" | "balanced";
    settled?: string;
    loss?: string;
    kupst?: string;
    reason?: string;
};

const { cases } = JSON.parse(
    readFileSync("../tests/fixtures/settlement_cases.json", "utf8"),
) as { cases: Case[] };
const book = marketRates(freshRegister("."));

function priced(hour: Case) {
    const day = plantDay("Europe/Istanbul", 0, new Date(hour.start));
    const direction = hour.direction === "short" ? "deficit" : hour.direction;
    const imbalance = imbalanceRules(book, direction, day);
    const deviation = kupstRules(book, "licensed", false, day);
    if (!imbalance || !deviation)
        return {
            day,
            reason: ruleOn(book, "balancing.quarterHour", day)
                ? "quarter_hour"
                : "rate_missing",
        };
    const energy = {
        soldMwh: Number(hour.sold),
        planMwh: Number(hour.plan),
        producedMwh: Number(hour.produced),
        dayAheadPrice: Number(hour.ptf),
        systemMarginalPrice: Number(hour.smf),
    };
    const isBalanced = direction === "balanced";
    const kupst = invalidPrice(energy, deviation.limits, isBalanced)
        ? {}
        : { kupst: kupstOfHour(energy, deviation).amount };
    const result = imbalanceOfHour(
        { ...energy, direction, inGroup: false },
        imbalance,
    );
    if (result.netLoss === null)
        return { day, ...kupst, reason: result.pricingCase };
    const isPaid = result.epiasDirection === "takes";
    return {
        day,
        ...kupst,
        settled: isPaid ? 0 - result.epiasAmount : result.epiasAmount,
        loss: result.netLoss,
    };
}

test("every shared hour costs what the law says", () => {
    const amount = (value?: string) =>
        value === undefined ? undefined : Number(value);
    expect(cases.length).toBeGreaterThan(0);
    for (const hour of cases)
        expect(priced(hour), hour.id).toEqual({
            day: hour.day,
            settled: amount(hour.settled),
            loss: amount(hour.loss),
            kupst: amount(hour.kupst),
            reason: hour.reason,
        });
});
