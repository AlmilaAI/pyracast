import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { expect, test } from "@playwright/test";
import Decimal from "big.js";
import type { Language } from "../src/i18n/language";
import { hourlyDays } from "../src/features/public-site/instruments/day-range";
import { imbalanceRequiredRuleIds } from "../src/lib/market-rules";
import {
    labels,
    problem,
} from "../src/features/public-site/instruments/deviation/copy";
import { exampleValues } from "../src/features/public-site/instruments/deviation/example";
import {
    parseGrid,
    textGrid,
    type Energy,
} from "../src/features/public-site/instruments/deviation/input";
import {
    assumedPlant,
    calculate,
    kurus,
    lira,
    type Plant,
} from "../src/features/public-site/instruments/deviation/model";
import {
    costSheet,
    templateSheet,
} from "../src/features/public-site/instruments/deviation/sheet";
import { monthResponse } from "../src/lib/content/market-month";
import { readBundle } from "../src/lib/content/store";
import { imbalanceRules } from "../src/lib/imbalance";
import {
    daysInMonth,
    type MarketMonth,
    type PriceRow,
} from "../src/lib/market-month";
import { workbookBlob } from "../src/lib/workbook";
import { sheetRows } from "./support/workbook";
import { instant } from "./support/test";

const book = readBundle().ruleData.rules;
test("an earlier price decision cannot open unsupported hourly dates", () => {
    const rules = {
        ...book,
        "market.priceCeiling": [
            { ...book["market.priceCeiling"]![0], validFrom: "2024-07-01" },
        ] as const,
    };
    expect(hourlyDays(rules, imbalanceRequiredRuleIds).start).toBe(
        "2025-01-01",
    );
});

function market(
    month: string,
    price: PriceRow = ["1000", "1000", "deficit"],
): MarketMonth {
    return {
        month,
        rules: book,
        rows: Array<PriceRow>(daysInMonth(month) * 24).fill(price),
        settled: false,
        checked: instant.toISOString(),
    };
}

