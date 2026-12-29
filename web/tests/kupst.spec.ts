import { test, expect } from "@playwright/test";
import calculator from "../src/features/public-site/kupst-calculator.tr.json";
import {
    articleLocalData,
    MISSING_RULE_NOTICE,
    withFigures,
} from "../src/lib/content/figures";
import { checkProseFigures } from "../content-tools/prose-check";
import { readBundle } from "../src/lib/content/store";
import {
    exampleHour,
    kupstOfHour,
    kupstRules,
    plantKinds,
    type Hour,
    type PlantKind,
} from "../src/lib/kupst";
import {
    hourName,
    readDay,
    readHour,
} from "../src/features/public-site/kupst-input";
import { readPasteDay } from "../src/features/public-site/instruments/kupst/paste";
import {
    checkedOnDay,
    imbalanceOptionalRuleIds,
    ruleOn,
} from "../src/lib/market-rules";
import { marketPages } from "../src/lib/public-metadata";
import { plantDay, shiftDay } from "../src/lib/format/time";

const bundle = readBundle();
const { ruleData } = bundle;
const kupstGuide = bundle.articles.find((a) => a.meta.slug === "kupst-nedir")!;
const marketRules = ruleData.rules;

const lastOf2026 = "2026-12-31";
const firstOf2027 = "2027-01-01";

function amount(
    hour: Partial<Hour>,
    kind: PlantKind = "licensed",
    { manyFaults = false, day = firstOf2027 } = {},
) {
    return kupstOfHour(
        { ...exampleHour, ...hour },
        kupstRules(marketRules, kind, manyFaults, day)!,
    ).amount;
}

test("the charge is the deviation beyond the tolerance, at the highest price, by the plant's coefficient", () => {
    // |8 − 10| − 0.08 × 10 = 1.2 MWh; max(750, 600, 400) = 750; × 0.05
    expect(amount({})).toBe(45);
    // 1.2 × 2,500 × 0.05
    expect(amount({ dayAheadPrice: 2500 })).toBe(150);
    expect(amount({ systemMarginalPrice: 3000 })).toBe(180);
    expect(amount({}, "licensed", { manyFaults: true })).toBe(72);
    // (2 − 0.5) × 750 × 0.10; (4 − 2) × 750 × 0.02; (4 − 2.5) × 750 × 0.01
    expect(amount({}, "storage")).toBe(112.5);
    expect(amount({ producedMwh: 6 }, "unlicensedTransmission")).toBe(30);
    expect(amount({ producedMwh: 6 }, "unlicensedDistribution")).toBe(11.25);
});

test("producing more than the plan costs as much as producing less", () => {
    expect(amount({ producedMwh: 12 })).toBe(amount({ producedMwh: 8 }));
});

test("an hour exactly at the tolerance is free, on both sides of the plan", () => {
    for (const [planMwh, producedMwh] of [
        [10, 10.8],
        [10, 9.2],
        [2.5, 2.7],
        [0.3, 0.324],
    ] as const)
        expect(
            amount({ planMwh, producedMwh }),
            `${producedMwh} of ${planMwh}`,
        ).toBe(0);
    // 0.001 MWh beyond it, at the floor
    expect(amount({ producedMwh: 9.199 })).toBe(0.0375);
});

test("the floor holds at a zero and at a negative price", () => {
    for (const price of [0, -100])
        expect(
            amount({ dayAheadPrice: price, systemMarginalPrice: price }),
        ).toBe(45);
});

test("an unplanned hour has no tolerance", () => {
    expect(amount({ planMwh: 0, producedMwh: 1 })).toBe(37.5);
    expect(amount({ planMwh: 0, producedMwh: -0.02 })).toBe(0.75);
    expect(amount({ planMwh: 0, producedMwh: 0 })).toBe(0);
});

