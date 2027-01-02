import {
    existsSync,
    mkdtempSync,
    readdirSync,
    readFileSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import type { Page } from "@playwright/test";
import {
    isAccuracyFile,
    type AccuracyFile,
    type AccuracySums,
} from "../src/lib/kgup-accuracy-file";
import {
    makeTempReleaseRoot,
    turkishMethodArticles,
    withLiveServer,
} from "./support/live-server";
import { inPartOf, partOf } from "../src/lib/format/turkish-number";
import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";

const paths = {
    tr: "/tr/kgup-tahmini-dogrulugu/",
    en: "/kgup-forecast-accuracy/",
} as const;
const methodPages = {
    tr: "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/",
    en: "/how-we-measure-forecasts/",
} as const;
const languages = ["tr", "en"] as const;
// Invented numbers of an invented year, which no image holds.
const fixture = "../tests/fixtures/kgup_accuracy.json";
// Absent until the page opens.
const published = "src/features/public-site/kgup-accuracy.json";
const open = { PYRACAST_KGUP_ACCURACY: fixture };

type Sums = AccuracySums;
type Period = AccuracyFile["months"][number] | AccuracyFile["total"];
const readFile = (name: string) =>
    JSON.parse(readFileSync(name, "utf8")) as AccuracyFile;
const groups = ["yekdem", "other", "all"] as const;
type Group = (typeof groups)[number];

const partsOf = <T>(period: { yekdem: T; other: T }, group: Group): T[] =>
    group === "all" ? [period.yekdem, period.other] : [period[group]];

/** Every percentage of one group in one period, counted here from the sums in the file. */
function percentages(period: Period, group: Group): number[] {
    const parts = partsOf(period, group);
    const sum = (key: keyof Sums) =>
        parts.reduce((total, part) => total + part[key], 0);
    return [
        (100 * sum("model_error_shares")) / sum("plants"),
        (100 * sum("plan_error_shares")) / sum("plants"),
        (100 * sum("model_error_wh")) / sum("output_wh"),
        (100 * sum("plan_error_wh")) / sum("output_wh"),
    ];
}

const plantsOf = (period: Period, group: Group) =>
    partsOf(period, group).reduce((total, { plants }) => total + plants, 0);

function shown(language: (typeof languages)[number], percent: number): string {
    const text = percent.toFixed(2);
    return language === "tr" ? `%${text.replace(".", ",")}` : `${text}%`;
}

const wideTo = (page: Page) =>
    page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );

function builtClientFiles(): string[] {
    const root = path.join(process.env.NEXT_DIST_DIR ?? ".next", "static");
    return readdirSync(root, { recursive: true, encoding: "utf8" })
        .filter((name) => /\.(?:js|css|json|txt)$/.test(name))
        .map((name) => path.join(root, name));
}

for (const [name, settings] of Object.entries({
    unset: { PYRACAST_KGUP_ACCURACY: "" },
    "file missing": { PYRACAST_KGUP_ACCURACY: "src/no-such-file.json" },
    "file unreadable": { PYRACAST_KGUP_ACCURACY: "next.config.ts" },
    "file of another shape": { PYRACAST_KGUP_ACCURACY: "package.json" },
}))
    test(`the closed accuracy page is a plain 404 without links or figures: ${name}`, async () => {
        const root = makeTempReleaseRoot(turkishMethodArticles());
        await withLiveServer(
            root,
            async (origin, printed) => {
                for (const language of languages)
                    for (const [suffix, headers] of [
                        ["", {}],
                        ["?language=en", {}],
                        ["?language=tr", {}],
                        ["", { RSC: "1" }],
                    ] as const)
                        for (const address of [
                            paths[language],
                            paths[language].slice(0, -1),
                        ]) {
                            const response = await fetch(
                                `${origin}${address}${suffix}`,
                                { headers, redirect: "manual" },
                            );
                            const label = `${address}${suffix}`;
                            expect(response.status, label).toBe(404);
                            expect(
                                response.headers.get("cache-control"),
                                label,
                            ).toMatch(/^private,.* no-store/);
                            expect(
                                response.headers.get("x-robots-tag"),
                                label,
                            ).toBe("noindex, nofollow");
                            const body = await response.text();
                            expect(body, label).not.toContain("accuracy-");
                            if ("RSC" in headers) continue;
                            expect(body, label).toContain(
                                `<html lang="${language}"`,
                            );
                            expect(body, label).toContain(
                                language === "tr"
                                    ? "<h1>Sayfa bulunamadı</h1>"
                                    : "<h1>Page not found</h1>",
                            );
                        }
                for (const address of [
                    "/sitemap.xml",
                    "/",
                    "/tr/",
                    ...Object.values(methodPages),
                ]) {
                    const response = await fetch(origin + address, {
                        headers: { "Accept-Language": "en" },
                    });
                    expect(response.status, address).toBe(200);
                    const body = await response.text();
                    for (const path of Object.values(paths))
                        expect(body, address).not.toContain(path);
                }
                expect(
                    printed().match(/accuracy page stays closed/g) ?? [],
                    printed(),
                ).toHaveLength(name === "unset" ? 0 : 1);
            },
            settings,
        );
    });