test("isolated register, month integrity, dates, freshness and rule-only updates", async () => {
    const before = process.env.PYRACAST_MARKET_RULES_DIR!;
    const temp = mkdtempSync(join(tmpdir(), "market-"));
    const seed = JSON.parse(readFileSync(join(before, "TR.json"), "utf8"));
    const hash = (raw: string) =>
        createHash("sha256").update(raw).digest("hex");
    const month = "2025-04";
    const now = new Date("2025-05-01T05:00:00Z");
    function save(data: object, checked = now) {
        const payload = { ...data, checked: checked.toISOString() };
        const raw = JSON.stringify({
            ...payload,
            checksum: hash(JSON.stringify(payload)),
        });
        writeFileSync(join(temp, "month-2025-04.json"), raw);
        writeFileSync(
            join(temp, "month-2025-04.check"),
            JSON.stringify({
                digest: hash(raw),
                checked: checked.toISOString(),
            }),
        );
    }
    const get = () => monthResponse(month, now);
    try {
        process.env.PYRACAST_MARKET_RULES_DIR = temp;
        for (const key of [
            "2024-12",
            "2025-1",
            "2025-00",
            "2025-13",
            "../2025-04",
            "2025-06",
        ])
            expect(monthResponse(key, now).status).toBe(404);
        expect(get().status).toBe(503);
        const rates = join(temp, "TR.json");
        writeFileSync(rates, JSON.stringify(seed));
        // A month may have no file in its first hour only, and only that month.
        const midnight = Date.parse("2025-04-30T21:00:00Z");
        const after = (minutes: number) =>
            new Date(midnight + minutes * 60_000);
        for (const minutes of [0, 59]) {
            const begun = monthResponse("2025-05", after(minutes));
            expect(begun.status).toBe(404);
            expect(await begun.json()).toEqual({ awaited: "2025-05" });
            expect(monthResponse(month, after(minutes)).status).toBe(503);
        }
        for (const minutes of [60, 20_160])
            expect(monthResponse("2025-05", after(minutes)).status).toBe(503);
        writeFileSync(join(temp, "month-2025-05.json"), "{}");
        expect(monthResponse("2025-05", after(5)).status).toBe(503);
        const rows = market(month).rows;
        rows[719] = ["0", null, null];
        const data = { version: 1, month, rows, settled: false };
        save(data);
        const response = get();
        expect(response.headers.get("Cache-Control")).toContain("no-store");
        const first: MarketMonth = await response.json();
        writeFileSync(
            join(temp, "month-2025-04.check"),
            JSON.stringify({ digest: "old", checked: now.toISOString() }),
        );
        expect(get().status).toBe(200);
        expect(await get().json()).toMatchObject({
            servedAt: now.toISOString(),
        });
        expect(first.rows[719]).toEqual(["0", null, null]);
        for (const [day, cap] of [
            ["04", 3000],
            ["05", 3400],
        ] as const)
            expect(
                imbalanceRules(first.rules, "balanced", "2025-04-" + day)
                    ?.priceCeiling.value,
            ).toBe(cap);
        seed.decisions.push({
            ...seed.decisions[0],
            firstDay: "2025-04-10",
            isFinal: true,
            values: {
                "market.priceFloor": ["0", "TL/MWh"],
                "market.priceCeiling": ["3600", "TL/MWh"],
            },
        });
        writeFileSync(
            rates,
            JSON.stringify({
                ...seed,
                checksum: hash(JSON.stringify(seed.decisions)),
            }),
        );
        const changed: MarketMonth = await get().json();
        expect(hourlyDays(changed.rules, imbalanceRequiredRuleIds).start).toBe(
            "2025-01-01",
        );
        expect(
            imbalanceRules(changed.rules, "balanced", "2025-04-10")
                ?.priceCeiling.value,
        ).toBe(3600);
        for (const change of [
            { version: 2 },
            { month: "2025-03" },
            { rows: rows.slice(1) },
            { rows: [["1e5", "0", "short"], ...rows.slice(1)] },
        ]) {
            save({ ...data, ...change });
            expect(get().status).toBe(503);
        }
        save(data, new Date(now.getTime() - 900001));
        expect(get().status).toBe(503);
        save(data);
        const path = join(temp, "month-2025-04.json");
        writeFileSync(
            path,
            readFileSync(path, "utf8").replace('"1000"', '"2000"'),
        );
        expect(get().status).toBe(503);
        writeFileSync(path, "{}");
        expect(get().status).toBe(503);
    } finally {
        process.env.PYRACAST_MARKET_RULES_DIR = before;
        rmSync(temp, { recursive: true, force: true });
    }
});

