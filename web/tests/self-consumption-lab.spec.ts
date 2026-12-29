import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    BASE_SOLAR_KW,
    DEFAULT_STATE,
    WORKED_EXAMPLE_STATE,
    clampState,
    evaluateSelfConsumption,
    formatKwhTr,
    formatNumberTr,
    formatSolarShareTr,
    formatTiedStartsTr,
} from "../src/features/public-site/instruments/self-consumption/model";
import {
    selfConsumptionDescription,
    selfConsumptionPath,
    selfConsumptionTitle,
    selfConsumptionUpdated,
} from "../src/lib/self-consumption-metadata";

async function assertSvgLabelsContained(
    page: Page,
    expectedTopTick: "600" | "800" | "1000",
    minRenderedFontPx = 0,
) {
    const issues = await page.evaluate(
        ({ topTickText, minFont }) => {
            const svg = document.querySelector<SVGSVGElement>(
                '[data-testid="self-consumption-svg"]',
            );
            if (!svg) return ["missing-svg"];
            const box = svg.getBoundingClientRect();
            const viewBoxWidth = svg.viewBox.baseVal.width || 1;
            const scale = box.width / viewBoxWidth;
            const problems: string[] = [];
            for (const text of svg.querySelectorAll("text")) {
                const rect = text.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) continue;
                if (
                    rect.left < box.left - 1 ||
                    rect.right > box.right + 1 ||
                    rect.top < box.top - 1 ||
                    rect.bottom > box.bottom + 1
                ) {
                    problems.push(
                        `${text.textContent ?? ""}: [${rect.left.toFixed(1)},${rect.right.toFixed(1)}] vs [${box.left.toFixed(1)},${box.right.toFixed(1)}]`,
                    );
                }
                if (minFont > 0) {
                    const cssFont =
                        Number.parseFloat(getComputedStyle(text).fontSize) *
                        scale;
                    if (cssFont < minFont) {
                        problems.push(
                            `small-font ${text.textContent ?? ""}: ${cssFont.toFixed(2)}px < ${minFont}px`,
                        );
                    }
                }
            }
            const texts = [...svg.querySelectorAll("text")];
            const unit = texts.find((el) => el.textContent?.trim() === "kW");
            const numericTicks = texts
                .map((el) => el.textContent?.trim() ?? "")
                .filter((text) => /^\d+$/.test(text))
                .map(Number);
            const actualMaxTick =
                numericTicks.length > 0 ? Math.max(...numericTicks) : null;
            if (String(actualMaxTick) !== topTickText) {
                problems.push(
                    `unexpected-max-tick: got ${actualMaxTick}, expected ${topTickText}`,
                );
            }
            const topTick = texts.find(
                (el) => el.textContent?.trim() === topTickText,
            );
            if (!unit || !topTick) {
                problems.push(`missing-kw-or-top-tick-${topTickText}`);
            } else {
                const gap =
                    topTick.getBoundingClientRect().top -
                    unit.getBoundingClientRect().bottom;
                if (gap < 1) {
                    problems.push(
                        `cramped-kw-header(${topTickText}): gap=${gap.toFixed(2)}px`,
                    );
                }
            }
            return problems;
        },
        { topTickText: expectedTopTick, minFont: minRenderedFontPx },
    );
    expect(issues).toEqual([]);
}

async function waitForScrollSettle(page: Page) {
    await expect
        .poll(async () =>
            page.evaluate(
                () =>
                    new Promise<boolean>((resolve) => {
                        const y0 = window.scrollY;
                        requestAnimationFrame(() =>
                            requestAnimationFrame(() =>
                                resolve(window.scrollY === y0),
                            ),
                        );
                    }),
            ),
        )
        .toBe(true);
}