/** The content once without each of its fields, and once with each of them made null. */
function* damaged(content: object): Generator<unknown> {
    for (const [name, value] of Object.entries(content)) {
        yield { ...content, [name]: undefined };
        yield { ...content, [name]: null };
        if (typeof value === "object")
            for (const part of damaged(value as object))
                yield Array.isArray(content)
                    ? content.with(Number(name), part)
                    : { ...content, [name]: part };
    }
}

test("one missing or wrong value makes the accuracy file a wrong file", () => {
    const whole = readFile(fixture);
    expect(isAccuracyFile(whole)).toBe(true);
    // The page shows none of these three, so the file may lack them.
    const unread = ["method", "plant_days", "daylight_hours"];
    const file = Object.fromEntries(
        Object.entries(whole).filter(([name]) => !unread.includes(name)),
    ) as AccuracyFile;
    expect(isAccuracyFile(file)).toBe(true);
    const [first, second] = file.months;
    const inTotal = (sums: object) => ({
        ...file,
        total: { ...file.total, other: { ...file.total.other, ...sums } },
    });
    const wrong = [
        ...damaged(file),
        { ...file, months: [] },
        { ...file, months: [second, first] },
        { ...file, months: [{ ...first, month: "2099-04" }, second] },
        { ...file, months: [{ ...first, first_day: "2099-05-30" }, second] },
        { ...file, after_prices: "yes" },
        { ...file, calculated_on: "1 Temmuz 2099" },
        { ...file, calculated_on: "2099-13-01" },
        { ...file, calculated_on: "2099-06-31" },
        { ...file, total: { ...file.total, last_day: "2099-05-30" } },
        { ...file, output_in_the_dark: { plants: 0, days: 1 } },
        { ...file, output_in_the_dark: { plants: 1, days: 0 } },
        { ...file, output_in_the_dark: { plants: 2, days: 1 } },
        inTotal({ plants: 4 }),
        inTotal({ model_closer: 4.5 }),
        inTotal({ model_closer: 6 }),
        inTotal({ output_wh: 0.5 }),
        inTotal({ model_error_shares: 0 }),
        // Percent instead of shares.
        inTotal({ plan_error_shares: 60 }),
    ];
    expect(wrong.length).toBeGreaterThan(90);
    for (const content of wrong)
        expect(isAccuracyFile(content), JSON.stringify(content)).toBe(false);
});

test("no file for the browser holds the accuracy figures or their page", () => {
    const files = builtClientFiles();
    expect(files.length).toBeGreaterThan(0);
    for (const name of files) {
        const text = readFileSync(name, "utf8");
        expect(text, name).not.toContain("model_error_shares");
        expect(text, name).not.toContain("Bugünkü modelimiz");
    }
});