test("positional and timestamp inputs retain their hour, accept short headers, Turkish dates and auto-detect month", () => {
    const parse = (
        text: string,
        month = "2026-11",
        available?: readonly string[],
    ) => parseGrid(textGrid(text), month, available);
    for (const [month, length] of [
        ["2025-02", 672],
        ["2026-11", 720],
        ["2026-12", 744],
        ["2028-02", 696],
    ] as const) {
        const rows = Array<string>(length).fill("0;1;0");
        rows[1] = "";
        rows[2] = '"1,234567";2;0';
        const data = parse(
            "Satış;Düzeltilmiş KGÜP;Üretim\r\n" + rows.join("\r\n") + "\r\n",
            month,
        );
        expect(data.values.size).toBe(length);
        expect(data.values.get(1)).toEqual([null, null, null]);
        expect(data.values.get(2)).toEqual(["1.234567", "2", "0"]);
        expect(() => parse(rows.slice(1).join("\n"), month)).toThrow("length");
    }
    // Short headers, Turkish timestamps, half-filled templates, and cross-month auto-detection
    const shortTr = parse(
        "Saat;Satış;KGÜP;Üretim\n01.10.2026 00:00\n01.10.2026 14:00;2;2;1\n01.10.2026 15:00;2;2",
        "2026-11",
        ["2026-11", "2026-10"],
    );
    expect(shortTr.month).toBe("2026-10");
    expect(shortTr.readCount).toBe(2);
    expect(shortTr.values.get(0)).toEqual([null, null, null]);
    expect(shortTr.values.get(14)).toEqual(["2", "2", "1"]);
    expect(shortTr.values.get(15)).toEqual(["2", "2", null]);

    const shortEn = parse(
        "Hour;Sale;KGÜP;Output\n01/11/2026 14:00;2;2;-0.5",
        "2026-10",
        ["2026-11", "2026-10"],
    );
    expect(shortEn.month).toBe("2026-11");
    expect(shortEn.values.get(14)).toEqual(["2", "2", "-0.5"]);

    // Output basis is checked against the file's detected month (Oct rejects negative output even when viewed on Nov)
    expect(() =>
        parse("Hour;Sale;KGÜP;Output\n01.10.2026 14:00;2;2;-0.5", "2026-11", [
            "2026-11",
            "2026-10",
        ]),
    ).toThrow("injection");
    // Mixed months and unavailable months
    expect(() =>
        parse("01.10.2026 14:00;2;2;1\n01.11.2026 14:00;2;2;1", "2026-11", [
            "2026-11",
            "2026-10",
        ]),
    ).toThrow("months");
    expect(() =>
        parse("01.09.2024 14:00;2;2;1", "2026-11", ["2026-11", "2026-10"]),
    ).toThrow("unavailable");
    expect(() =>
        parse("Saat;Satış;KGÜP;Üretim\n01.11.2026 00:00;;;", "2026-11"),
    ).toThrow("empty");

    expect(
        parse('Hour,Sold,Corrected KGÜP,Output\n2026-11-01 03:00,"12,500",0,-1')
            .ambiguous,
    ).toBe(",");
    expect(parse("2026-11-01T22:00:00+03:00\t12.500\t0\t-1").ambiguous).toBe(
        ".",
    );
    expect(
        parse("2026-11-01 22:00\t1\t\t2\n2026-11-01 00:00\t2\t3\t4").values.get(
            22,
        ),
    ).toEqual(["1", null, "2"]);
    for (const [row, reason] of [
        ["Sold,Output,Corrected KGÜP", "header"],
        ["1;2", "width"],
        ['"1;2;3', "quotes"],
        ["1.2;2,3;4", "mixed"],
        ["=3;2;1", "number"],
        ["1;1e5;3", "number"],
        ["0;9007199254740993;0", "number"],
        ["2;-1;0", "negative"],
        ["2026-11-01 02:00;1;2;3\n2026-11-01 02:00;2;3;4", "duplicate"],
        ["2026-11-01 03:05;1;2;3", "timestamp"],
        ["2026-11-01 24:00;1;2;3", "timestamp"],
        ["2026-11-31 00:00;1;2;3", "timestamp"],
        ["1;1;1\n".repeat(746), "size"],
    ] as const)
        expect(() => parse(row)).toThrow(reason);
    expect(() => parse("1;2;-1", "2026-10")).toThrow("injection");
    expect(
        problem(
            (() => {
                try {
                    parse("01.09.2024 14:00;2;2;1", "2026-11", ["2026-11"]);
                } catch (e) {
                    return e;
                }
            })(),
            "tr",
            "2026-11",
        ),
    ).toBe("Eylül 2024 için fiyat yok.");
});

test("a hostile file is refused at once, not after minutes of matching", () => {
    const long = 50_000;
    for (const [text, reason] of [
        ["1;1;1" + "\n".repeat(long) + "1;1;1", "size"],
        [`Sale${" ".repeat(long)}x;KGÜP;Output\n1;1;1`, "header"],
        [`Sale (MWh)${" ".repeat(long)}x;KGÜP;Output\n1;1;1`, "header"],
    ] as const) {
        const started = performance.now();
        expect(() => parseGrid(textGrid(text), "2026-11")).toThrow(reason);
        expect(performance.now() - started).toBeLessThan(1000);
    }
});