test("self-consumption model matches worked example, conservation invariants, honest share bounds, cloud stress, ties, missing intervals and edge cases", () => {
    // Worked example: 300 kW baseload + 200 kW x 2 h pump
    // 08:00-10:00 (PV 200, 300 kW) -> 400 kWh extra grid draw
    const morningPump = evaluateSelfConsumption(WORKED_EXAMPLE_STATE);
    expect(morningPump.current.hours[8]!.solarKw).toBe(200);
    expect(morningPump.current.hours[9]!.solarKw).toBe(300);
    expect(morningPump.current.incrementalGridKwh).toBe(400);
    expect(morningPump.current.incrementalSolarKwh).toBe(0);
    expect(morningPump.current.loadSolarShareText).toBe("%0");
    expect(morningPump.current.loadWorkKwh).toBe(400);

    // 12:00-14:00 (PV 550, 600 kW) -> 0 kWh extra grid draw
    const middayPump = evaluateSelfConsumption({
        ...WORKED_EXAMPLE_STATE,
        startHour: 12,
    });
    expect(middayPump.current.hours[12]!.solarKw).toBe(550);
    expect(middayPump.current.hours[13]!.solarKw).toBe(600);
    expect(middayPump.current.incrementalGridKwh).toBe(0);
    expect(middayPump.current.incrementalSolarKwh).toBe(400);
    expect(middayPump.current.loadSolarShareText).toBe("%100");
    expect(middayPump.isOptimal).toBe(true);
    // 11:00, 12:00, 13:00 all achieve 0 kWh extra grid draw; 12:00 has highest remaining solar
    expect(middayPump.optimal?.tiedStartHours).toEqual([11, 12, 13]);
    expect(middayPump.optimal?.bestStartHour).toBe(12);
    expect(formatTiedStartsTr([11, 12])).toBe("11:00 ve 12:00 başlangıçları");
    expect(formatTiedStartsTr([11, 12, 13])).toBe(
        "3 farklı başlangıç (11:00–13:00)",
    );

    // Identical total work kWh between 08:00 and 12:00; exact conservation laws
    expect(morningPump.current.totalDemandKwh).toBe(
        middayPump.current.totalDemandKwh,
    );
    expect(
        morningPump.current.totalGridKwh! - middayPump.current.totalGridKwh!,
    ).toBe(400);
    expect(
        middayPump.current.totalSelfKwh! - morningPump.current.totalSelfKwh!,
    ).toBe(400);
    for (const run of [morningPump, middayPump]) {
        expect(
            run.current.totalSelfKwh! + run.current.totalGridKwh!,
        ).toBeCloseTo(run.current.totalDemandKwh, 6);
        expect(
            run.current.totalSelfKwh! + run.current.totalSurplusKwh!,
        ).toBeCloseTo(run.current.totalSolarKwh!, 6);
    }

    // Default state: 300 kW baseload + 200 kW x 3 h at 08:00-11:00
    const def = evaluateSelfConsumption(DEFAULT_STATE);
    expect(def.current.incrementalGridKwh).toBe(480);
    expect(def.current.incrementalSolarKwh).toBe(120);
    expect(def.current.loadSolarShareText).toBe("%20");
    expect(def.optimal?.tiedStartHours).toEqual([11, 12]);
    expect(def.optimal?.bestStartHour).toBe(12);
    expect(def.optimal?.incrementalGridKwh).toBe(0);
    expect(def.avoidableGridKwh).toBe(480);
    expect(def.allStartsEqual).toBe(false);

    // Honest share edge bounds: never %100 when grid draw > 0, never %0 when solar > 0
    const almostFull = evaluateSelfConsumption({
        baseloadKw: 0,
        loadKw: 400,
        durationHours: 4,
        startHour: 12,
        cloudStress: true,
    });
    expect(almostFull.current.incrementalGridKwh).toBe(8);
    expect(almostFull.current.loadSolarShareText).toBe(">%99");

    const tinySolar = evaluateSelfConsumption({
        baseloadKw: 25,
        loadKw: 225,
        durationHours: 5,
        startHour: 19,
        cloudStress: false,
    });
    expect(tinySolar.current.incrementalSolarKwh).toBe(5);
    expect(tinySolar.current.loadSolarShareText).toBe("<%1");
    expect(formatSolarShareTr(null, null, 400)).toBe("—");

    // Synthetic cloud stress (-20%) breaks the 11:00 vs 12:00 tie:
    // 11:00-14:00 (400, 440, 480 vs 500) -> 180 kWh extra grid draw
    // 12:00-15:00 (440, 480, 432 vs 500) -> 148 kWh extra grid draw (strictly unique optimal)
    const cloud11 = evaluateSelfConsumption({
        ...DEFAULT_STATE,
        startHour: 11,
        cloudStress: true,
    });
    const cloud12 = evaluateSelfConsumption({
        ...DEFAULT_STATE,
        startHour: 12,
        cloudStress: true,
    });
    expect(cloud11.current.incrementalGridKwh).toBe(180);
    expect(cloud12.current.incrementalGridKwh).toBe(148);
    expect(cloud12.optimal?.tiedStartHours).toEqual([12]);
    expect(cloud12.optimal?.bestStartHour).toBe(12);

    // All-starts-equal case: 600 kW baseload consumes all solar -> shifting changes nothing
    const saturatedBase = evaluateSelfConsumption({
        baseloadKw: 600,
        loadKw: 200,
        durationHours: 3,
        startHour: 8,
        cloudStress: false,
    });
    expect(saturatedBase.allStartsEqual).toBe(true);
    expect(saturatedBase.avoidableGridKwh).toBe(0);

    // Zero baseload -> wide tie across daytime hours (08:00-16:00 for 200 kW x 2 h)
    const zeroBase = evaluateSelfConsumption({
        baseloadKw: 0,
        loadKw: 200,
        durationHours: 2,
        startHour: 0,
        cloudStress: false,
    });
    expect(zeroBase.current.incrementalGridKwh).toBe(400);
    expect(zeroBase.optimal?.incrementalGridKwh).toBe(0);
    expect(zeroBase.optimal?.tiedStartHours).toEqual([
        8, 9, 10, 11, 12, 13, 14, 15, 16,
    ]);

    // Full-night load (20:00-24:00) -> 100% grid draw
    const nightLoad = evaluateSelfConsumption({
        baseloadKw: 300,
        loadKw: 200,
        durationHours: 4,
        startHour: 20,
        cloudStress: false,
    });
    expect(nightLoad.current.incrementalGridKwh).toBe(800);
    expect(nightLoad.current.incrementalSolarKwh).toBe(0);
    expect(nightLoad.current.loadSolarShareText).toBe("%0");

    // End-of-day clamping and non-finite guards
    expect(
        clampState({
            baseloadKw: 300,
            loadKw: 200,
            durationHours: 6,
            startHour: 22,
            cloudStress: false,
        }),
    ).toMatchObject({ startHour: 18, durationHours: 6 });
    expect(
        clampState({
            baseloadKw: Number.NaN,
            loadKw: Number.POSITIVE_INFINITY,
            durationHours: Number.NaN,
            startHour: Number.NaN,
            cloudStress: false,
        }),
    ).toEqual(DEFAULT_STATE);

    // Missing interval preservation: single missing hour OR all daylight missing ->
    // null stays null ("—") and NO false full-day optimum is declared
    const oneMissing = BASE_SOLAR_KW.map((kw, h) => (h === 12 ? null : kw));
    const missingEval = evaluateSelfConsumption(
        { ...WORKED_EXAMPLE_STATE, startHour: 12 },
        oneMissing,
    );
    expect(missingEval.current.hours[12]!.solarKw).toBeNull();
    expect(missingEval.current.hours[12]!.gridImportKwh).toBeNull();
    expect(missingEval.current.totalGridKwh).toBeNull();
    expect(missingEval.current.incrementalGridKwh).toBeNull();
    expect(missingEval.current.loadSolarShareText).toBe("—");
    expect(missingEval.optimal).toBeNull();
    expect(missingEval.avoidableGridKwh).toBeNull();
    expect(missingEval.isOptimal).toBe(false);
    expect(formatKwhTr(missingEval.current.incrementalGridKwh)).toBe("—");
    expect(formatNumberTr(null)).toBe("—");

    // formatNumberTr: null/non-finite, zero/-0, negatives, grouping, trailing zeros, rounding boundaries
    const formatCases: readonly [number | null, number | undefined, string][] =
        [
            [null, undefined, "—"],
            [Number.NaN, undefined, "—"],
            [Number.POSITIVE_INFINITY, undefined, "—"],
            [Number.NEGATIVE_INFINITY, undefined, "—"],
            [0, undefined, "0"],
            [-0, undefined, "0"],
            [-0.04, 1, "0"],
            [-0.05, 1, "0"],
            [-0.06, 1, "−0,1"],
            [0.05, 1, "0,1"],
            [1, undefined, "1"],
            [999, undefined, "999"],
            [1000, undefined, "1.000"],
            [10000, undefined, "10.000"],
            [1234567, undefined, "1.234.567"],
            [1234567.89, 1, "1.234.567,9"],
            [1234567.89, 2, "1.234.567,89"],
            [1234567.8, 3, "1.234.567,8"],
            [1234567.0, 3, "1.234.567"],
            [12.34, 3, "12,34"],
            [0.05, 3, "0,05"],
            [999.96, 1, "1.000"],
            [-999.96, 1, "−1.000"],
            [999.996, 2, "1.000"],
            [0.996, 2, "1"],
            [-1, undefined, "−1"],
            [-1000, undefined, "−1.000"],
            [-1234.56, 1, "−1.234,6"],
            [-1234.5, 2, "−1.234,5"],
            [1999.6, 0, "2.000"],
            [-1999.6, 0, "−2.000"],
            [2 ** 55, 0, "36.028.797.018.963.968"],
            [1e21, 1, "1e+21"],
        ];
    for (const [value, maxDecimals, expected] of formatCases) {
        expect(
            formatNumberTr(value, maxDecimals),
            `formatNumberTr(${String(value)}, ${String(maxDecimals)})`,
        ).toBe(expected);
    }

    const allDaylightMissing = BASE_SOLAR_KW.map((kw, h) =>
        h >= 6 && h <= 19 ? null : kw,
    );
    const nightNotOptimal = evaluateSelfConsumption(
        { ...WORKED_EXAMPLE_STATE, startHour: 0 },
        allDaylightMissing,
    );
    expect(nightNotOptimal.optimal).toBeNull();
    expect(nightNotOptimal.isOptimal).toBe(false);
});

