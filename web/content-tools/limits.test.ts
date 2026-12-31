import { loadRuleDataFrom, buildContentBundle } from "./package";
import { kupstDays } from "../src/features/public-site/instruments/day-range";
import { ruleIdsOfArticle } from "../src/lib/content/impact";

import { parseRuleData } from "./rules-schema";
import { priceLimits } from "../src/lib/market-rules";
import { readDay, readHour } from "../src/features/public-site/kupst-input";
import { kupstRules, kupstOfHour } from "../src/lib/kupst";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { marketRates } from "../src/lib/content/market-file";
import {
    defaultImbalanceHour,
    imbalanceOfHour,
    imbalanceRules,
} from "../src/lib/imbalance";
import { readImbalanceHour } from "../src/features/public-site/imbalance-input";
const old = JSON.parse(
    readFileSync("../src/pyracast/market_rules/migrations/TR.json", "utf8"),
);
const day = "2027-01-01";
const code = "market.balancingPriceCeiling";
function snapshot(
    values: Record<string, [string | null, string]>,
    firstDay = day,
) {
    const decisions = [
        ...old.decisions,
        { ...old.decisions[0], firstDay, values },
    ];
    return {
        decisions,
        checksum: createHash("sha256")
            .update(JSON.stringify(decisions))
            .digest("hex"),
        revision: 20,
    };
}
const prices: Record<string, [string, string]> = {
    "market.priceCeiling": ["7500", "TL/MWh"],
    [code]: ["6000", "TL/MWh"],
};
await test("Istanbul delivery midnight switches both price limits", () => {
    const book = marketRates(snapshot(prices));
    const before = imbalanceRules(book, "deficit", "2026-12-31")!;
    const after = imbalanceRules(book, "deficit", day)!;
    const input = {
        soldMwh: "8",
        producedMwh: "7",
        dayAheadPrice: "7500",
        systemMarginalPrice: "6000",
    };
    assert.ok("problems" in readImbalanceHour(input, before));
    assert.ok("values" in readImbalanceHour(input, after));
    const hour = {
        ...defaultImbalanceHour,
        soldMwh: 8,
        producedMwh: 7,
        dayAheadPrice: 7500,
        systemMarginalPrice: 6000,
    };
    // 7500 x 1.05 x 1.06 - 7500, one MWh short.
    assert.equal(imbalanceOfHour(hour, after).netLoss, 847.5);
    assert.equal(
        imbalanceOfHour({ ...hour, dayAheadPrice: 6500 }, after).netLoss,
        390,
    );
    assert.equal(
        imbalanceOfHour(
            { ...hour, dayAheadPrice: 4500, systemMarginalPrice: 4500 },
            before,
        ).netLoss,
        508.5,
    );
});

await test("the optional DGP limit inherits the PTF decision only while absent", () => {
    const previous = priceLimits(marketRates(old), day)!;
    assert.equal(previous.balancingPriceCeiling, previous.priceCeiling);
    const changed = snapshot(prices);
    changed.decisions.push(
        {
            ...changed.decisions.at(-1),
            firstDay: "2027-01-02",
            values: { "market.priceCeiling": ["5000", "TL/MWh"] },
        },
        {
            ...changed.decisions.at(-1),
            firstDay: "2027-01-03",
            values: { [code]: [null, "TL/MWh"] },
        },
    );
    changed.checksum = createHash("sha256")
        .update(JSON.stringify(changed.decisions))
        .digest("hex");
    const rules = marketRates(changed);
    assert.equal(
        priceLimits(rules, "2026-12-31")!.balancingPriceCeiling.value,
        4500,
    );
    const reversed = priceLimits(rules, "2027-01-02")!;
    assert.equal(reversed.balancingPriceCeiling.value, 6000);
    assert.equal(reversed.priceCeiling.value, 5000);
    const ended = priceLimits(rules, "2027-01-03")!;
    assert.equal(ended.priceCeiling, ended.balancingPriceCeiling);
    delete rules["market.priceCeiling"];
    assert.equal(priceLimits(rules, day), undefined);
    assert.equal(kupstRules(rules, "licensed", false, day), undefined);
});

await test("a known price must come from a checked, well-formed market file", () => {
    const guide = JSON.parse(
        readFileSync("../content/rules/TR/rules.json", "utf8"),
    );
    guide.rules[code] = Object.values(guide.rules)[0];
    assert.throws(() => parseRuleData(guide), /Set this rate in the console/);
    assert.throws(
        () => marketRates({ ...snapshot(prices), checksum: "bad" }),
        /Damaged/,
    );
    for (const value of [
        ["6000", "ratio"],
        ["0", "TL/MWh"],
        ["6000.0000001", "TL/MWh"],
        ["100001", "TL/MWh"],
    ] as [string, string][])
        assert.throws(() => marketRates(snapshot({ [code]: value })));
    assert.throws(
        () =>
            marketRates(
                snapshot({
                    ...prices,
                    "market.priceFloor": ["6000", "TL/MWh"],
                }),
            ),
        /Invalid price range/,
    );
});