test("one setting opens both languages, their search entries and the method links", async () => {
    const root = makeTempReleaseRoot(turkishMethodArticles());
    await withLiveServer(
        root,
        async (origin) => {
            const get = (address: string) =>
                fetch(origin + address, { redirect: "manual" });
            const sitemap = await (await get("/sitemap.xml")).text();
            for (const language of languages) {
                const address = paths[language];
                const other = language === "tr" ? "en" : "tr";
                const slash = await get(`${address.slice(0, -1)}?from=test`);
                expect(slash.status).toBe(308);
                expect(slash.headers.get("location")).toBe(
                    `${address}?from=test`,
                );
                const choice = await get(`${address}?language=${other}`);
                expect(choice.status).toBe(307);
                expect(choice.headers.get("location")).toBe(paths[other]);

                const response = await get(address);
                expect(response.status).toBe(200);
                expect(response.headers.get("cache-control")).toBe(
                    "private, no-store",
                );
                expect(response.headers.get("x-robots-tag")).toBeNull();
                const html = await response.text();
                expect(html).toContain(`<html lang="${language}"`);
                expect(html).toContain('content="index, follow"');
                expect(html).toContain(
                    `<link rel="canonical" href="https://pyracast.app${address}"`,
                );
                const [, data] =
                    html.match(
                        /<script type="application\/ld\+json"[^>]*>(.*?)<\/script>/s,
                    ) ?? [];
                const { total } = readFile(fixture);
                expect(JSON.parse(data!)).toMatchObject({
                    "@type": "Dataset",
                    description: expect.stringContaining("Pyracast"),
                    url: `https://pyracast.app${address}`,
                    temporalCoverage: `${total.first_day}/${total.last_day}`,
                    spatialCoverage: { "@type": "Place", name: "Türkiye" },
                    creator: { name: "Pyracast" },
                });
                for (const [code, target] of [
                    ["tr", paths.tr],
                    ["en", paths.en],
                    ["x-default", paths.en],
                ] as const) {
                    expect(html).toContain(
                        `hrefLang="${code}" href="https://pyracast.app${target}"`,
                    );
                    expect(sitemap).toContain(
                        `hreflang="${code}" href="https://pyracast.app${target}"`,
                    );
                }
                expect(sitemap).toContain(
                    `<loc>https://pyracast.app${address}</loc>`,
                );
                const home = await (
                    await get(language === "tr" ? "/tr/" : "/")
                ).text();
                expect(home.split(`href="${address}"`)).toHaveLength(2);
                expect(home).toMatch(
                    language === "tr"
                        ? /10 lisanslı GES’in 8’inde bugünkü modelimiz/
                        : /At 8 of 10 licensed plants, our current model/,
                );
                const method = await (await get(methodPages[language])).text();
                expect(method.split(`href="${address}"`)).toHaveLength(2);
                expect(method).not.toContain(`href="${paths[other]}"`);
            }
            const feed = await (await get("/tr/rehber/feed.xml")).text();
            expect(feed).not.toContain(paths.tr);
        },
        open,
    );
});