test("a day's output is empty without a figure and zero when zero was measured", () => {
    const { days } = calculate(
        market("2026-11"),
        assumedPlant,
        new Map<number, Energy>([
            [0, ["2", "2", null]],
            [24, ["2", "2", "0"]],
            [48, ["2", "2", "1.5"]],
            [49, ["2", "2", "-0.5"]],
        ]),
    );
    expect(days.slice(0, 4).map((day) => day.output?.toFixed())).toEqual([
        undefined,
        "0",
        "1",
        undefined,
    ]);
});

test("plain, stepped, cap, surplus debt, fault tiers, unpublished tail and independent rounding", () => {
    function hour(
        day: string,
        energy: Energy = ["2", "3", "1"],
        price: PriceRow = ["1000", "1000", "deficit"],
        plant: Plant = assumedPlant,
    ) {
        return calculate(
            market(day.slice(0, 7), price),
            plant,
            new Map([[Number(day.slice(8)) * 24 - 24, energy]]),
        );
    }
    const tier = (day: string, manyFaults: boolean) =>
        hour(day, undefined, undefined, {
            kind: "licensed",
            manyFaults,
        }).summary.cost?.kupst.toString();
    expect(tier("2025-06-01", false)).toBe("51");
    expect(tier("2025-06-01", true)).toBe("85");
    expect(tier("2026-06-01", false)).toBe("88");
    expect(tier("2026-06-01", true)).toBe("140.8");
    expect(
        hour("2026-06-01", undefined, undefined, {
            kind: "storage",
            manyFaults: false,
        }).summary.cost?.kupst.toString(),
    ).toBe("185");
    expect(hour("2025-06-01").summary.cost?.loss.toString()).toBe("30");
    expect(
        hour("2025-06-01", undefined, ["3401", "1", "balanced"]).summary.cost,
    ).toBeNull();
    expect(
        hour("2026-04-03", undefined, [
            "3400",
            "3400",
            "deficit",
        ]).summary.cost?.loss.toString(),
    ).toBe("384.2");
    expect(
        hour("2026-04-04", undefined, [
            "3400",
            "3400",
            "deficit",
        ]).summary.cost?.loss.toString(),
    ).toBe("204");
    expect(
        hour("2026-04-04", undefined, [
            "4500",
            "4500",
            "deficit",
        ]).summary.cost?.loss.toString(),
    ).toBe("508.5");
    for (const [day, price, loss] of [
        ["2026-10-31", "100", "203"],
        ["2026-11-01", "100", "3"],
        ["2026-11-01", "99.999999", "202.999999"],
    ] as const) {
        expect(
            hour(
                day,
                ["0", "0", "1"],
                [price, price, "deficit"],
            ).summary.cost?.loss.toString(),
        ).toBe(loss);
    }
    const precise = hour(
        "2026-11-01",
        ["100.123456", "2", "12.654321"],
        ["2450.123456", "3200.654321", "deficit"],
    ).summary.cost!;
    expect(precise.loss.toString()).toBe("82445.7934458647151");
    const tie = hour(
        "2026-11-01",
        ["0.000100", "0", "0"],
        ["750", "750", "deficit"],
    ).summary.cost!;
    expect(kurus(tie.loss)).toBe(0);
    const rounding = hour(
        "2026-11-01",
        ["0.000100", "0.000100", "0"],
        ["750", "750", "deficit"],
    ).summary.cost!;
    expect([
        kurus(rounding.loss),
        kurus(rounding.kupst),
        kurus(rounding.combined),
    ]).toEqual([0, 0, 0.01]);
    expect(lira(new Decimal("102840.6"), new Decimal("12552.5"))).toEqual([
        102841, 12552, 115393,
    ]);
    const half = hour(
        "2026-11-01",
        ["0", "0", "0.000125"],
        ["800", "800", "deficit"],
    ).summary.cost!;
    expect(half.kupst.toString()).toBe("0.005");
    expect(kurus(half.kupst)).toBe(0.01);
    const leap = market("2028-02");
    const entries = parseGrid(
        textGrid("1;1;1\n".repeat(696)),
        leap.month,
    ).values;
    expect(calculate(leap, assumedPlant, entries).summary.cost).toBeNull();
    const { ["balancing.quarterHour"]: quarter, ...rules } = book;
    expect(quarter).toBeDefined();
    const full = calculate({ ...leap, rules }, assumedPlant, entries);
    expect(full.summary.priced).toBe(696);
    expect(full.highest.map((h) => h.clock)).toEqual([
        "00:00",
        "01:00",
        "02:00",
        "03:00",
        "04:00",
    ]);
    expect(
        hour("2026-11-01", ["1", null, "2"], ["0", null, null]).days[0]!
            .hours[0]!.gaps,
    ).toEqual(["plan", "smf", "direction"]);

    // Current-month trailing unpublished hours stay blank, while earlier gaps are reported as missing
    const running = market("2026-12");
    running.rows[10] = ["1000", null, "deficit"];
    for (let i = 700; i < 744; i++) running.rows[i] = ["1000", null, null];
    const runningResult = calculate(
        running,
        assumedPlant,
        exampleValues("2026-12"),
        "2026-12",
    );
    expect(runningResult.summary.priced).toBe(699);
    expect(runningResult.missing.map((h) => h.index)).toEqual([10]);
    expect(runningResult.hours[700]!.unpublished).toBe(true);
    expect(runningResult.hours[10]!.unpublished).toBe(false);
});