await test("a shortage steps at the day-ahead limit and says where it is open", () => {
    const book = marketRates(snapshot(prices));
    const stepped = imbalanceRules(book, "deficit", day)!;
    const plain = {
        ...stepped,
        ceilingStep: undefined,
        lowPriceThreshold: undefined,
        lowPriceBase: undefined,
    };
    const hour = {
        ...defaultImbalanceHour,
        soldMwh: 8,
        producedMwh: 7,
        dayAheadPrice: 7500,
        systemMarginalPrice: 6000,
    };
    for (const [dayAheadPrice, systemMarginalPrice, loss, open] of [
        [7500, 6000, 847.5, true],
        [7500, 5900, 847.5, true],
        [5900, 6000, 460, true],
        [6000, 5900, 360, false],
        [6000, 6000, 360, true],
    ] as const) {
        const sample = { ...hour, dayAheadPrice, systemMarginalPrice };
        const short = imbalanceOfHour(sample, stepped);
        assert.ok(short.netLoss !== null);
        assert.deepEqual([short.netLoss, short.open], [loss, open]);
        for (const unbilled of [
            { ...sample, producedMwh: 8 },
            { ...sample, producedMwh: 7.9, inGroup: true },
        ]) {
            const settled = imbalanceOfHour(unbilled, stepped);
            assert.ok(settled.netLoss !== null);
            assert.deepEqual([settled.netLoss, settled.open], [0, false]);
        }
        assert.notEqual(
            imbalanceOfHour({ ...sample, producedMwh: 9 }, stepped).netLoss,
            null,
        );
    }
    for (const high of [5999.999999, 6000.000001, 6100, 6500, 7499.999999]) {
        const sample = {
            ...hour,
            dayAheadPrice: high,
            systemMarginalPrice: Math.min(6000, high),
        };
        for (const rules of [plain, stepped])
            assert.equal(
                imbalanceOfHour(sample, rules).netLoss,
                Number((high * 0.06).toFixed(8)),
            );
    }
    assert.equal(imbalanceOfHour(hour, plain).netLoss, 450);
    const equal = { ...hour, dayAheadPrice: 7000, systemMarginalPrice: 7000 };
    assert.equal(
        imbalanceOfHour(equal, stepped).pricingCase,
        "price_out_of_range",
    );
    const balanced = imbalanceRules(book, "balanced", day)!;
    assert.equal(
        imbalanceOfHour({ ...equal, direction: "balanced" }, balanced)
            .pricingCase,
        "price_out_of_range",
    );
    assert.equal(
        imbalanceOfHour(
            { ...equal, systemMarginalPrice: 6000, direction: "balanced" },
            balanced,
        ).netLoss,
        210,
    );
    assert.equal(imbalanceRules(book, "deficit", "2028-01-01"), undefined);
    const limits = kupstRules(book, "licensed", false, day)!;
    assert.equal(kupstOfHour({ ...hour, planMwh: 8 }, limits).amount, 135);
    for (const row of [
        "8;7;7500,01;6000",
        "8;7;7500;6000,01",
        "8;7;-1;0",
        "8;7;7000;7000",
    ]) {
        const read = readDay("8;7;0;0\n" + row, "licensed", limits.limits);
        assert.ok(
            "problem" in read &&
                read.problem === "priceOutOfRange" &&
                read.row === 2,
        );
    }
});

await test("local content includes both appended decisions", () => {
    const book = loadRuleDataFrom("../content").rules;
    assert.equal(priceLimits(book, day)?.balancingPriceCeiling.value, 6000);
    assert.equal(priceLimits(book, "2025-01-01")?.priceCeiling.value, 3000);
    assert.equal(kupstDays(book, "licensed").start, "2025-01-01");
});
await test("rolled back KÜPST starts with common price limits and omits the optional rule", () => {
    const book = marketRates(old);
    assert.equal(kupstDays(book, "licensed").start, "2025-04-05");
});
await test("an embedded KÜPST only refers to published limits", () => {
    const article = buildContentBundle(
        "../content",
        "2026-12-27",
    ).bundle!.articles.find((a) => a.meta.slug === "kupst-nedir")!;
    article.answer = [
        {
            tag: "calc",
            title: "KÜPST",
            inputs: {
                kind: "kupst",
                plant: "licensed",
                plan: 8,
                actual: 7,
                ptf: 2000,
                smf: 2000,
            },
        },
    ];
    for (const [rates, expected] of [
        [marketRates(old), false],
        [marketRates(snapshot(prices)), true],
    ] as const) {
        const ids = ruleIdsOfArticle(
            article,
            loadRuleDataFrom("../content", rates),
        );
        assert.equal(ids.includes(code), expected);
    }
});
await test("each refused KÜPST price has its own field error", () => {
    const limits = priceLimits(marketRates(snapshot(prices)), day)!;
    assert.deepEqual(
        readHour(
            {
                dayAheadPrice: "8000",
                systemMarginalPrice: "6500",
                planMwh: "10",
                producedMwh: "8",
            },
            "licensed",
            limits,
        ),
        {
            problems: {
                dayAheadPrice: "priceOutOfRange",
                systemMarginalPrice: "priceOutOfRange",
            },
        },
    );
});