for (const name of [fixture, published].filter((name) => existsSync(name)))
    test(`every rendered accuracy figure follows from the sums in ${name}`, async ({
        page,
    }) => {
        const file = readFile(name);
        await withLiveServer(
            makeTempReleaseRoot(),
            async (origin) => {
                for (const language of languages) {
                    await page.goto(origin + paths[language]);
                    const result = page.locator(
                        'section[aria-labelledby="accuracy-result"]',
                    );
                    for (const group of groups) {
                        const percents = percentages(file.total, group);
                        const closer = `${partsOf(file.total, group).reduce((sum, part) => sum + part.model_closer, 0)}/${plantsOf(file.total, group)}`;
                        const change = (model: number, plan: number) => {
                            const points = Math.round((model / plan - 1) * 100);
                            const sign =
                                points > 0 ? "+" : points < 0 ? "-" : "";
                            return language === "tr"
                                ? `${sign}%${Math.abs(points)}`
                                : `${sign}${Math.abs(points)}%`;
                        };
                        const cells = (measure: string) =>
                            result
                                .locator(
                                    `tbody[data-measure="${measure}"] tr[data-group="${group}"] td`,
                                )
                                .allInnerTexts()
                                .then((texts) =>
                                    texts.map((text) => text.split(/\s*\n\s*/)),
                                );
                        // A share of AC power is a tenth as many MWh in each hour of a 10 MW plant.
                        expect(await cells("ofAcPower")).toEqual([
                            ...percents.slice(0, 2).map((value) => {
                                const energy = (value / 10).toFixed(2);
                                return [
                                    shown(language, value),
                                    `${language === "tr" ? energy.replace(".", ",") : energy} MWh`,
                                ];
                            }),
                            [closer, change(percents[0]!, percents[1]!)],
                        ]);
                        expect(await cells("ofOutput")).toEqual([
                            ...percents
                                .slice(2)
                                .map((value) => [shown(language, value)]),
                            [closer, change(percents[2]!, percents[3]!)],
                        ]);

                        const panel = page.locator(
                            `section[aria-labelledby="accuracy-monthly-${group}"]`,
                        );
                        expect(
                            await panel
                                .locator("tbody tr")
                                .evaluateAll((rows) =>
                                    rows.map((row) =>
                                        [...row.querySelectorAll("td")].map(
                                            ({ textContent }) => textContent,
                                        ),
                                    ),
                                ),
                        ).toEqual(
                            file.months.map((month) => [
                                `${plantsOf(month, group)}`,
                                ...percentages(month, group).map((value) =>
                                    shown(language, value),
                                ),
                            ]),
                        );

                        const plot = await panel
                            .locator('svg[role="img"]')
                            .evaluate((svg) => {
                                const ticks = [
                                    ...svg.querySelectorAll<SVGGElement>(
                                        "[data-tick]",
                                    ),
                                ].map((tick) => ({
                                    value: Number(tick.dataset.tick),
                                    y: Number(
                                        tick
                                            .querySelector("line")!
                                            .getAttribute("y1"),
                                    ),
                                }));
                                const zero = ticks[0]!;
                                const top = ticks.at(-1)!;
                                const middles = (series: string) =>
                                    [
                                        ...svg.querySelectorAll(
                                            `[data-series="${series}"] > :is(circle, rect)`,
                                        ),
                                    ].map((mark) => {
                                        const at = (name: string) =>
                                            Number(mark.getAttribute(name));
                                        const y =
                                            mark.localName === "circle"
                                                ? at("cy")
                                                : at("y") + at("height") / 2;
                                        return (
                                            ((y - zero.y) / (top.y - zero.y)) *
                                            top.value
                                        );
                                    });
                                return {
                                    top: top.value,
                                    model: middles("model"),
                                    plan: middles("plan"),
                                };
                            });
                        for (const [index, name] of [
                            [0, "model"],
                            [1, "plan"],
                        ] as const) {
                            const expected = file.months.map(
                                (month) => percentages(month, group)[index]!,
                            );
                            expect(plot[name]).toHaveLength(expected.length);
                            for (const [place, value] of expected.entries()) {
                                expect(plot[name][place]).toBeCloseTo(value, 3);
                                expect(value).toBeLessThanOrEqual(plot.top);
                            }
                        }
                    }
                    const compared = plantsOf(file.total, "all");
                    const scope = result
                        .locator("div", {
                            has: page.locator("dt", {
                                hasText:
                                    language === "tr" ? "Santraller" : "Plants",
                            }),
                        })
                        .locator("dd");
                    await expect(scope).toContainText(
                        language === "tr"
                            ? `${file.plants_with_public_output} lisanslı güneş santralinden verisi ve ilk KGÜP'ü karşılaştırmaya yeten ${partOf(compared)}, toplayıcıların`
                            : `${compared} of the ${file.plants_with_public_output} licensed solar plants`,
                    );
                    const closer = partsOf(file.total, "all").reduce(
                        (sum, part) => sum + part.model_closer,
                        0,
                    );
                    await expect(page.locator("h1")).toHaveText(
                        language === "tr"
                            ? `Modelimiz ${compared} santralin ${inPartOf(closer)} üretime ilk KGÜP'ten daha yakın.`
                            : `At ${closer} of ${compared} plants, our model is closer to output than the first KGÜP.`,
                    );
                    if (file.days) {
                        await page.setViewportSize({ width: 390, height: 844 });
                        const list = page.locator(
                            '[aria-labelledby="accuracy-daily"] details',
                        );
                        await list.locator("summary").click();
                        await expect(
                            list.locator("tbody td:first-of-type"),
                        ).toHaveText(
                            file.days.map((day) => String(day.plants)),
                        );
                        expect(
                            await list.evaluate(
                                (el) => el.scrollWidth - el.clientWidth,
                            ),
                        ).toBe(0);
                    }
                    await page.setViewportSize({ width: 320, height: 640 });
                    expect(await wideTo(page), language).toBeLessThanOrEqual(0);
                    await page.setViewportSize({ width: 1280, height: 720 });
                }
            },
            { PYRACAST_KGUP_ACCURACY: name },
        );
    });