test("the monthly calculation prices the shared hours to the last digit and names each refusal", () => {
    type Case = Record<
        "id" | "start" | "day" | "ptf" | "smf" | "sold" | "plan" | "produced",
        string
    > & {
        direction: "short" | "surplus" | "balanced";
        loss?: string;
        kupst?: string;
        reason?: keyof typeof refusals;
        open?: boolean;
    };
    const refusals = {
        rate_missing: ["rules"],
        quarter_hour: ["quarter"],
        price_out_of_range: ["ptfRange", "smfRange"],
    };
    const { cases } = JSON.parse(
        readFileSync("../tests/fixtures/settlement_cases.json", "utf8"),
    ) as { cases: Case[] };
    expect(cases.length).toBeGreaterThan(0);
    for (const item of cases) {
        const index =
            (Date.parse(item.start) -
                Date.parse(item.day.slice(0, 7) + "-01T00:00+03:00")) /
            3_600_000;
        const data = market(item.day.slice(0, 7));
        data.rows[index] = [
            item.ptf,
            item.smf,
            item.direction === "short" ? "deficit" : item.direction,
        ];
        const result = calculate(
            data,
            assumedPlant,
            new Map([[index, [item.sold, item.plan, item.produced]]]),
        );
        const hour = result.hours[index]!;
        expect(hour.day, item.id).toBe(item.day);
        expect(hour.cost?.loss.toFixed(), item.id).toBe(item.loss);
        expect(hour.hourlyKupst?.toFixed(), item.id).toBe(item.kupst);
        expect(result.summary.open, item.id).toBe(item.open ?? false);
        expect(result.summary.priced, item.id).toBe(item.reason ? 0 : 1);
        if (!item.reason) expect(hour.gaps, item.id).toEqual([]);
        else {
            expect(hour.gaps, item.id).not.toEqual([]);
            expect(refusals[item.reason], item.id).toEqual(
                expect.arrayContaining(hour.gaps),
            );
        }
    }
});

