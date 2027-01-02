import { existsSync, readFileSync } from "node:fs";
import type { AccuracyFile, AccuracySums } from "../src/lib/kgup-accuracy-file";
import { accessibilityViolations } from "./support/accessibility";
import { cutTexts, lowTargets } from "./support/layout";
import {
    makeTempReleaseRoot,
    turkishMethodArticles,
    withLiveServer,
} from "./support/live-server";
import { expect, test } from "./support/test";

// Invented numbers of an invented year, then the published ones where the page is open.
const files = [
    "../tests/fixtures/kgup_accuracy.json",
    "src/features/public-site/kgup-accuracy.json",
].filter((name) => existsSync(name));
const languages = ["tr", "en"] as const;
const home = { tr: "/tr/", en: "/" } as const;
const methodPages = {
    tr: "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/",
    en: "/how-we-measure-forecasts/",
} as const;

type Parts = { yekdem: AccuracySums; other: AccuracySums };
/** Mean errors counted here from the sums in the file: of AC power, then of output. */
function errors(parts: readonly AccuracySums[]) {
    const sum = (key: keyof AccuracySums) =>
        parts.reduce((total, part) => total + part[key], 0);
    return {
        plants: sum("plants"),
        ofAcPower: [
            sum("model_error_shares") / sum("plants"),
            sum("plan_error_shares") / sum("plants"),
        ],
        ofOutput: [
            sum("model_error_wh") / sum("output_wh"),
            sum("plan_error_wh") / sum("output_wh"),
        ],
    };
}

for (const name of files)
    test(`the comparison shows the means of ${name}`, async ({ page }) => {
        test.slow();
        const file = JSON.parse(readFileSync(name, "utf8")) as AccuracyFile;
        const both = ({ yekdem, other }: Parts) => errors([yekdem, other]);
        const { yekdem, other } = file.total;
        const all = both(file.total);
        const closer = yekdem.model_closer + other.model_closer;
        await page.emulateMedia({ reducedMotion: "reduce" });
        await withLiveServer(
            makeTempReleaseRoot(turkishMethodArticles()),
            async (origin) => {
                for (const language of languages) {
                    const shown = (share: number) => {
                        const text = (100 * share).toFixed(2);
                        return language === "tr"
                            ? `%${text.replace(".", ",")}`
                            : `${text}%`;
                    };
                    await page.goto(origin + home[language]);
                    const score = page.locator('main a[href="#comparison"]');
                    await expect(score).toHaveText(`${closer}/${all.plants}`);
                    await expect(
                        page.locator('main [data-series="model"] > b').first(),
                    ).toHaveText(shown(all.ofAcPower[0]!));
                    await expect(
                        page.locator("figure [role=img]"),
                    ).toHaveAccessibleName(
                        language === "tr"
                            ? /^Her panel bir lisanslı GES./
                            : /^One panel per licensed plant./,
                    );

                    const section = page.locator("section#comparison");
                    await expect(
                        section.getByText(
                            language === "tr"
                                ? "Lisanslı güneş santrali işleten şirketler için"
                                : "For companies operating licensed solar plants in Türkiye",
                        ),
                    ).toBeVisible();
                    const figures = (row: string) =>
                        section.locator(row).allInnerTexts();
                    const rows = section.locator("tbody tr");
                    for (const [index, mean] of [
                        all,
                        errors([yekdem]),
                        errors([other]),
                    ].entries()) {
                        const row = rows.nth(index);
                        await expect(row.getByRole("rowheader")).toContainText(
                            ` · ${mean.plants}`,
                        );
                        for (const [column, pair] of [
                            mean.ofAcPower,
                            mean.ofOutput,
                        ].entries())
                            await expect(
                                row.getByRole("cell").nth(column),
                            ).toContainText(
                                new RegExp(
                                    pair
                                        .map((share) => shown(share))
                                        .join("[^%\\d]*"),
                                ),
                            );
                    }
                    expect(await figures("li")).toHaveLength(
                        file.months.length,
                    );
                    for (const [index, month] of file.months.entries()) {
                        const [model, plan] = both(month).ofAcPower;
                        const entry = section.getByRole("listitem").nth(index);
                        await expect(entry).toContainText(shown(model!));
                        await expect(entry).toContainText(shown(plan!));
                    }
                    await expect(
                        section.locator(`a[href="${methodPages[language]}"]`),
                    ).toBeVisible();

                    for (const [width, height] of [
                        [1440, 900],
                        [1024, 768],
                        [390, 844],
                        [320, 640],
                    ] as const) {
                        await page.setViewportSize({ width, height });
                        expect(
                            await page.evaluate(
                                () => document.documentElement.scrollWidth,
                            ),
                            `${language} ${width}`,
                        ).toBe(width);
                        expect(
                            await accessibilityViolations(page),
                            `${language} ${width}`,
                        ).toEqual([]);
                    }

                    await page.setViewportSize({ width: 390, height: 844 });
                    expect(await lowTargets(page), language).toEqual([]);
                    await page.evaluate(() => {
                        document.documentElement.style.fontSize = "200%";
                    });
                    expect(await cutTexts(page), language).toEqual([]);
                    const last = section.getByRole("columnheader").last();
                    await last.scrollIntoViewIfNeeded();
                    const { x, width } = (await last.boundingBox())!;
                    expect(x).toBeGreaterThanOrEqual(0);
                    expect(x + width).toBeLessThanOrEqual(390);
                }
            },
            { PYRACAST_KGUP_ACCURACY: name },
        );
    });

test("without the accuracy file the page claims nothing about it", async ({
    page,
}) => {
    await page.goto("/tr/");
    await expect(page.locator("section#comparison")).toHaveCount(0);
    await expect(page.locator('a[href="#comparison"]')).toHaveCount(0);
    await expect(page.locator("main")).not.toContainText("modelimiz");
    await expect(page.locator("main figure")).toBeVisible();
    await expect(page.locator("figure [role=img]")).toHaveCount(0);
});