/** Runs the build with an accuracy file of this content. */
async function withAccuracyFile(
    content: AccuracyFile,
    fn: (origin: string) => Promise<void>,
) {
    const folder = mkdtempSync(path.join(os.tmpdir(), "pyracast-accuracy-"));
    const name = path.join(folder, "figures.json");
    writeFileSync(name, JSON.stringify(content));
    try {
        const root = makeTempReleaseRoot(turkishMethodArticles());
        await withLiveServer(root, fn, {
            PYRACAST_KGUP_ACCURACY: name,
        });
    } finally {
        rmSync(folder, { recursive: true });
    }
}

test("Turkish counts carry the ending of the spoken number", () => {
    expect([0, 1, 2, 3, 4, 5, 6, 7, 8, 9].map(inPartOf)).toEqual([
        "0'ında",
        "1'inde",
        "2'sinde",
        "3'ünde",
        "4'ünde",
        "5'inde",
        "6'sında",
        "7'sinde",
        "8'inde",
        "9'unda",
    ]);
    expect(
        [10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 48, 49].map(partOf),
    ).toEqual([
        "10'u",
        "20'si",
        "30'u",
        "40'ı",
        "50'si",
        "60'ı",
        "70'i",
        "80'i",
        "90'ı",
        "100'ü",
        "48'i",
        "49'u",
    ]);
});

test("where the model is further away the table says so", async ({ page }) => {
    const file = readFile(fixture);
    const { other } = file.total;
    other.model_error_wh = 1.25 * other.plan_error_wh;
    other.model_error_shares = 1.5 * other.plan_error_shares;
    await withAccuracyFile(file, async (origin) => {
        for (const language of languages) {
            await page.goto(origin + paths[language]);
            const last = (measure: string) =>
                page.locator(
                    `[data-measure="${measure}"] [data-group="other"] td:last-child span`,
                );
            await expect(last("ofAcPower")).toHaveText(
                language === "tr" ? "+%50" : "+50%",
            );
            await expect(last("ofOutput")).toHaveText(
                language === "tr" ? "+%25" : "+25%",
            );
        }
    });
});

test("without any output there is no share of it, only a dash", async ({
    page,
}) => {
    const file = readFile(fixture);
    const [still] = file.months;
    for (const sums of [file.total.other, still!.yekdem, still!.other])
        sums.output_wh = 0;
    await withAccuracyFile(file, async (origin) => {
        for (const language of languages) {
            await page.goto(origin + paths[language]);
            const main = page.locator("main");
            await expect(main).not.toContainText(/∞|NaN/);
            await expect(
                main.locator(
                    '[data-measure="ofOutput"] [data-group="other"] td',
                ),
            ).toHaveText(["—", "—", "4/5"]);
            for (const group of groups) {
                const cells = main.locator(
                    `section[data-group="${group}"] [data-month="${still!.month}"] td`,
                );
                await expect(cells.nth(3)).toHaveText("—");
                await expect(cells.nth(4)).toHaveText("—");
                await expect(cells.nth(1)).toHaveText(/\d/);
            }
        }
    });
});

const ofModel = {
    tr: "Bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleri ve önceki günlerin üretimiyle hesaplandı.",
    en: "What would our current model have forecast had it been running that day? Calculated from the previous day's weather forecasts and the output of earlier days.",
};
const ofPlan = {
    tr: "Santral için bildirilen ilk üretim programı. Sonraki güncellemeler sayılmadı.",
    en: "The first production plan filed for the plant. Later updates were not counted.",
};
const flagged = {
    after_prices: {
        tr: "KGÜP'ün son saatinden önceki son tahmin.",
        en: "The last forecast before the KGÜP deadline.",
    },
    low_price_stops: {
        tr: "Modelimiz, piyasa fiyatından satan santralin hangi fiyatta durduğunu öğrenir. KGÜP saatinden önce açıklanan kesin fiyat bu düzeye inerse o saatleri sıfır tahmin eder.",
        en: "For a plant that sells at the market price, our model learns at which price it stops. When the final price is out before the KGÜP deadline and falls to that level, it forecasts zero for those hours.",
    },
    recorded_outages: {
        tr: "Kayıtlı kesintiler hesaba katıldı.",
        en: "Recorded outages were taken into account.",
    },
};