test("the workbook names the fault band assumed for the month, not a count", () => {
    const band = (month: string, plant: Plant, language: Language) =>
        new Map(
            costSheet(calculate(market(month), plant, new Map()), language)
                .facts?.rows,
        ).get(labels(language).faults);
    const many: Plant = { kind: "licensed", manyFaults: true };
    expect(band("2025-12", assumedPlant, "tr")).toBe("En çok 39");
    expect(band("2025-12", many, "en")).toBe("40 or more");
    expect(band("2026-01", assumedPlant, "en")).toBe("29 or fewer");
    expect(band("2026-01", many, "tr")).toBe("30 veya daha fazla");
    expect(
        band("2026-01", { kind: "storage", manyFaults: true }, "tr"),
    ).toBeUndefined();
});

test("template workbook round-trips in both languages", async () => {
    for (const language of ["tr", "en"] as const) {
        const blob = await workbookBlob(templateSheet("2026-11", language));
        const rows = await sheetRows(Buffer.from(await blob.arrayBuffer()));
        expect(rows).toHaveLength(721);
        expect(rows[0]).toEqual(
            language === "tr"
                ? ["Saat", "Satış (MWh)", "KGÜP (MWh)", "Üretim (MWh)"]
                : ["Hour", "Sale (MWh)", "KGÜP (MWh)", "Output (MWh)"],
        );
        rows[1] = [rows[1]![0]!, 2, 2, 1];
        const parsed = parseGrid(rows, "2026-10", ["2026-11", "2026-10"]);
        expect(parsed.month).toBe("2026-11");
        expect(parsed.readCount).toBe(1);
        expect(parsed.values.get(0)).toEqual(["2", "2", "1"]);
    }
});

test("rule status follows the applicable direction, plant, tier and settlement interval", () => {
    const sample = market("2026-11");
    const run = (id: string, plant: Plant = assumedPlant) => {
        const rules = structuredClone(book);
        for (const rule of rules[id]!) rule.isFinal = false;
        return calculate({ ...sample, rules }, plant, new Map());
    };
    for (const code of [
        "imbalance.k.deficit",
        "imbalance.l.deficit",
        "imbalance.lowPriceThreshold",
    ]) {
        const result = run(code);
        expect(labels("en").status(result)).toBe(
            "Imbalance calculation not final",
        );
        expect(costSheet(result, "tr").facts?.rows).toContainEqual([
            "Kural",
            "Dengesizlik hesabı kesinleşmedi",
        ]);
    }
    for (const code of [
        "market.priceCeiling",
        "market.balancingPriceCeiling",
    ]) {
        const m = market("2027-01");
        const list = m.rules[code]!;
        const result = calculate(
            {
                ...m,
                rules: {
                    ...m.rules,
                    [code]: [
                        { ...list[0], isFinal: false },
                        ...list.slice(1).map((r) => ({ ...r, isFinal: false })),
                    ],
                },
            },
            assumedPlant,
            new Map([[0, ["2", "2", "1"]]]),
        );
        expect(result.imbalanceProvisional).toBe(true);
        expect(result.kupstProvisional).toBe(true);
    }
    for (const code of [
        "kupst.coefficient.licensed",
        "kupst.tolerance.licensed",
        "kupst.manyFaults",
    ]) {
        expect(labels("en").status(run(code))).toContain(
            "KÜPST calculation not final",
        );
        expect(
            labels("en").status(
                run(code, { kind: "storage", manyFaults: false }),
            ),
        ).not.toContain("not final");
    }
    for (const code of [
        "imbalance.k.surplus",
        "kupst.coefficient.licensedManyFaults",
    ])
        expect(labels("en").status(run(code))).not.toContain("not final");
    const quarter = calculate(market("2028-02"), assumedPlant, new Map());
    expect(labels("en").status(quarter)).toContain("Quarter-hour settlement");
    expect(costSheet(quarter, "tr").facts?.rows).toContainEqual([
        "Kural",
        "15 dakikalık uzlaştırma",
    ]);
});

