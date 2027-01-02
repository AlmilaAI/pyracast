import { existsSync, readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";
import type { Language } from "../src/i18n/language";
import { accuracyClaims } from "../src/features/public-site/home/claims";
import {
    shortfallDay,
    shortfallEquation,
    shortfallHeading,
} from "../src/features/public-site/home/shortfall-cost";
import marketDays from "../src/features/public-site/instruments/market-days.json";
import { readBundle } from "../src/lib/content/store";
import {
    isAccuracyFile,
    type AccuracyFile,
} from "../src/lib/kgup-accuracy-file";
import { ruleOn, type MarketRule } from "../src/lib/market-rules";

const readFile = (name: string) =>
    JSON.parse(readFileSync(name, "utf8")) as AccuracyFile;
/** Invented figures: 10 plants, the model closer at 8. */
const fixture = () => readFile("../tests/fixtures/kgup_accuracy.json");
const published = "src/features/public-site/kgup-accuracy.json";
/** Only of a file that the page would read. */
function claimsOf(file: AccuracyFile, language: Language) {
    expect(isAccuracyFile(file)).toBe(true);
    return accuracyClaims(file, language);
}
const plain = (text: string | null) => text?.replaceAll("\u00a0", " ");

test("the accuracy sentences count what the file holds", () => {
    const file = fixture();
    file.total.yekdem.plan_error_wh = 12_251_000_000;
    const tr = claimsOf(file, "tr");
    const en = claimsOf(file, "en");
    expect(tr.score).toMatch(/^10 lisanslı GES’in 8’inde bugünkü modelimiz/);
    expect(en.score).toMatch(/^At 8 of 10 licensed plants, our current model/);
    // 628.125 against 1,009.375 thousandths of AC power.
    expect([tr.lower, en.lower]).toEqual(["%38 daha az", "38% lower"]);
    // 12,251 + 155 GWh of plan error less 133 + 93 of the model's, in thousandths.
    expect(plain(tr.heading)).toBe("İlk KGÜP’e göre 12 GWh daha az hata");
    expect(plain(en.heading)).toBe("12 GWh less error than the first KGÜP");
    expect([tr.days, en.days]).toEqual([
        "31 günlük karşılaştırma",
        "31-day comparison",
    ]);
    expect(tr.method).toContain(", 10 santralde ilk KGÜP’le");
    expect([tr.everyMonth, en.everyMonth]).toEqual([
        "AC güce göre hata 2 ayın tamamında daha düşük.",
        "Error relative to AC capacity was lower in all 2 months.",
    ]);
    expect(tr.coverage).toEqual([]);
    expect([tr.plants, tr.closer]).toEqual([10, 8]);
});

test("recorded outages are named once the figures take them into account", () => {
    const file = fixture();
    file.recorded_outages = false;
    const without = (["tr", "en"] as const).map(
        (language) => claimsOf(file, language).method,
    );
    expect(without[0]).toMatch(/ Sonraki güncellemeler sayılmadı\.$/);
    expect(without[1]).toMatch(/ Later updates were not counted\.$/);
    file.recorded_outages = true;
    expect(claimsOf(file, "tr").method).toBe(
        `${without[0]} Kayıtlı kesintiler hesaba katıldı.`,
    );
    expect(claimsOf(file, "en").method).toBe(
        `${without[1]} Recorded outages were taken into account.`,
    );
});

test("a sentence the new figures no longer carry leaves the page", () => {
    const worse = fixture();
    for (const sums of [
        worse.total.yekdem,
        worse.total.other,
        ...worse.months.flatMap(({ yekdem, other }) => [yekdem, other]),
    ]) {
        [sums.model_error_wh, sums.plan_error_wh] = [
            sums.plan_error_wh,
            sums.model_error_wh,
        ];
        [sums.model_error_shares, sums.plan_error_shares] = [
            sums.plan_error_shares,
            sums.model_error_shares,
        ];
    }
    for (const language of ["tr", "en"] as const) {
        const { lower, everyMonth, heading } = claimsOf(worse, language);
        expect(lower).toBeNull();
        expect(everyMonth).toBeNull();
        expect(heading).toBe(
            language === "tr"
                ? "Gündüz saatlerinde ortalama hata"
                : "Average error in daylight hours",
        );
    }
    const oneMonth = fixture();
    oneMonth.months[1]!.yekdem.model_error_shares = 2;
    expect(claimsOf(oneMonth, "tr").everyMonth).toBeNull();
    expect(claimsOf(oneMonth, "tr").lower).toBe("%38 daha az");
});

test("months with fewer plants are named and the last plant leaves no silver panel", () => {
    const file = fixture();
    file.total.other.plants = 7;
    file.months[1]!.other.plants = 7;
    expect(claimsOf(file, "tr").coverage).toEqual(["Mayıs 10 santral"]);
    expect(claimsOf(file, "en").coverage).toEqual(["May 10 plants"]);
    expect(claimsOf(file, "en").field.label).toBe(
        "One panel per licensed plant. The first KGÜP was closer on silver.",
    );
    file.total.yekdem.model_closer = 5;
    file.total.other.model_closer = 7;
    expect(claimsOf(file, "en").field.label).toBe(
        "One panel per licensed plant.",
    );
});

test("a month the file lacks is neither named nor counted", () => {
    const file = fixture();
    const sums = file.months[0]!.yekdem;
    const month = (name: string, days: number) => ({
        month: name,
        first_day: `${name}-01`,
        last_day: `${name}-${days}`,
        yekdem: sums,
        other: sums,
    });
    const all = [
        month("2099-03", 31),
        month("2099-04", 30),
        month("2099-05", 31),
        month("2099-06", 30),
    ];
    file.total.first_day = "2099-03-01";
    file.total.other.plants = 6;
    file.months = all;
    expect(claimsOf(file, "tr").coverage).toEqual(["Mart–Haziran 10 santral"]);
    expect(claimsOf(file, "en").days).toBe("122-day comparison");
    file.months = all.filter((entry) => entry.month !== "2099-05");
    expect(claimsOf(file, "tr").coverage).toEqual([
        "Mart–Nisan 10 santral",
        "Haziran 10 santral",
    ]);
    expect(claimsOf(file, "en").coverage).toEqual([
        "March–April 10 plants",
        "June 10 plants",
    ]);
    expect(claimsOf(file, "en").days).toBe("91-day comparison");
    expect(claimsOf(file, "tr").days).toBe("91 günlük karşılaştırma");
});

if (existsSync(published))
    test("the sentences about the published file follow its figures", () => {
        const file = readFile(published);
        const claims = claimsOf(file, "tr");
        const { yekdem, other } = file.total;
        const both = (key: keyof typeof yekdem) => yekdem[key] + other[key];
        expect(claims.plants).toBe(both("plants"));
        expect(claims.closer).toBe(both("model_closer"));
        const lower = Math.round(
            100 * (1 - both("model_error_shares") / both("plan_error_shares")),
        );
        expect(claims.lower).toBe(lower > 0 ? `%${lower} daha az` : null);
        const gwh = Math.round(
            (both("plan_error_wh") - both("model_error_wh")) / 1e9,
        );
        expect(plain(claims.heading)).toBe(
            gwh > 0
                ? `İlk KGÜP’e göre ${new Intl.NumberFormat("tr").format(gwh)} GWh daha az hata`
                : "Gündüz saatlerinde ortalama hata",
        );
        const everyMonth = file.months.every(
            (month) =>
                month.yekdem.model_error_shares +
                    month.other.model_error_shares <
                month.yekdem.plan_error_shares + month.other.plan_error_shares,
        );
        expect(claims.everyMonth !== null).toBe(everyMonth);
    });

test("the shortfall example is settled by the rules of its day", () => {
    const { rules } = readBundle().ruleData;
    const example = shortfallDay(rules)!;
    expect(example.day).toBe("2026-11-23");
    const prices = marketDays.days[example.day as "2026-11-23"];
    for (const { hour, cost } of example.hours) {
        const [ptf, smf, direction] = prices[
            hour - marketDays.period.firstHour
        ] as [number, number, number];
        // The dearer price times 1.06 in a short system, 1.03 otherwise, less the price of the sale.
        const k = direction === 1 ? 1.06 : 1.03;
        expect(cost, `${hour}:00`).toBeCloseTo(Math.max(ptf, smf) * k - ptf, 2);
    }
    expect(shortfallHeading(example, "tr")).toEqual([
        "23 Kasım 2026’da",
        "1 MWh eksik.",
        "12:00’de 5 TL,",
        "15:00’te 3.266 TL.",
    ]);
    expect(shortfallHeading(example, "en")).toEqual([
        "On 23 November 2026,",
        "1 MWh short.",
        "5 TL at noon,",
        "3,266 TL at 15:00.",
    ]);
    // 3 of 4 MWh is 0.68 MWh beyond the 8% tolerance, at 5% of the dearer price.
    expect(example.charges.planned).toBeCloseTo(0.68 * 0.05 * 3600, 2);
    expect(example.charges.revised).toBe(0);
    expect(shortfallDay({})).toBeNull();
});

test("a day with an hour that has no price rule is no example", () => {
    const { rules } = readBundle().ruleData;
    const without = (direction: string) =>
        shortfallDay({
            ...rules,
            [`imbalance.k.${direction}`]: [
                {
                    ...rules[`imbalance.k.${direction}`]![0],
                    validFrom: "2999-01-01",
                },
            ],
        });
    const directions = { deficit: 1, balanced: 0, surplus: -1 };
    for (const [direction, sign] of Object.entries(directions)) {
        const example = without(direction);
        if (!example) continue;
        const prices = marketDays.days[example.day as "2026-11-23"];
        expect(example.hours).toHaveLength(prices.length);
        expect(
            prices.map(([, , system]) => system),
            direction,
        ).not.toContain(sign);
    }
    expect(without("deficit")?.day).not.toBe("2026-11-23");
});

test("a day with an hour whose amount the rules leave open is no example", () => {
    const { rules } = readBundle().ruleData;
    const later = {
        ...rules,
        "imbalance.k.deficit": [
            {
                ...ruleOn(rules, "imbalance.k.deficit", "2026-12-09")!,
                validFrom: "2026-12-06",
                validUntil: "2026-12-21",
            },
        ] as [MarketRule],
    };
    const dearest = (book: typeof rules) => {
        const { day, hours } = shortfallDay(book)!;
        const prices = marketDays.days[day as "2026-12-09"];
        expect(hours).toHaveLength(prices.length);
        return { day, highest: Math.max(...prices.map(([ptf]) => ptf!)) };
    };
    expect(dearest(later)).toEqual({ day: "2026-12-09", highest: 4500 });
    // Until the formula is final nobody knows what a shortfall costs at the price ceiling.
    const open = dearest({
        ...later,
        "imbalance.formula": rules["imbalance.formula"]!.map((rule) => ({
            ...rule,
            isFinal: false,
        })) as [MarketRule],
    });
    expect(open.highest).toBeLessThan(4500);
    // 1 January 2027 has 0 TL hours whose amount is open under the provisional 2027 rules.
    const only2027 = {
        ...rules,
        "imbalance.formula": [
            {
                ...ruleOn(rules, "imbalance.formula", "2027-01-01")!,
                validFrom: "2027-01-01",
            },
        ] as [MarketRule],
    };
    expect(shortfallDay(only2027)).toBeNull();
});

test("the printed equation of the cost is true at any rate", () => {
    const { rules } = readBundle().ruleData;
    for (const rate of [0.06, 0.065, 0.0625, 0.1]) {
        const at = (direction: string) =>
            rules[`imbalance.k.${direction}`]!.map((rule) => ({
                ...rule,
                value: rate,
            })) as [MarketRule];
        const example = shortfallDay({
            ...rules,
            "imbalance.k.deficit": at("deficit"),
            "imbalance.k.surplus": at("surplus"),
            "imbalance.k.balanced": at("balanced"),
        })!;
        const printed = shortfallEquation(example, "en");
        const [base, factor, sale, cost] = printed
            .replaceAll(",", "")
            .match(/[\d.]+/g)!
            .map(Number);
        expect(printed).toMatch(/^[\d,.]+ × [\d.]+ − [\d,.]+ = [\d,.]+ TL$/);
        expect(factor, printed).toBe(1 + rate);
        expect(base! * factor! - sale!, printed).toBeCloseTo(cost!, 2);
        expect(shortfallEquation(example, "tr")).toContain(
            ` × ${String(1 + rate).replace(".", ",")} − `,
        );
    }
});
