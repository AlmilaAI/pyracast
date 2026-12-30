import { test, expect } from "@playwright/test";
import copy from "../src/features/public-site/imbalance-calculator.tr.json";
import { readImbalanceHour } from "../src/features/public-site/imbalance-input";
import { withFigures } from "../src/lib/content/figures";
import { readBundle } from "../src/lib/content/store";
import {
    defaultImbalanceHour,
    imbalanceOfHour,
    imbalanceRules,
    type ImbalanceHour,
    type ImbalancePricingCase,
} from "../src/lib/imbalance";

const bundle = readBundle();
const { ruleData } = bundle;
const marketRules = ruleData.rules;

type Case = {
    name: string;
    day?: string;
    hour: Partial<ImbalanceHour>;
    pricingCase: ImbalancePricingCase;
    billedMwh: number;
    unitPrice: number;
    epiasDirection: "takes" | "pays" | "none";
    epiasAmount: number;
    dayAheadAmount: number;
    netLoss: number;
};

const cases: readonly Case[] = [
    {
        name: "worked example 1: negative imbalance, system deficit",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 2450,
            systemMarginalPrice: 3200,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 2,
        unitPrice: 3392,
        epiasDirection: "takes",
        epiasAmount: 6784,
        dayAheadAmount: 4900,
        netLoss: 1884,
    },
    {
        name: "worked example 2: positive imbalance, system surplus",
        hour: {
            soldMwh: 10,
            producedMwh: 11,
            dayAheadPrice: 2750,
            systemMarginalPrice: 900,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 1,
        unitPrice: 846,
        epiasDirection: "pays",
        epiasAmount: 846,
        dayAheadAmount: 2750,
        netLoss: 1904,
    },
    {
        name: "negative imbalance, system surplus (k = 3%)",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 2000,
            systemMarginalPrice: 2000,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 2,
        unitPrice: 2060,
        epiasDirection: "takes",
        epiasAmount: 4120,
        dayAheadAmount: 4000,
        netLoss: 120,
    },
    {
        name: "negative imbalance, system balanced (k = 3%)",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 2000,
            systemMarginalPrice: 1500,
            direction: "balanced",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 2,
        unitPrice: 2060,
        epiasDirection: "takes",
        epiasAmount: 4120,
        dayAheadAmount: 4000,
        netLoss: 120,
    },
    {
        name: "positive imbalance, system deficit (l = 3%)",
        hour: {
            soldMwh: 10,
            producedMwh: 12,
            dayAheadPrice: 2000,
            systemMarginalPrice: 2000,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 2,
        unitPrice: 1940,
        epiasDirection: "pays",
        epiasAmount: 3880,
        dayAheadAmount: 4000,
        netLoss: 120,
    },
    {
        name: "positive imbalance, system balanced (l = 3%)",
        hour: {
            soldMwh: 10,
            producedMwh: 12,
            dayAheadPrice: 2000,
            systemMarginalPrice: 2500,
            direction: "balanced",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 2,
        unitPrice: 1940,
        epiasDirection: "pays",
        epiasAmount: 3880,
        dayAheadAmount: 4000,
        netLoss: 120,
    },
    {
        name: "negative imbalance at zero prices uses 100 TL/MWh floor",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 0,
            systemMarginalPrice: 0,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeFloor",
        billedMwh: 2,
        unitPrice: 106,
        epiasDirection: "takes",
        epiasAmount: 212,
        dayAheadAmount: 0,
        netLoss: 212,
    },
    {
        name: "negative imbalance in Oct 2026 uses historical 150 TL/MWh threshold",
        day: "2026-10-15",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 120,
            systemMarginalPrice: 100,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeFloor",
        billedMwh: 2,
        unitPrice: 159,
        epiasDirection: "takes",
        epiasAmount: 318,
        dayAheadAmount: 240,
        netLoss: 78,
    },
    {
        name: "positive imbalance at zero prices creates surplus debt (y2027 example 1)",
        hour: {
            soldMwh: 15,
            producedMwh: 17,
            dayAheadPrice: 0,
            systemMarginalPrice: 0,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveLowPrice",
        billedMwh: 2,
        unitPrice: 106,
        epiasDirection: "takes",
        epiasAmount: 212,
        dayAheadAmount: 0,
        netLoss: 212,
    },
    {
        name: "positive imbalance with one price below threshold adds debt to missed day-ahead revenue",
        hour: {
            soldMwh: 10,
            producedMwh: 12,
            dayAheadPrice: 200,
            systemMarginalPrice: 50,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveLowPrice",
        billedMwh: 2,
        unitPrice: 106,
        epiasDirection: "takes",
        epiasAmount: 212,
        dayAheadAmount: 400,
        netLoss: 612,
    },
    {
        name: "positive imbalance exactly at 100 TL/MWh threshold pays instead of charging (strict < V)",
        hour: {
            soldMwh: 10,
            producedMwh: 12,
            dayAheadPrice: 100,
            systemMarginalPrice: 100,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 2,
        unitPrice: 94,
        epiasDirection: "pays",
        epiasAmount: 188,
        dayAheadAmount: 200,
        netLoss: 12,
    },
    {
        name: "negative imbalance at 4,500 TL/MWh ceiling applies 5% step (y2027 example 2)",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 4500,
            systemMarginalPrice: 4500,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeCeiling",
        billedMwh: 2,
        unitPrice: 5008.5,
        epiasDirection: "takes",
        epiasAmount: 10017,
        dayAheadAmount: 9000,
        netLoss: 1017,
    },
    {
        name: "negative imbalance with SMF alone at ceiling still triggers 5% step",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 3000,
            systemMarginalPrice: 4500,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeCeiling",
        billedMwh: 2,
        unitPrice: 5008.5,
        epiasDirection: "takes",
        epiasAmount: 10017,
        dayAheadAmount: 6000,
        netLoss: 4017,
    },
    {
        name: "positive imbalance at 4,500 TL/MWh ceiling does not apply ceiling step",
        hour: {
            soldMwh: 10,
            producedMwh: 12,
            dayAheadPrice: 4500,
            systemMarginalPrice: 4500,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 2,
        unitPrice: 4365,
        epiasDirection: "pays",
        epiasAmount: 8730,
        dayAheadAmount: 9000,
        netLoss: 270,
    },
    {
        name: "zero imbalance produces zero settlement",
        hour: {
            soldMwh: 10,
            producedMwh: 10,
            dayAheadPrice: 2450,
            systemMarginalPrice: 3200,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "none",
        billedMwh: 0,
        unitPrice: 0,
        epiasDirection: "none",
        epiasAmount: 0,
        dayAheadAmount: 0,
        netLoss: 0,
    },
    {
        name: "DSG member within 5% limit in 2026 has zero individual billing",
        day: "2026-12-26",
        hour: {
            soldMwh: 50,
            producedMwh: 47.5,
            dayAheadPrice: 2700,
            systemMarginalPrice: 3800,
            direction: "deficit",
            inGroup: true,
        },
        pricingCase: "none",
        billedMwh: 0,
        unitPrice: 0,
        epiasDirection: "none",
        epiasAmount: 0,
        dayAheadAmount: 0,
        netLoss: 0,
    },
    {
        name: "DSG member beyond 5% limit in 2026 (y2027 example 3)",
        day: "2026-12-26",
        hour: {
            soldMwh: 50,
            producedMwh: 46,
            dayAheadPrice: 2700,
            systemMarginalPrice: 3800,
            direction: "deficit",
            inGroup: true,
        },
        pricingCase: "negativeStandard",
        billedMwh: 1.5,
        unitPrice: 4028,
        epiasDirection: "takes",
        epiasAmount: 6042,
        dayAheadAmount: 4050,
        netLoss: 1992,
    },
    {
        name: "DSG member beyond 4.9% limit from 2027 (y2027 example 3)",
        day: "2027-01-01",
        hour: {
            soldMwh: 50,
            producedMwh: 46,
            dayAheadPrice: 2700,
            systemMarginalPrice: 3800,
            direction: "deficit",
            inGroup: true,
        },
        pricingCase: "negativeStandard",
        billedMwh: 1.55,
        unitPrice: 4028,
        epiasDirection: "takes",
        epiasAmount: 6243.4,
        dayAheadAmount: 4185,
        netLoss: 2058.4,
    },
    {
        name: "night auxiliary consumption (negative production) settles as negative imbalance",
        hour: {
            soldMwh: 0,
            producedMwh: -0.5,
            dayAheadPrice: 2000,
            systemMarginalPrice: 2200,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 0.5,
        unitPrice: 2332,
        epiasDirection: "takes",
        epiasAmount: 1166,
        dayAheadAmount: 1000,
        netLoss: 166,
    },
    {
        name: "January 2027 zero-price positive surplus drops low-price debt (y2027 example 1)",
        day: "2027-01-01",
        hour: {
            soldMwh: 15,
            producedMwh: 17,
            dayAheadPrice: 0,
            systemMarginalPrice: 0,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 2,
        unitPrice: 0,
        epiasDirection: "pays",
        epiasAmount: 0,
        dayAheadAmount: 0,
        netLoss: 0,
    },
    {
        name: "January 2027 ceiling negative deficit drops 5% ceiling step (y2027 example 2)",
        day: "2027-01-01",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 4500,
            systemMarginalPrice: 4500,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 2,
        unitPrice: 4770,
        epiasDirection: "takes",
        epiasAmount: 9540,
        dayAheadAmount: 9000,
        netLoss: 540,
    },
    {
        name: "January 2027 cheap negative deficit drops 100 TL floor",
        day: "2027-01-01",
        hour: {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 50,
            systemMarginalPrice: 50,
            direction: "deficit",
            inGroup: false,
        },
        pricingCase: "negativeStandard",
        billedMwh: 2,
        unitPrice: 53,
        epiasDirection: "takes",
        epiasAmount: 106,
        dayAheadAmount: 100,
        netLoss: 6,
    },
    {
        name: "January 2027 99.99 TL positive surplus pays 93.9906 TL/MWh instead of charging debt",
        day: "2027-01-01",
        hour: {
            soldMwh: 10,
            producedMwh: 11,
            dayAheadPrice: 99.99,
            systemMarginalPrice: 99.99,
            direction: "surplus",
            inGroup: false,
        },
        pricingCase: "positiveStandard",
        billedMwh: 1,
        unitPrice: 93.9906,
        epiasDirection: "pays",
        epiasAmount: 93.9906,
        dayAheadAmount: 99.99,
        netLoss: 5.9994,
    },
];

test("imbalance arithmetic matches DUY art. 110 and 111 across regimes and boundary dates", () => {
    const plain = structuredClone(marketRules);
    plain["imbalance.formula"]!.at(-1)!.formula = "plain";
    for (const c of cases) {
        const hour: ImbalanceHour = { ...defaultImbalanceHour, ...c.hour };
        const day = c.day ?? "2026-12-26";
        const rules = imbalanceRules(
            c.name.startsWith("January 2027") ? plain : marketRules,
            hour.direction,
            day,
        );
        expect(rules, c.name).toBeDefined();
        const result = imbalanceOfHour(hour, rules!);
        if (result.netLoss === null) throw new Error(c.name);
        expect(
            {
                pricingCase: result.pricingCase,
                billedMwh: result.billedMwh,
                unitPrice: result.unitPrice,
                epiasDirection: result.epiasDirection,
                epiasAmount: result.epiasAmount,
                dayAheadAmount: result.dayAheadAmount,
                netLoss: result.netLoss,
            },
            c.name,
        ).toEqual({
            pricingCase: c.pricingCase,
            billedMwh: c.billedMwh,
            unitPrice: c.unitPrice,
            epiasDirection: c.epiasDirection,
            epiasAmount: c.epiasAmount,
            dayAheadAmount: c.dayAheadAmount,
            netLoss: c.netLoss,
        });
    }
});

test("provisional 2027 keeps all steps and fails closed if one is missing", () => {
    const extended = structuredClone(marketRules);
    for (const id of [
        "imbalance.lowPriceThreshold",
        "imbalance.lowPriceBase",
        "imbalance.ceilingStep",
        "imbalance.formula",
    ]) {
        const missing = { ...extended };
        delete missing[id];
        expect(
            imbalanceRules(missing, "deficit", "2027-01-01"),
        ).toBeUndefined();
    }
    const zeroRules = imbalanceRules(extended, "surplus", "2027-01-01")!;
    const zeroResult = imbalanceOfHour(
        {
            soldMwh: 15,
            producedMwh: 17,
            dayAheadPrice: 0,
            systemMarginalPrice: 0,
            direction: "surplus",
            inGroup: false,
        },
        zeroRules,
    );
    expect(zeroResult.pricingCase).toBe("positiveLowPrice");
    expect(zeroResult.netLoss !== null && zeroResult.epiasDirection).toBe(
        "takes",
    );
    expect(zeroResult.netLoss).toBe(212);

    const ceilRules = imbalanceRules(extended, "deficit", "2027-01-01")!;
    const ceilResult = imbalanceOfHour(
        {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 4500,
            systemMarginalPrice: 4500,
            direction: "deficit",
            inGroup: false,
        },
        ceilRules,
    );
    expect(ceilResult.pricingCase).toBe("negativeStandard");
    expect(ceilResult.netLoss).toBe(540);
    expect(ceilRules.groupLimit.value).toBe(0.049);

    const floorResult = imbalanceOfHour(
        {
            soldMwh: 10,
            producedMwh: 8,
            dayAheadPrice: 50,
            systemMarginalPrice: 50,
            direction: "deficit",
            inGroup: false,
        },
        ceilRules,
    );
    expect(floorResult.pricingCase).toBe("negativeFloor");
    expect(floorResult.netLoss !== null && floorResult.basePrice).toBe(100);
});

test("days outside the rule dates have no imbalance calculation", () => {
    for (const day of ["2024-12-31", "2028-01-01", "2026-02-30", ""])
        expect(
            imbalanceRules(marketRules, "deficit", day),
            day,
        ).toBeUndefined();
    expect(imbalanceRules(marketRules, "deficit", "2026-04-04")).toBeDefined();
    expect(imbalanceRules(marketRules, "deficit", "2027-12-31")).toBeDefined();
});

test("imbalance input validation enforces legal price bounds and Turkish number parsing", () => {
    const rules = imbalanceRules(marketRules, "deficit", "2026-12-26")!;
    expect(
        readImbalanceHour(
            {
                soldMwh: "10,5",
                producedMwh: "-0,2",
                dayAheadPrice: "2.450,50",
                systemMarginalPrice: "4500",
            },
            rules,
        ),
    ).toEqual({
        values: {
            soldMwh: 10.5,
            producedMwh: -0.2,
            dayAheadPrice: 2450.5,
            systemMarginalPrice: 4500,
        },
    });
    expect(
        readImbalanceHour(
            {
                soldMwh: "-1",
                producedMwh: "8",
                dayAheadPrice: "-10",
                systemMarginalPrice: "4501",
            },
            rules,
        ),
    ).toEqual({
        problems: {
            soldMwh: "negativeSold",
            dayAheadPrice: "priceOutOfRange",
            systemMarginalPrice: "priceOutOfRange",
        },
    });
    // Each price is judged on its own, also while the other is still missing.
    for (const [field, other] of [
        ["systemMarginalPrice", "dayAheadPrice"],
        ["dayAheadPrice", "systemMarginalPrice"],
    ] as const)
        expect(
            readImbalanceHour(
                {
                    soldMwh: "10",
                    producedMwh: "8",
                    dayAheadPrice: "",
                    systemMarginalPrice: "",
                    [field]: "9999",
                },
                rules,
            ),
        ).toEqual({
            problems: { [other]: "missing", [field]: "priceOutOfRange" },
        });
});

const texts = (value: unknown): string[] =>
    typeof value === "string"
        ? [value]
        : Object.values(value as object).flatMap(texts);

test("imbalance calculator copy holds no hardcoded legal figures", () => {
    for (const text of texts(copy)) {
        const cleaned = text.replaceAll(/\{\w+:[\w.]+(?:@[^}]+)?\}/g, "");
        expect(cleaned, text).not.toMatch(/\d|yüzde |[{}]/i);
        expect(withFigures(text, ruleData, "2026-12-26"), text).not.toMatch(
            /[{}]/,
        );
    }
});
