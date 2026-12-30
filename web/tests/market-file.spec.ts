import { createHash } from "node:crypto";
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

    expect(Object.keys(rates).sort()).toEqual(Object.keys(known).sort());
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

test("a rate that cannot be read ends on its first day, the others go on", () => {
    const unreadable: Values = {
        "imbalance.formula": ["later", "choice"],
        "market.priceCeiling": ["7500", "EUR/MWh"],
        "market.priceFloor": ["1.000,00", "TL/MWh"],
        "imbalance.k.deficit": ["6", "ratio"],
    };
    const rates = marketRates(
        file(
            decision("2026-01-01", {
                ...known,
                "market.priceFloor": ["0", "TL/MWh"],
                "imbalance.k.deficit": ["0.06", "ratio"],
                "imbalance.l.deficit": ["0.03", "ratio"],
            }),
            decision("2028-01-01", unreadable),
        ),
    );

    for (const code of Object.keys(unreadable)) {
        expect(ruleOn(rates, code, "2027-12-31"), code).toBeDefined();
        expect(ruleOn(rates, code, "2028-01-01"), code).toBeUndefined();
    }
    expect(ruleOn(rates, "imbalance.l.deficit", "2028-01-01")?.value).toBe(
        0.03,
    );
});

test("a damaged file is refused whole", () => {
    const sound = file(decision("2026-01-01", known));
    const changed = structuredClone(sound);
    changed.decisions[0]!.values["market.priceCeiling"] = ["4600", "TL/MWh"];

    expect(() => marketRates(sound)).not.toThrow();
    expect(() => marketRates(changed)).toThrow("Damaged market register");
});