test("the first hour of 2027 takes the floor of the text in force from that day", () => {
    const before = ruleOn(marketRules, "kupst.priceFloor", lastOf2026)!;
    const after = ruleOn(marketRules, "kupst.priceFloor", firstOf2027)!;
    expect(before.source.url).toContain("20241217");
    expect(after.source.url).toContain("20250121");
    expect(amount({}, "licensed", { day: lastOf2026 })).toBe(45);
});

test("the solar figures stay the same on 1 January 2027, as the guide says", () => {
    for (const kind of plantKinds)
        for (const manyFaults of [false, true]) {
            const values = [lastOf2026, firstOf2027].map((day) =>
                Object.values(
                    kupstRules(marketRules, kind, manyFaults, day)!,
                ).map(({ value }) => value),
            );
            expect(values[0], kind).toEqual(values[1]);
        }
});

test("a day outside the rules has no calculation", () => {
    for (const day of ["2024-12-31", "2028-01-01", "20270-01-01", ""])
        expect(
            kupstRules(marketRules, "licensed", false, day),
            day,
        ).toBeUndefined();
    expect(
        kupstRules(marketRules, "licensed", false, "2026-11-01"),
    ).toBeDefined();
    expect(
        kupstRules(marketRules, "licensed", false, "2027-12-31"),
    ).toBeDefined();
});

test("the page comparison date takes the earliest active readOn across the register", () => {
    const updated = {
        ...marketRules,
        "kupst.priceFloor": [
            {
                ...marketRules["kupst.priceFloor"]![0],
                source: {
                    ...marketRules["kupst.priceFloor"]![0].source,
                    readOn: "2026-06-01",
                },
            },
            {
                ...marketRules["kupst.priceFloor"]![1]!,
                source: {
                    ...marketRules["kupst.priceFloor"]![1]!.source,
                    readOn: "2027-02-01",
                },
            },
        ],
        "kupst.tolerance.licensed": [
            {
                ...marketRules["kupst.tolerance.licensed"]![0],
                source: {
                    ...marketRules["kupst.tolerance.licensed"]![0].source,
                    readOn: "2026-11-15",
                },
            },
        ],
    } as const;
    expect(checkedOnDay(lastOf2026, updated)).toBe("2026-06-01");
    expect(checkedOnDay(firstOf2027, updated)).toBe("2026-11-15");
    expect(checkedOnDay("2026-12-26", {})).toBe("2026-12-26");
});

test("every rule has a version that has not ended, and its versions follow each other", () => {
    const today = plantDay("Europe/Istanbul");
    const optionalSunset = new Set<string>(imbalanceOptionalRuleIds);
    for (const [id, versions] of Object.entries(marketRules)) {
        const last = versions.at(-1)!;
        if (!optionalSunset.has(id)) {
            expect(
                !last.validUntil || last.validUntil >= today,
                `${id} ended on ${last.validUntil}: read the new text and add it`,
            ).toBe(true);
        }
        for (const [index, next] of versions.slice(1).entries())
            expect(next.validFrom, id).toBe(
                shiftDay(versions[index]!.validUntil!, 1),
            );
        for (const { source, also } of versions) {
            for (const cited of [
                source,
                ...(also ?? []).map((entry) => entry.source),
            ]) {
                expect(cited.url, id).toMatch(
                    /^https:\/\/www\.(?:resmigazete\.gov\.tr\/eskiler|epdk\.gov\.tr\/Detay|mevzuat\.gov\.tr\/File|epias\.com\.tr)\//,
                );
                expect(cited.readOn <= today, id).toBe(true);
            }
        }
    }
});

const texts = (value: unknown): string[] =>
    typeof value === "string"
        ? [value]
        : Object.values(value as object).flatMap(texts);
const citation =
    /\d+ sayılı|madde \d+(?:\/\d+)?(?: \([a-zçğıöşü]\)(?:(?:,| ve) \([a-zçğıöşü]\))*)?/gi;