test("distinct 2027 ceilings enforce separate limits, and a month holding an open hour says so", () => {
    const stepped2027 = {
        ...book,
        "imbalance.formula": [
            {
                ...book["imbalance.formula"]![0],
                validFrom: "2025-01-01",
                validUntil: undefined,
                formula: "stepped" as const,
                isFinal: false,
            },
        ] as const,
        "imbalance.lowPriceThreshold": [
            {
                ...book["imbalance.lowPriceThreshold"]![0],
                validUntil: undefined,
            },
        ] as const,
        "imbalance.lowPriceBase": [
            { ...book["imbalance.lowPriceBase"]![0], validUntil: undefined },
        ] as const,
        "imbalance.ceilingStep": [
            { ...book["imbalance.ceilingStep"]![0], validUntil: undefined },
        ] as const,
    };
    const m: MarketMonth = {
        ...market("2027-01"),
        rules: stepped2027,
        rows: Array<PriceRow>(744).fill(["4000", "4000", "deficit"]),
    };
    m.rows[0] = ["7500", "6000", "deficit"]; // steps at the day-ahead limit: open
    m.rows[1] = ["6500", "6500", "balanced"]; // DUY 109(1)(c): balanced SMF=PTF above 6000 allowed
    m.rows[2] = ["6500", "6500", "deficit"]; // non-balanced SMF > 6000 out of range
    m.rows[3] = ["6500", "6500", null]; // missing direction stays a gap + SMF out of range
    m.rows[4] = ["7501", "5000", "deficit"]; // PTF > 7500 out of range
    const values = new Map<number, Energy>([
        [0, ["8", "8", "7"]],
        [1, ["8", "8", "7"]],
        [2, ["8", "8", "7"]],
        [3, ["8", "8", "7"]],
        [4, ["8", "8", "7"]],
    ]);
    const result = calculate(m, assumedPlant, values);
    expect(result.hours[0]!.gaps).toEqual([]);
    // 7500 x 1.05 x 1.06 - 7500, one MWh short.
    expect(result.hours[0]!.cost?.loss.toNumber()).toBe(847.5);
    expect(result.hours[0]!.hourlyKupst?.toNumber()).toBeCloseTo(135, 6);
    expect(result.hours[1]!.gaps).toEqual([]);
    expect(result.hours[1]!.cost).not.toBeNull();
    expect(result.hours[2]!.gaps).toEqual(["smfRange"]);
    expect(result.hours[2]!.hourlyKupst).toBeNull();
    expect(result.hours[3]!.gaps).toEqual(["smfRange", "direction"]);
    expect(result.hours[4]!.gaps).toEqual(["ptfRange"]);
    expect(result.summary.priced).toBe(2);
    expect(result.highest.map((hour) => hour.index)).toEqual([0, 1]);
    // One sum of an open hour and a closed one carries the word.
    expect(result.hours.slice(0, 2).map((h) => h.imbalanceOpen)).toEqual([
        true,
        false,
    ]);
    expect(result.summary.cost?.loss.toNumber()).toBe(
        847.5 + result.hours[1]!.cost!.loss.toNumber(),
    );
    expect(result.summary.open).toBe(true);
    expect(result.days[1]!.summary.open).toBe(false);
    expect(labels("en").status(result)).toBe(
        "The month's imbalance amount is not final",
    );
    const sheet = costSheet(result, "en");
    expect(sheet.facts?.rows).toContainEqual([
        "2027-01 · Subtotal · Deviation from sale (TL) · not final",
        {
            kind: "number",
            value: kurus(result.summary.cost!.loss),
            decimals: 2,
        },
    ]);
    expect(sheet.header.slice(-2)).toEqual(["Missing", "Imbalance status"]);
    expect(sheet.rows[0]!.slice(-2)).toEqual(["", "not final"]);
    expect(sheet.rows[1]!.slice(-2)).toEqual(["", null]);
    const closed = calculate(
        { ...m, rows: Array<PriceRow>(744).fill(["4000", "4000", "deficit"]) },
        assumedPlant,
        new Map([[0, ["8", "8", "7"]]]),
    );
    expect(closed.summary.open).toBe(false);
    expect(costSheet(closed, "en").header.at(-1)).toBe("Missing");
    expect(labels("en").status(closed)).toBe("");
});