test("route has valid redirects, sitemap, SEO metadata, HTML budget and SSR worked example without JS", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla/oz-tuketim", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        selfConsumptionPath,
    );

    const switchEn = await request.get(`${selfConsumptionPath}?language=en`, {
        maxRedirects: 0,
    });
    expect(switchEn.status()).toBe(307);
    expect(new URL(switchEn.headers().location!, "http://x").pathname).toBe(
        "/",
    );

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(
                `<loc>https://pyracast.app${selfConsumptionPath}</loc>`,
            ),
        );
    expect(entry).toContain(`<lastmod>${selfConsumptionUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        const response = await page.goto(selfConsumptionPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipBytes(body)).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
        );

        await expect(page).toHaveTitle(`${selfConsumptionTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${selfConsumptionPath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            selfConsumptionDescription,
        );

        // SSR KPIs, SVG, meter scope and row-specific worked example (400 kWh vs 0 kWh) without JS
        await expect(page.getByTestId("meter-scope-note")).toContainText(
            "aynı çift yönlü sayacın arkasında",
        );
        await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
            "480 kWh",
        );
        await expect(page.getByTestId("self-consumption-svg")).toBeVisible();
        await expect(page.getByTestId("example-row-morning")).toContainText(
            "08:00–10:00",
        );
        await expect(page.getByTestId("example-row-morning")).toContainText(
            "400 kWh",
        );
        await expect(page.getByTestId("example-row-midday")).toContainText(
            "12:00–14:00",
        );
        await expect(page.getByTestId("example-row-midday")).toContainText(
            "0 kWh",
        );
        await expect(page.getByTestId("example-row-midday")).not.toContainText(
            "400 kWh",
        );
        await expect(page.locator("#sinirlar-ve-varsayimlar")).toContainText(
            "TL fatura tasarrufuna eşit değildir",
        );
        await expect(page.locator("#sinirlar-ve-varsayimlar")).toContainText(
            "brüt AC üretimidir",
        );
        await expect(page.locator("#sinirlar-ve-varsayimlar")).toContainText(
            "batarya depolama (BESS)",
        );
        await expect(
            page.getByRole("link", {
                name: "Yarınki üretimi kendi santraliniz için görün",
            }),
        ).toHaveAttribute("href", "/app/?signup=1&language=tr");

        const jsonLd = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const graph = JSON.parse(jsonLd || "{}")["@graph"] as {
            "@type": string;
        }[];
        expect(graph.some((n) => n["@type"] === "TechArticle")).toBe(true);
        expect(graph.some((n) => n["@type"] === "WebApplication")).toBe(true);
        expect(graph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);
    } finally {
        await context.close();
    }
});