test("no text of a market page holds a figure of its own", () => {
    for (const text of texts([calculator, marketPages])) {
        if (/^(?:\/tr\/\S+|\d{4}-\d{2}-\d{2})$/.test(text)) continue;
        const words = text
            .replaceAll(/\{\w+:[\w.]+(?:@[^}]+)?\}/g, "")
            .replaceAll(citation, "");
        expect(words, text).not.toMatch(/\d|yüzde |[{}]/i);
        expect(withFigures(text, ruleData, firstOf2027), text).not.toMatch(
            /[{}]/,
        );
    }
});

test("validation refuses unknown placeholders while runtime renders a marked notice instead of throwing", () => {
    for (const [text, code] of [
        ["{rule:kupst.none}", "unknown-rule"],
        ["{example:none}", "unknown-example"],
        ["{obs:none}", "unknown-observation"],
    ] as const) {
        const issues: {
            file: string;
            line: number;
            code: string;
            message: string;
        }[] = [];
        checkProseFigures(text, "test.md", 1, ruleData, firstOf2027, issues);
        expect(
            issues.some((i) => i.code === code),
            text,
        ).toBe(true);
        expect(withFigures(text, ruleData, firstOf2027), text).toBe(
            MISSING_RULE_NOTICE,
        );
    }
});

test("a text takes its figures from the rule of the day", () => {
    const id = "kupst.coefficient.consumption";
    expect(
        withFigures(
            `{rule:kupst.priceFloor}, {rule:${id}@2027-01-01}, {from:${id}}, {before:balancing.quarterHour}, {rule:kupst.manyFaults}, {example:hour.amount}, {example:hour.amountExact}, {example:hour.amountWithoutFloor}, {example:hour.intradayClose}, {example:hour.lastPlanUpdate}, {example:hour.deliveryHour}, {obs:noonFloor.period}, {obs:noonFloor.days}, {obs:noonFloor.below}`,
            ruleData,
            lastOf2026,
            articleLocalData(kupstGuide.meta),
        ).replaceAll("\u00a0", " "),
    ).toBe(
        "750 TL/MWh, %1, 1 Ocak 2027, 31 Aralık 2027, 30, 45 TL, 45,00 TL, 36,61 TL, 13:00, 13:30, 14:00, 1 Ocak–21 Aralık 2026, 355, 132",
    );
});

const typed = (values: string[]) => {
    const [
        planMwh = "",
        producedMwh = "",
        dayAheadPrice = "",
        systemMarginalPrice = "",
    ] = values;
    return { planMwh, producedMwh, dayAheadPrice, systemMarginalPrice };
};

test("an hour is read in the ways a Turkish spreadsheet writes numbers", () => {
    expect(
        readHour(typed(["10,5", "0.8", "2.500,75", "−10"]), "licensed"),
    ).toEqual({
        hour: {
            planMwh: 10.5,
            producedMwh: 0.8,
            dayAheadPrice: 2500.75,
            systemMarginalPrice: -10,
        },
    });
    expect(
        readHour(typed(["", "x", "2.500", "1.234.567"]), "licensed"),
    ).toEqual({
        problems: {
            planMwh: "missing",
            producedMwh: "notANumber",
            dayAheadPrice: "dotUnclear",
        },
    });
});

test("a number too large to calculate with is refused", () => {
    const large = "9".repeat(309);
    expect(readHour(typed(["1", "1", large, `-${large}`]), "licensed")).toEqual(
        {
            problems: {
                dayAheadPrice: "notANumber",
                systemMarginalPrice: "notANumber",
            },
        },
    );
});

test("only a plant whose consumption is netted may have a negative hour", () => {
    const night = typed(["-1", "-0,02", "0", "0"]);
    expect(readHour(night, "licensed")).toEqual({
        problems: { planMwh: "negativePlan" },
    });
    expect(readHour(night, "unlicensedTransmission")).toEqual({
        problems: {
            planMwh: "negativePlan",
            producedMwh: "negativeProduction",
        },
    });
});