for (const holds of [true, false])
    test(`what the figures are stands beside them in the same size, each fact ${holds}`, async ({
        page,
    }) => {
        const facts = {
            ...readFile(fixture),
            after_prices: holds,
            low_price_stops: holds,
            recorded_outages: holds,
        };
        await withAccuracyFile(facts, async (origin) => {
            for (const language of languages) {
                await page.goto(origin + paths[language]);
                const main = page.locator("main");
                await expect(main.locator("p").first()).toHaveText(
                    language === "tr"
                        ? "Lisanslı güneş santrali işleten şirketler için"
                        : "For companies operating licensed solar plants in Türkiye",
                );
                const result = page.locator(
                    'section[aria-labelledby="accuracy-result"]',
                );
                await expect(result).toContainText(ofModel[language]);
                await expect(result).toContainText(ofPlan[language]);
                for (const text of Object.values(flagged))
                    expect(
                        (await result.textContent())!.includes(text[language]),
                    ).toBe(holds);
                await expect(result.locator("details")).toHaveCount(0);
                const sizes = await result
                    .locator("dt, dd, th, td, th > *, td > *")
                    .evaluateAll((elements) => [
                        ...new Set(
                            elements.map(
                                (element) => getComputedStyle(element).fontSize,
                            ),
                        ),
                    ]);
                expect(sizes).toHaveLength(1);
                await expect(result.locator("tr[data-group]")).toHaveCount(6);
                const links = main.locator("a");
                expect(
                    await links.evaluateAll((all) =>
                        all.map((link) => link.getAttribute("href")),
                    ),
                ).toEqual([
                    language === "tr"
                        ? "/tr/proof-request/"
                        : "/proof-request/",
                    methodPages[language],
                ]);
            }
        });
    });

test("the accuracy page works without scripts, by keyboard, on a phone, enlarged and on paper", async ({
    browser,
}) => {
    await withLiveServer(
        makeTempReleaseRoot(),
        async (origin) => {
            const context = await browser.newContext({
                javaScriptEnabled: false,
                viewport: { width: 390, height: 844 },
            });
            try {
                const page = await context.newPage();
                for (const language of languages) {
                    await page.goto(origin + paths[language]);
                    const panel = (group: Group) =>
                        page.locator(
                            `section[aria-labelledby="accuracy-monthly-${group}"]`,
                        );
                    const totals = page.locator("[data-measure] [data-group]");
                    const only = async (group: Group) => {
                        for (const name of groups)
                            await expect(panel(name)).toBeVisible({
                                visible: name === group,
                            });
                        await expect(totals).toHaveCount(6);
                        for (const total of await totals.all())
                            await expect(total).toBeVisible();
                    };
                    const choice = page.getByRole("group", {
                        name: language === "tr" ? "Santraller" : "Plants",
                    });
                    await expect(
                        choice.getByRole("radio", { name: "YEKDEM" }),
                    ).toBeChecked();
                    await only("yekdem");
                    await choice.getByRole("radio", { name: "YEKDEM" }).focus();
                    await page.keyboard.press("ArrowDown");
                    await only("other");
                    await page.keyboard.press("ArrowDown");
                    await only("all");

                    for (const [width, height] of [
                        [1280, 900],
                        [640, 450],
                        [390, 844],
                        [320, 640],
                    ] as const) {
                        await page.setViewportSize({ width, height });
                        expect(
                            await wideTo(page),
                            `${language} ${width}`,
                        ).toBeLessThanOrEqual(0);
                    }
                    await page.setViewportSize({ width: 390, height: 844 });

                    await page.emulateMedia({ media: "print" });
                    for (const name of groups) {
                        await expect(panel(name)).toBeVisible();
                        await expect(
                            panel(name).getByRole("heading"),
                        ).toBeVisible();
                    }
                    await expect(page.locator("main fieldset")).toBeHidden();
                    await page.emulateMedia({ media: "screen" });
                }
            } finally {
                await context.close();
            }
        },
        open,
    );
});

test("the accuracy page has no accessibility violation", async ({ page }) => {
    await withLiveServer(
        makeTempReleaseRoot(),
        async (origin) => {
            for (const language of languages) {
                await page.goto(origin + paths[language]);
                expect(await accessibilityViolations(page)).toEqual([]);
            }
        },
        open,
    );
});