test("desktop 1440x900 handles worked example, optimal start + ties, cloud stress, all-starts-equal, clamping, max-scale SVG bounds, CSP and axe", async ({
    page,
}) => {
    const cspViolations: string[] = [];
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __csp: string[] }).__csp = list;
        document.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}:${event.blockedURI}`);
        });
    });

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(selfConsumptionPath);
    const startSlider = page.getByRole("slider", {
        name: "Yük başlangıç saati",
    });
    await expect(startSlider).toBeEnabled();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
        "480 kWh",
    );
    await expect(page.getByTestId("load-solar-kwh")).toHaveText("120 kWh");
    await assertSvgLabelsContained(page, "600");

    const status = page.getByRole("status", { name: "Yük zamanlama özeti" });
    await expect(status).toContainText("480 kWh daha az şebeke çekişi");
    await expect(page.getByTestId("tie-note")).toContainText(
        "11:00 ve 12:00 başlangıçları",
    );
    await expect(page.getByTestId("tie-note")).toContainText(
        "kalan güneş üretimi en yüksek",
    );
    // Proper <sub> subscripts render in both interactive stage and prose with no raw underscore variables
    await expect(page.locator('label[for="baseload-kw"] sub')).toHaveText("t");
    await expect(
        page.locator('[aria-label="Enerji dengesi (kWh)"] sub'),
    ).toHaveText(["şebeke", "t", "t", "t", "öz", "t", "t", "t"]);
    await expect(page.locator("#ornek-hesap sub").first()).toBeVisible();
    await expect(page.locator("#sinirlar-ve-varsayimlar sub")).toHaveText([
        "t",
        "t",
    ]);
    await expect(page.locator("main")).not.toContainText(
        /\b(B_t|L_t|G_t|E_şebeke|E_öz)\b/,
    );

    // Apply worked example preset: 300 kW baseload + 200 kW x 2 h at 08:00-10:00 -> 400 kWh
    await page
        .getByRole("button", { name: "Örnek pompa (200 kW · 2 saat)" })
        .click();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
        "400 kWh",
    );

    // One-tap optimal start jumps to 12:00-14:00 -> 0 kWh and shows prior comparison + ties
    const optimalButton = page.getByRole("button", {
        name: "En düşük şebeke çekişini göster",
    });
    await optimalButton.click();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText("0 kWh");
    await expect(page.getByTestId("load-solar-kwh")).toHaveText("400 kWh");
    await expect(page.getByTestId("prior-compare")).toContainText(
        "08:00–10:00",
    );
    await expect(page.getByTestId("tie-note")).toContainText(
        "3 farklı başlangıç (11:00–13:00) aynı en düşük",
    );
    await expect(page.getByTestId("tie-note")).not.toContainText(
        "başlangıçları",
    );

    // Revert returns cleanly to 08:00-10:00
    await page
        .getByRole("button", { name: /Önceki saate dön \(08:00\)/ })
        .click();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
        "400 kWh",
    );

    // Switch back to 3 saat and jump to optimal (12:00-15:00), then toggle synthetic cloud stress (-20%)
    await page.getByRole("button", { name: "3 saat", exact: true }).click();
    await optimalButton.click();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText("0 kWh");

    const cloudToggle = page.getByRole("button", {
        name: "Bulut geçerse (−%20)?",
    });
    await cloudToggle.click();
    await expect(cloudToggle).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("cloud-note")).toContainText(
        "Sentetik stres testi (−%20)",
    );
    await expect(page.getByTestId("clear-sky-ghost")).toBeVisible();
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
        "148 kWh",
    );
    await expect(page.getByTestId("tie-note")).toHaveCount(0);

    // Turn cloud stress back off
    await cloudToggle.click();
    await expect(cloudToggle).toHaveAttribute("aria-pressed", "false");

    // End-of-day clamping: move start to 21:00 (3 h -> 21:00-24:00), then choose 6 saat -> clamps to 18:00-24:00
    await startSlider.fill("21");
    await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
        "600 kWh",
    );
    await page.getByRole("button", { name: "6 saat", exact: true }).click();
    await expect(startSlider).toHaveValue("18");
    await expect(status).toContainText("18:00–24:00");

    // 800 kW intermediate scale (400 kW baseload + 400 kW load) and 1000 kW max scale (600 + 400)
    const baseloadSlider = page.getByRole("slider", {
        name: "Sabit taban yükü (Bt)",
    });
    const loadSlider = page.getByRole("slider", {
        name: "Kaydırılabilir yük gücü",
    });
    await baseloadSlider.fill("400");
    await loadSlider.fill("400");
    await assertSvgLabelsContained(page, "800");

    await baseloadSlider.fill("600");
    await expect(status).toContainText(
        "saati değiştirmek ek şebeke çekişini değiştirmiyor",
    );
    await expect(optimalButton).toBeDisabled();
    await assertSvgLabelsContained(page, "1000");

    // Zero baseload edge case removes baseload SVG layer cleanly
    await baseloadSlider.fill("0");
    await expect(page.getByTestId("baseload-layer")).toHaveCount(0);

    // Zero CSP violations, zero overflow, zero axe violations at 1440x900
    cspViolations.push(
        ...(await page.evaluate(
            () => (window as unknown as { __csp: string[] }).__csp,
        )),
    );
    expect(cspViolations).toEqual([]);
    const desktopOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    expect(desktopOverflow).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test.describe("mobile 390x844 ergonomics, SVG legibility and real CDP touch arbitration", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("has zero overflow, 48x48 targets, zero overlap, legible SVG containment at max scale, real touch scroll vs drag, reduced-motion and zero axe issues", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto(selfConsumptionPath);
        const startSlider = page.getByRole("slider", {
            name: "Yük başlangıç saati",
        });
        await expect(startSlider).toBeEnabled();
        await expect(page.getByTestId("incremental-grid-kwh")).toHaveText(
            "480 kWh",
        );

        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(overflow).toBe(true);

        // Every simulator button meets >= 48x48 hit-target dimensions
        const minTarget = await page.evaluate(() => {
            const stage = document.querySelector("#oz-tuketim-araci");
            if (!stage) return { w: 0, h: 0 };
            const rects = [...stage.querySelectorAll("button")].map((b) =>
                b.getBoundingClientRect(),
            );
            return {
                w: Math.min(...rects.map((r) => r.width)),
                h: Math.min(...rects.map((r) => r.height)),
            };
        });
        expect(minTarget.w).toBeGreaterThanOrEqual(48);
        expect(minTarget.h).toBeGreaterThanOrEqual(48);

        // Zero overlap between range inputs and +/- buttons, and duration buttons
        const hasOverlap = await page.evaluate(() => {
            const overlaps = (elements: Element[]) => {
                const rects = elements.map((el) => el.getBoundingClientRect());
                for (let i = 0; i < rects.length; i++) {
                    for (let j = i + 1; j < rects.length; j++) {
                        const a = rects[i]!;
                        const b = rects[j]!;
                        const xOverlap =
                            Math.min(a.right, b.right) -
                            Math.max(a.left, b.left);
                        const yOverlap =
                            Math.min(a.bottom, b.bottom) -
                            Math.max(a.top, b.top);
                        if (xOverlap > 1 && yOverlap > 1) return true;
                    }
                }
                return false;
            };
            const sliderOverlap = [
                ...document.querySelectorAll(
                    "#oz-tuketim-araci input[type=range]",
                ),
            ].some((range) => {
                const row = range.parentElement?.parentElement;
                if (!row) return false;
                return overlaps([range, ...row.querySelectorAll("button")]);
            });
            const durationOverlap = overlaps([
                ...document.querySelectorAll(
                    '#oz-tuketim-araci [aria-labelledby="duration-label"] button',
                ),
            ]);
            return sliderOverlap || durationOverlap;
        });
        expect(hasOverlap).toBe(false);

        // SVG labels strictly contained and legible (>= 9.5 CSS px) at 390px across 600, 800 and 1000 kW scales
        await assertSvgLabelsContained(page, "600", 9.5);
        await page
            .getByRole("slider", { name: "Sabit taban yükü (Bt)" })
            .fill("400");
        await page
            .getByRole("slider", { name: "Kaydırılabilir yük gücü" })
            .fill("400");
        await assertSvgLabelsContained(page, "800", 9.5);
        await page
            .getByRole("slider", { name: "Sabit taban yükü (Bt)" })
            .fill("600");
        await assertSvgLabelsContained(page, "1000", 9.5);
        // Restore defaults before touch drag assertions
        await page
            .getByRole("slider", { name: "Sabit taban yükü (Bt)" })
            .fill("300");
        await page
            .getByRole("slider", { name: "Kaydırılabilir yük gücü" })
            .fill("200");

        // Real CDP touch arbitration on start-hour DragRange v2
        const cdp = await page.context().newCDPSession(page);
        async function centerSlider(): Promise<number> {
            await startSlider.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            await waitForScrollSettle(page);
            return page.evaluate(() => window.scrollY);
        }
        async function dispatchTouchSwipe(at: number, dx: number, dy: number) {
            const box = (await startSlider.boundingBox())!;
            const x = box.x + box.width * at;
            const y = box.y + box.height / 2;
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchStart",
                touchPoints: [{ x, y }],
            });
            for (let step = 1; (dx || dy) && step <= 8; step++) {
                await cdp.send("Input.dispatchTouchEvent", {
                    type: "touchMove",
                    touchPoints: [
                        { x: x + (dx * step) / 8, y: y + (dy * step) / 8 },
                    ],
                });
            }
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchEnd",
                touchPoints: [],
            });
        }

        // Pure vertical swipe scrolls page without mutating slider
        const beforeVertical = await centerSlider();
        await dispatchTouchSwipe(0.5, 3, -180);
        await expect
            .poll(() => page.evaluate(() => window.scrollY))
            .toBeGreaterThan(beforeVertical);
        await expect(startSlider).toHaveValue("8");

        // Diagonal swipe dominated by vertical motion scrolls without mutating slider
        const beforeDiag = await centerSlider();
        await dispatchTouchSwipe(0.5, 18, -160);
        await expect
            .poll(() => page.evaluate(() => window.scrollY))
            .toBeGreaterThan(beforeDiag);
        await expect(startSlider).toHaveValue("8");

        // Horizontal right swipe drags start hour strictly forward (> 8)
        await centerSlider();
        await dispatchTouchSwipe(0.2, 120, 0);
        await expect
            .poll(async () => Number(await startSlider.inputValue()))
            .toBeGreaterThan(8);

        // Keyboard Arrow steps +/-1 hour cleanly
        const afterSwipe = Number(await startSlider.inputValue());
        const target = afterSwipe >= 21 ? afterSwipe - 1 : afterSwipe + 1;
        await startSlider.focus();
        await page.keyboard.press(
            afterSwipe >= 21 ? "ArrowLeft" : "ArrowRight",
        );
        await expect(startSlider).toHaveValue(String(target));

        // Zero axe violations at 390x844
        expect(await accessibilityViolations(page)).toEqual([]);
    });
});