test("a pasted day is read row by row and a faulty row is named", () => {
    const row = "10\t8\t600\t400";
    expect(readDay(`Plan\tÜretim\tPTF\tSMF\r\n${row}\r\n`, "licensed")).toEqual(
        { hours: [exampleHour] },
    );
    expect(readDay("10 8 600 400\n10;8;600;400", "licensed")).toEqual({
        hours: [exampleHour, exampleHour],
    });
    expect(readDay(`${row}\n10\t8\t600`, "licensed")).toEqual({
        problem: "fourColumns",
        row: 2,
    });
    expect(readDay(`${row}\n10\t8\t\t400`, "licensed")).toEqual({
        problem: "missing",
        row: 2,
    });
    expect(readDay("Plan\tÜretim\tPTF\tSMF", "licensed")).toEqual({
        problem: "missing",
    });
    expect(readDay("\t\t\t\n" + row, "licensed")).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readDay("a\tb\tc\td\n" + row, "licensed")).toEqual({
        problem: "notANumber",
        row: 1,
    });
    expect(readDay(Array(25).fill(row).join("\n"), "licensed")).toEqual({
        problem: "tooManyRows",
    });
});

test("pasted days ignore trailing blank lines, keep trailing tab empty cells, and handle long newline runs", () => {
    const row = "10\t8\t600\t400";
    const fallback = {
        uniform: { dayAheadPrice: 600, systemMarginalPrice: 400 },
    };

    expect(readDay(`${row}\r\n\r\n`, "licensed")).toEqual({
        hours: [exampleHour],
    });
    expect(readDay(`${row}\n\n\n`, "licensed")).toEqual({
        hours: [exampleHour],
    });
    expect(readDay(`${row}\r\n   \r\n`, "licensed")).toEqual({
        hours: [exampleHour],
    });
    expect(readPasteDay(`${row}\r\n\r\n`, "licensed", fallback)).toEqual({
        hours: [exampleHour],
    });
    expect(readPasteDay("10\t8\r\n   \r\n", "licensed", fallback)).toEqual({
        hours: [exampleHour],
        priceSource: "uniform",
    });

    // Trailing tabs and semicolons mark empty cells and must not be stripped away.
    expect(readDay("10\t8\t600\t\r\n", "licensed")).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readDay("10;8;600;\r\n", "licensed")).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readDay("\t\t\t\r\n", "licensed")).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readPasteDay("10\t\r\n", "licensed", fallback)).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readPasteDay("10;\r\n", "licensed", fallback)).toEqual({
        problem: "missing",
        row: 1,
    });
    expect(readPasteDay("10\t8\t\r\n", "licensed", fallback)).toEqual({
        problem: "twoOrFourColumns",
        row: 1,
    });
    expect(readPasteDay("10;8;\r\n", "licensed", fallback)).toEqual({
        problem: "twoOrFourColumns",
        row: 1,
    });
    expect(readPasteDay("\t\r\n", "licensed", fallback)).toEqual({
        problem: "missing",
        row: 1,
    });

    const manyNewlines = "\r\n".repeat(50_000);
    expect(readDay(`${manyNewlines}${row}\r\n\r\n`, "licensed")).toEqual({
        hours: [exampleHour],
    });
    expect(
        readPasteDay(`${manyNewlines}10\t8\r\n\r\n`, "licensed", fallback),
    ).toEqual({
        hours: [exampleHour],
        priceSource: "uniform",
    });
    expect(readDay(`${row}${manyNewlines}\r`, "licensed")).toEqual({
        hours: [exampleHour],
    });
    expect(
        readPasteDay(`10\t8${manyNewlines}\r`, "licensed", fallback),
    ).toEqual({
        hours: [exampleHour],
        priceSource: "uniform",
    });
    expect(readDay(manyNewlines, "licensed")).toEqual({ problem: "missing" });
    expect(readPasteDay(manyNewlines, "licensed", fallback)).toEqual({
        problem: "missing",
    });
});

test("the rows of a full day are named by their hour", () => {
    expect(hourName(0, 24)).toBe("00:00–01:00");
    expect(hourName(23, 24)).toBe("23:00–00:00");
    expect(hourName(0, 5)).toBe("1. satır");
});
