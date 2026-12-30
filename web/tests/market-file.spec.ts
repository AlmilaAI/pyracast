import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import { marketRates } from "@/lib/content/market-file";
import { ruleOn } from "@/lib/market-rules";

type Values = Record<string, [string | null, string]>;

const decision = (firstDay: string, values: Values) => ({
    firstDay,
    sourceId: `decision${firstDay.replaceAll("-", "")}`,
    source: {
        title: "Karar",
        url: "https://www.resmigazete.gov.tr/",
        readOn: "2026-12-30",
    },
    article: "Madde 1",
    isFinal: true,
    values,
});

const file = (...decisions: ReturnType<typeof decision>[]) => ({
    revision: 1,
    checksum: createHash("sha256")
        .update(JSON.stringify(decisions))
        .digest("hex"),
    decisions,
});

const known: Values = {
    "market.priceCeiling": ["4500", "TL/MWh"],
    "imbalance.formula": ["stepped", "choice"],
};

test("a rate of a newer release leaves the known rates in place", () => {
    const newer = {
        ...decision("2027-01-01", {
            "market.priceCeiling": ["7500", "TL/MWh"],
            "market.balancingPriceCeiling": ["6000", "TL/MWh"],
            "kupst.quantity": ["net", "choice"],
            "imbalance.somethingLater": ["3", "a unit of its own"],
        }),
        note: "a field of its own",
    };
    const rates = marketRates(file(decision("2026-01-01", known), newer));

    expect(Object.keys(rates).sort()).toEqual(
        [...Object.keys(known), "market.balancingPriceCeiling"].sort(),
    );
    expect(ruleOn(rates, "market.priceCeiling", "2026-12-31")?.value).toBe(
        4500,
    );
    expect(ruleOn(rates, "market.priceCeiling", "2027-01-01")?.value).toBe(
        7500,
    );
    expect(ruleOn(rates, "imbalance.formula", "2027-01-01")?.formula).toBe(
        "stepped",
    );
});

test("an unknown formula ends the known one, the other rates go on", () => {
    const rates = marketRates(
        file(
            decision("2026-01-01", known),
            decision("2028-01-01", {
                "imbalance.formula": ["later", "choice"],
            }),
        ),
    );

    expect(ruleOn(rates, "imbalance.formula", "2027-12-31")?.formula).toBe(
        "stepped",
    );
    expect(ruleOn(rates, "imbalance.formula", "2028-01-01")).toBeUndefined();
    expect(ruleOn(rates, "market.priceCeiling", "2028-01-01")?.value).toBe(
        4500,
    );
});

test("a known rate that cannot be read refuses the file", () => {
    const refused: [Values, string][] = [
        [{ "balancing.quarterHour": ["15", "min"] }, "Invalid unit"],
        [{ "kupst.coefficient.licensed": ["5", "percent"] }, "Invalid unit"],
        [{ "imbalance.k.deficit": ["6", "count"] }, "Invalid unit"],
        [{ "imbalance.formula": ["stepped", "count"] }, "Invalid unit"],
        [{ "imbalance.k.deficit": ["6", "ratio"] }, "Invalid rate"],
        [{ "market.priceCeiling": ["7.500,00", "TL/MWh"] }, "Invalid rate"],
    ];
    for (const [values, reason] of refused)
        expect(
            () =>
                marketRates(
                    file(
                        decision("2026-01-01", known),
                        decision("2027-01-01", values),
                    ),
                ),
            JSON.stringify(values),
        ).toThrow(reason);
});

test("every rate of the register's own file is known", () => {
    const seed = JSON.parse(
        readFileSync("../src/pyracast/market_rules/migrations/TR.json", "utf8"),
    ) as ReturnType<typeof file>;
    const codes = seed.decisions.flatMap(({ values }) => Object.keys(values));

    expect(Object.keys(marketRates(seed)).sort()).toEqual(
        [...new Set(codes)].sort(),
    );
});

test("a damaged file is refused whole", () => {
    const sound = file(decision("2026-01-01", known));
    const changed = structuredClone(sound);
    changed.decisions[0]!.values["market.priceCeiling"] = ["4600", "TL/MWh"];

    expect(() => marketRates(sound)).not.toThrow();
    expect(() => marketRates(changed)).toThrow("Damaged market register");
});