function withDays() {
    const file = readFile(fixture);
    // One tie, one day for the plan and 29 for the model. Same monthly sums.
    const days = Array.from({ length: 31 }, (_, i) => ({
        day: i ? `2099-06-${String(i).padStart(2, "0")}` : "2099-05-31",
        plants: 10,
        output_wh: (i ? 68 : 76) * 1e6,
        model_error_wh: (i ? 7 : 16) * 1e6,
        plan_error_wh: (i === 0 ? 16 : i === 1 ? 5 : i === 2 ? 21 : 13) * 1e6,
    }));
    // On these days the displayed errors differ by one more MWh than the rounded gap.
    days[1]!.model_error_wh -= 499_000;
    days[1]!.plan_error_wh += 499_000;
    days[2]!.model_error_wh += 499_000;
    days[2]!.plan_error_wh -= 499_000;
    days[1]!.output_wh -= 500_000;
    days[2]!.output_wh += 500_000;
    return { ...file, days };
}

test("daily rows are optional, ordered, anonymous and reconcile with months and totals", () => {
    const file = withDays();
    expect(isAccuracyFile(readFile(fixture))).toBe(true);
    expect(isAccuracyFile(file)).toBe(true);
    const { days } = file;
    for (const broken of [
        null,
        [],
        days.slice(1),
        days.toReversed(),
        days.with(2, days[1]!),
        ...[
            { plants: 4 },
            { plants: 11 },
            { day: "2099-06-31" },
            { plant: 1 },
            { output_wh: 0 },
            { model_error_wh: -1 },
            { plan_error_wh: 1.5 },
        ].map((change) => days.with(1, { ...days[1]!, ...change })),
    ])
        expect(isAccuracyFile({ ...file, days: broken })).toBe(false);
    file.months[0]!.other.output_wh++;
    file.months[1]!.other.output_wh--;
    expect(isAccuracyFile(file)).toBe(false);
    file.months = readFile(fixture).months;
    file.total.yekdem.plan_error_wh++;
    expect(isAccuracyFile(file)).toBe(false);
});

test("the comparison still works with a file without days", async ({
    page,
}) => {
    const file = readFile(fixture);
    file.total.other.plan_error_wh += 59e9;
    await withAccuracyFile(file, async (origin) => {
        for (const language of languages) {
            await page.goto(origin + paths[language]);
            await expect(page.locator("#accuracy-daily")).toHaveText(
                language === "tr" ? "59 GWh daha az hata" : "59 GWh less error",
            );
            await expect(page.locator("#accuracy-daily + p")).toHaveText(
                language === "tr"
                    ? "Bugünkü modelimizin ve ilk KGÜP'ün gündüz saatlerindeki mutlak hatalarını her santral için saat saat topladık."
                    : "We summed the absolute errors of our current model and the first KGÜP for each plant and daylight hour.",
            );
            await expect(page.locator("main input[type=range]")).toHaveCount(0);
            await expect(
                page.locator('[aria-labelledby="accuracy-result"] table'),
            ).toBeVisible();
        }
    });
});

