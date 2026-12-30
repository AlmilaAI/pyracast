import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { freshRegister } from "../content-tools/fresh-register";
import {
    openLink,
    reduce,
    startOf,
    viewOf,
} from "@/features/public-site/instruments/imbalance/model";
import { formatInputNumber } from "@/features/public-site/number-input";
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
    open?: boolean;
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
        open: result.open || undefined,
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
            open: hour.open,
        });
});

test("the imbalance page's own calculation passes the shared hours", () => {
    const noon = {
        hour: 12,
        dayAheadPrice: 2450,
        systemMarginalPrice: 3200,
        direction: "deficit" as const,
    };
    const start = startOf(
        book,
        "2026-12-10",
        { "2026-12-10": [noon] },
        "2026-12-10",
    );
    const text = (value: string) => formatInputNumber(Number(value));
    // The page asks for a sale: a bought night draw cannot be typed there.
    for (const hour of cases.filter(({ sold }) => Number(sold) >= 0)) {
        const day = plantDay("Europe/Istanbul", 0, new Date(hour.start));
        const link = new URLSearchParams({
            day,
            // Istanbul has kept UTC+3 all year since 2016.
            hour: String((new Date(hour.start).getUTCHours() + 3) % 24),
            soldMwh: text(hour.sold),
            plan: text(hour.plan),
            producedMwh: text(hour.produced),
            dayAheadPrice: text(hour.ptf),
            systemMarginalPrice: text(hour.smf),
            direction: hour.direction === "short" ? "deficit" : hour.direction,
            plant: "licensed",
            linked: "0",
            group: "0",
            faults: "0",
        });
        const open = openLink(link, book, start);
        const view = open && viewOf(book, reduce(book, start, open));
        expect(
            {
                loss: view?.loss ?? null,
                kupst: view?.cost ?? null,
                open: view?.unconfirmed.hour ?? false,
            },
            hour.id,
        ).toEqual({
            loss: hour.loss === undefined ? null : Number(hour.loss),
            kupst: hour.kupst === undefined ? null : Number(hour.kupst),
            open: hour.open ?? false,
        });
    }
});