test.describe("Daily errors on a phone", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
    test("a day opens with both absolute errors by keyboard, mouse and touch", async ({
        page,
    }) => {
        await withAccuracyFile(withDays(), async (origin) => {
            for (const language of languages) {
                const tr = language === "tr";
                await page.goto(origin + paths[language]);
                const field = page.locator(
                    '[aria-labelledby="accuracy-daily"]',
                );
                const slider = field.getByRole("slider", {
                    name: tr ? "Karşılaştırma günü" : "Comparison day",
                });
                await expect(field).toContainText(tr ? "29 gün" : "29 days");
                await expect(field).toContainText(
                    tr ? "1 gün Eşit" : "1 day Equal",
                );
                const read = async (
                    date: string,
                    model: number,
                    plan: number,
                ) => {
                    await expect(field.locator("time")).toHaveText(date);
                    const reading = field.locator('[aria-live="polite"]');
                    await expect(reading).toContainText(
                        `${tr ? "Model hatası" : "Model error"} ${model} MWh`,
                    );
                    await expect(reading).toContainText(
                        `${tr ? "İlk KGÜP hatası" : "First KGÜP error"} ${plan} MWh`,
                    );
                    const delta = plan - model;
                    const change =
                        delta > 0
                            ? tr
                                ? "daha az hata"
                                : "less error"
                            : tr
                              ? "daha çok hata"
                              : "more error";
                    await expect(reading).toContainText(
                        delta
                            ? `${Math.abs(delta)} MWh ${change}`
                            : tr
                              ? "Hatalar eşit"
                              : "Equal errors",
                    );
                    await expect(slider).toHaveAttribute(
                        "aria-valuetext",
                        new RegExp(`${date}.*${model} MWh.*${plan} MWh`),
                    );
                };
                await read(tr ? "2 Haziran 2099" : "2 June 2099", 7, 21);
                await expect(
                    field.locator('[aria-live="polite"]'),
                ).toContainText("69 MWh");
                await slider.press("ArrowLeft");
                await read(tr ? "1 Haziran 2099" : "1 June 2099", 7, 5);
                await slider.press("Home");
                await read(tr ? "31 Mayıs 2099" : "31 May 2099", 16, 16);
                await slider.press("ArrowRight");
                await read(tr ? "1 Haziran 2099" : "1 June 2099", 7, 5);
                await field
                    .getByRole("button", {
                        name: tr ? "Sonraki gün" : "Next day",
                    })
                    .click();
                await read(tr ? "2 Haziran 2099" : "2 June 2099", 7, 21);
                await field
                    .getByRole("button", {
                        name: tr ? "Önceki gün" : "Previous day",
                    })
                    .click();
                await read(tr ? "1 Haziran 2099" : "1 June 2099", 7, 5);
                await slider.press("End");
                await read(tr ? "30 Haziran 2099" : "30 June 2099", 7, 13);
                await slider.scrollIntoViewIfNeeded();
                const box = (await slider.boundingBox())!;
                const y = box.y + box.height / 2;
                await page.mouse.click(box.x + 2, y);
                await read(tr ? "31 Mayıs 2099" : "31 May 2099", 16, 16);
                await page.touchscreen.tap(box.x + (box.width * 2.5) / 31, y);
                await read(tr ? "2 Haziran 2099" : "2 June 2099", 7, 21);
                expect(await accessibilityViolations(page)).toEqual([]);
            }
        });
    });
});

test("without scripts all days remain in the plot and the table", async ({
    browser,
}) => {
    const context = await browser.newContext({
        javaScriptEnabled: false,
        viewport: { width: 320, height: 700 },
    });
    const page = await context.newPage();
    try {
        await withAccuracyFile(withDays(), async (origin) => {
            for (const language of languages) {
                const tr = language === "tr";
                await page.goto(origin + paths[language]);
                const field = page.locator(
                    '[aria-labelledby="accuracy-daily"]',
                );
                await expect(
                    field.getByRole("img", {
                        name: tr
                            ? "Günlük hata farkı, MWh"
                            : "Daily error difference, MWh",
                    }),
                ).toBeVisible();
                await expect(field.getByRole("slider")).toHaveCount(0);
                await expect(field.locator("time")).toHaveAttribute(
                    "datetime",
                    "2099-06-02",
                );
                await expect(
                    field.locator('[aria-live="polite"]'),
                ).toContainText(
                    tr ? "14 MWh daha az hata" : "14 MWh less error",
                );
                await field.locator("summary").click();
                const table = field.getByRole("table", {
                    name: tr ? "Tüm günler, MWh" : "All days, MWh",
                });
                await expect(table.locator("tbody tr")).toHaveCount(31);
                await expect(
                    table
                        .getByRole("row", { name: /^1 (Haz|Jun) 2099 / })
                        .locator("td"),
                ).toHaveText(["10", "68", "7", "5"]);
                expect(await wideTo(page)).toBeLessThanOrEqual(0);
                expect(
                    await page
                        .locator("main :is(td, time, b, strong)")
                        .evaluateAll((elements) =>
                            elements.some((element) =>
                                getComputedStyle(
                                    element,
                                ).fontVariantNumeric.includes("tabular-nums"),
                            ),
                        ),
                ).toBe(false);
                const monthly = page.locator('section[data-group="yekdem"]');
                const bars = field.getByRole("img").locator("path");
                const stroke = (element: Element) =>
                    getComputedStyle(element).stroke;
                for (const [index, series] of ["model", "plan"].entries()) {
                    const line = monthly.locator(
                        `[data-series="${series}"] polyline`,
                    );
                    expect(await line.evaluate(stroke)).toBe(
                        await bars.nth(index + 1).evaluate(stroke),
                    );
                }
            }
        });
    } finally {
        await context.close();
    }
});
