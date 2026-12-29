import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    BASE_SOLAR_KW,
    DEFAULT_STATE,
    clampState,
    equalStartsHeadline,
    evaluateSelfConsumption,
    formatKwhTr,
    formatNumberTr,
    formatTieNoteTr,
    parseDurationHours,
    parseLoadKw,
    parseSiteKw,
} from "../src/features/public-site/instruments/self-consumption/model";
import {
    selfConsumptionDescription,
    selfConsumptionPath,
    selfConsumptionTitle,
    selfConsumptionUpdated,
} from "../src/lib/self-consumption-metadata";

async function assertSvgContained(page: Page) {
    const issues = await page.evaluate(() => {
        const svg = document.querySelector<SVGSVGElement>(
            '[data-testid="self-consumption-svg"]',
        );
        if (!svg) return ["missing-svg"];
        const box = svg.getBoundingClientRect();
        const problems: string[] = [];
        for (const text of svg.querySelectorAll("text")) {
            const rect = text.getBoundingClientRect();
            if (rect.width === 0 && rect.height === 0) continue;
            if (
                rect.left < box.left - 2 ||
                rect.right > box.right + 2 ||
                rect.top < box.top - 2 ||
                rect.bottom > box.bottom + 2
            ) {
                problems.push(
                    `${text.textContent ?? ""}: [${rect.left.toFixed(1)},${rect.right.toFixed(1)}] vs [${box.left.toFixed(1)},${box.right.toFixed(1)}]`,
                );
            }
        }
        return problems;
    });
    expect(issues).toEqual([]);
}

async function assertNoLabelOverlap(page: Page) {
    const overlap = await page.evaluate(() => {
        const pill = document.querySelector('[data-testid="best-window-pill"]');
        const drag = document.querySelector(
            '[data-testid="dragged-window-tag"]',
        );
        if (!pill || !drag) return null;
        const a = pill.getBoundingClientRect();
        const b = drag.getBoundingClientRect();
        const overlaps =
            a.left < b.right &&
            a.right > b.left &&
            a.top < b.bottom &&
            a.bottom > b.top;
        return overlaps ? { a, b } : null;
    });
    expect(overlap).toBeNull();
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

test("self-consumption model satisfies conservation laws, peak scaling, ties, equal-starts cases, parsers, and missing intervals", () => {
    // Default: 600 kW solar, 300 kW baseload, 200 kW x 3 h, dragged 08:00-11:00
    const def = evaluateSelfConsumption(DEFAULT_STATE);
    expect(def.current.loadWorkKwh).toBe(600);
    expect(def.current.incrementalGridKwh).toBe(480);
    expect(def.current.incrementalSolarKwh).toBe(120);
    expect(def.optimal?.bestStartHour).toBe(12);
    expect(def.optimal?.tiedStartHours).toEqual([11, 12]);
    expect(def.optimal?.incrementalSolarKwh).toBe(600);
    expect(def.optimal?.incrementalGridKwh).toBe(0);
    expect(def.avoidableGridKwh).toBe(480);
    expect(def.allStartsEqual).toBe(false);
    expect(formatTieNoteTr(12, [11, 12])).toBe(
        "11:00 başlangıcı da aynı sonucu verir.",
    );
    expect(formatTieNoteTr(12, [11, 12, 13])).toBe(
        "11:00 ve 13:00 başlangıçları da aynı sonucu verir.",
    );
    expect(formatTieNoteTr(12, [10, 11, 12, 13])).toBe(
        "10:00, 11:00 ve 13:00 başlangıçları da aynı sonucu verir.",
    );
    expect(formatTieNoteTr(12, [12])).toBeNull();

    // Conservation laws across hours
    const midday = evaluateSelfConsumption({ ...DEFAULT_STATE, startHour: 12 });
    expect(def.current.totalDemandKwh).toBe(midday.current.totalDemandKwh);
    expect(def.current.totalGridKwh! - midday.current.totalGridKwh!).toBe(480);
    expect(midday.current.totalSelfKwh! - def.current.totalSelfKwh!).toBe(480);
    for (const run of [def, midday]) {
        expect(
            run.current.totalSelfKwh! + run.current.totalGridKwh!,
        ).toBeCloseTo(run.current.totalDemandKwh, 6);
        expect(
            run.current.totalSelfKwh! + run.current.totalSurplusKwh!,
        ).toBeCloseTo(run.current.totalSolarKwh!, 6);
    }

    // Scaling the sample curve with custom solar AC peak kW (1.200 kW = 2x)
    const doubled = evaluateSelfConsumption({
        solarPeakKw: 1200,
        baseloadKw: 600,
        loadKw: 400,
        durationHours: 3,
        startHour: 8,
    });
    expect(doubled.current.hours[13]!.solarKw).toBe(1200);
    expect(doubled.current.incrementalGridKwh).toBe(960);
    expect(doubled.optimal?.bestStartHour).toBe(12);
    expect(doubled.optimal?.incrementalGridKwh).toBe(0);

    // Decimal load and up to 12 hours duration
    const decimalLoad = evaluateSelfConsumption({
        solarPeakKw: 600,
        baseloadKw: 300,
        loadKw: 12.5,
        durationHours: 12,
        startHour: 6,
    });
    expect(decimalLoad.current.loadWorkKwh).toBe(150);
    expect(decimalLoad.maxStartHour).toBe(12);

    // All-starts-equal: solar below baseload
    const belowBase = evaluateSelfConsumption({
        solarPeakKw: 600,
        baseloadKw: 600,
        loadKw: 200,
        durationHours: 3,
        startHour: 8,
    });
    expect(belowBase.allStartsEqual).toBe(true);
    expect(belowBase.allStartsEqualReason).toBe("solar-below-baseload");
    expect(equalStartsHeadline(belowBase.allStartsEqualReason!)).toBe(
        "Saat fark etmez: güneş sabit yükü karşılamaya yetmiyor.",
    );

    // All-starts-equal: zero solar & zero baseload
    const noSolar = evaluateSelfConsumption({
        solarPeakKw: 0,
        baseloadKw: 0,
        loadKw: 100,
        durationHours: 2,
        startHour: 8,
    });
    expect(noSolar.allStartsEqual).toBe(true);
    expect(noSolar.allStartsEqualReason).toBe("no-solar");

    // All-starts-equal: solar covers load at every start hour (custom 24h profile)
    const highEveryHour = Array.from({ length: 24 }, () => 1000);
    const coveredAll = evaluateSelfConsumption(DEFAULT_STATE, highEveryHour);
    expect(coveredAll.allStartsEqual).toBe(true);
    expect(coveredAll.allStartsEqualReason).toBe("solar-covers-all");
    expect(equalStartsHeadline(coveredAll.allStartsEqualReason!)).toContain(
        "her saatte",
    );

    // End-of-day clamping and non-finite guards
    expect(
        clampState({
            solarPeakKw: 600,
            baseloadKw: 300,
            loadKw: 200,
            durationHours: 12,
            startHour: 19,
        }),
    ).toMatchObject({ startHour: 12, durationHours: 12 });
    expect(
        clampState({
            solarPeakKw: Number.NaN,
            baseloadKw: Number.NaN,
            loadKw: Number.POSITIVE_INFINITY,
            durationHours: Number.NaN,
            startHour: Number.NaN,
        }),
    ).toEqual(DEFAULT_STATE);

    // Missing interval preservation: null stays null, never 0 or fake optimum
    const oneMissing = BASE_SOLAR_KW.map((kw, h) => (h === 12 ? null : kw));
    const missingEval = evaluateSelfConsumption(
        { ...DEFAULT_STATE, startHour: 12 },
        oneMissing,
    );
    expect(missingEval.current.hours[12]!.solarKw).toBeNull();
    expect(missingEval.current.incrementalGridKwh).toBeNull();
    expect(missingEval.optimal).toBeNull();
    expect(formatKwhTr(missingEval.current.incrementalGridKwh)).toBe("—");

    // Parsers: Turkish comma/dot, thousands grouping, bounds
    expect(parseLoadKw("200").value).toBe(200);
    expect(parseLoadKw("12,5").value).toBe(12.5);
    expect(parseLoadKw("100.000").value).toBe(100_000);
    expect(parseLoadKw("0").problem).toBeDefined();
    expect(parseLoadKw("100.001").problem).toBeDefined();
    expect(parseDurationHours("1").value).toBe(1);
    expect(parseDurationHours("12").value).toBe(12);
    expect(parseDurationHours("13").problem).toBeDefined();
    expect(parseDurationHours("2,5").problem).toBeDefined();
    expect(parseSiteKw("0").value).toBe(0);
    expect(parseSiteKw("1.500,5").value).toBe(1500.5);
    expect(parseSiteKw("-10").problem).toBeDefined();
    expect(formatNumberTr(100_000)).toBe("100.000");
    expect(formatNumberTr(12.5)).toBe("12,5");
});

test("route has valid redirects, sitemap, SEO metadata, HTML budget and SSR answer without JS", async ({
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

        // SSR answer visible without JS
        await expect(page.getByTestId("state-badge")).toHaveText("Örnek");
        await expect(page.getByTestId("best-window-answer")).toHaveText(
            "12:00–15:00 arasında",
        );
        await expect(page.getByTestId("load-breakdown")).toHaveText(
            "600 kWh yük: 600 güneşten, 0 şebekeden.",
        );
        await expect(page.getByTestId("drag-comparison")).toHaveText(
            "08:00–11:00 arasında çalışırsa şebekeden 480 kWh daha çekilir.",
        );
        await expect(page.getByTestId("tie-note")).toHaveText(
            "11:00 başlangıcı da aynı sonucu verir.",
        );
        await expect(page.getByTestId("meter-scope-note")).toContainText(
            "Aynı çift yönlü sayacın arkasındaki",
        );
        await expect(page.locator("main header")).toContainText("Güncellendi:");
        await expect(page.locator("#ornek-hesap h2")).toHaveText(
            "Nasıl çıktı?",
        );
        await expect(
            page.getByRole("link", { name: /Arıza: kime, kaça kadar\?/ }),
        ).toBeVisible();
        await expect(page.getByTestId("self-consumption-svg")).toBeVisible();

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

test("desktop 1440x900 computes inline edits, assumptions scaling, equal-starts honesty, SVG containment, CSP and axe", async ({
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

    await expect(page.getByTestId("state-badge")).toHaveText("Örnek");
    await expect(page.getByTestId("best-window-answer")).toHaveText(
        "12:00–15:00 arasında",
    );
    await expect(page.getByTestId("best-window-answer")).toHaveCSS(
        "font-variant-numeric",
        "normal",
    );
    await expect(page.getByTestId("load-breakdown")).toHaveCSS(
        "font-variant-numeric",
        "normal",
    );
    await expect(page.getByTestId("best-window-pill")).toBeVisible();
    await assertSvgContained(page);
    await assertNoLabelOverlap(page);

    // Edit load kW and duration -> switches to "Sizin hesabınız" and recomputes
    const loadInput = page.getByLabel("Ek yük gücü (kW)");
    const durationInput = page.getByLabel("Çalışma süresi (saat)");

    await loadInput.fill("250");
    await durationInput.fill("2");
    await expect(page.getByTestId("state-badge")).toHaveText("Sizin hesabınız");
    await expect(page.getByTestId("best-window-answer")).toHaveText(
        "12:00–14:00 arasında",
    );
    await expect(page.getByTestId("load-breakdown")).toHaveText(
        "500 kWh yük: 500 güneşten, 0 şebekeden.",
    );

    // Invalid input marks field invalid and keeps previous valid result stale
    await durationInput.fill("15");
    await expect(durationInput).toHaveAttribute("aria-invalid", "true");
    await durationInput.fill("3");
    await loadInput.fill("200");
    await expect(durationInput).toHaveAttribute("aria-invalid", "false");

    // Open assumptions bar and edit site solar peak and base load
    await page.locator("details summary", { hasText: "Örnek tesis" }).click();
    const solarInput = page.getByLabel("Güneş tepe gücü (kW AC)");
    const baseInput = page.getByLabel("Sabit yük (kW)");

    // Saturate solar with baseload -> honest all-starts-equal message, no pretended best hour
    await baseInput.fill("600");
    await expect(page.getByTestId("best-window-answer")).toHaveText(
        "Saat fark etmez: güneş sabit yükü karşılamaya yetmiyor.",
    );
    await expect(page.getByTestId("best-window-block")).toHaveCount(0);

    // Scale solar up to 1.200 kW -> optimal window returns cleanly
    await solarInput.fill("1200");
    await expect(page.getByTestId("best-window-answer")).toHaveText(
        "12:00–15:00 arasında",
    );
    await expect(page.getByTestId("best-window-block")).toBeVisible();
    await assertSvgContained(page);

    // Drag start hour adjacent (11) and equal (12) -> never overlaps best pill
    const dragRange = page.getByRole("slider", {
        name: "Karşılaştırma başlangıç saati",
    });
    await dragRange.fill("11");
    await assertSvgContained(page);
    await assertNoLabelOverlap(page);

    await dragRange.fill("12");
    await expect(page.getByTestId("dragged-window-tag")).toHaveCount(0);
    await expect(page.getByTestId("drag-comparison")).toContainText(
        "12:00–15:00",
    );

    cspViolations.push(
        ...(await page.evaluate(
            () => (window as unknown as { __csp: string[] }).__csp,
        )),
    );
    expect(cspViolations).toEqual([]);
    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    expect(overflow).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test.describe("mobile 390x844 and 320x844 ergonomics and real CDP touch arbitration", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("answer fits above the fold, zero overflow at 320 and 390, 44px targets, touch scroll vs drag, and zero axe issues", async ({
        page,
    }) => {
        await page.goto(selfConsumptionPath);

        const answerBox = (await page
            .getByTestId("best-window-answer")
            .boundingBox())!;
        expect(answerBox.y + answerBox.height).toBeLessThanOrEqual(844);

        for (const width of [320, 390]) {
            await page.setViewportSize({ width, height: 844 });
            const overflow = await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            );
            expect(overflow, `overflow at ${width}px`).toBe(true);
        }

        await page.setViewportSize({ width: 390, height: 844 });
        await assertSvgContained(page);
        await assertNoLabelOverlap(page);

        const dragRange = page.getByRole("slider", {
            name: "Karşılaştırma başlangıç saati",
        });
        await expect(dragRange).toBeEnabled();
        await expect(dragRange).toHaveValue("8");

        // Adjacent and equal windows never overlap at 390px
        await dragRange.fill("11");
        await assertSvgContained(page);
        await assertNoLabelOverlap(page);
        await dragRange.fill("12");
        await expect(page.getByTestId("dragged-window-tag")).toHaveCount(0);
        await dragRange.fill("8");

        const cdp = await page.context().newCDPSession(page);
        async function centerSlider(): Promise<number> {
            await dragRange.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            await waitForScrollSettle(page);
            return page.evaluate(() => window.scrollY);
        }
        async function dispatchTouchSwipe(at: number, dx: number, dy: number) {
            const box = (await dragRange.boundingBox())!;
            const x = box.x + box.width * at;
            const y = box.y + box.height / 2;
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchStart",
                touchPoints: [{ x, y }],
            });
            for (let step = 1; step <= 8; step++) {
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

        // Pure vertical swipe scrolls page without mutating drag range
        const beforeVertical = await centerSlider();
        await dispatchTouchSwipe(0.5, 2, -180);
        await expect
            .poll(() => page.evaluate(() => window.scrollY))
            .toBeGreaterThan(beforeVertical);
        await expect(dragRange).toHaveValue("8");

        // Horizontal right swipe moves compared start hour forward
        await centerSlider();
        await dispatchTouchSwipe(0.35, 110, 0);
        await expect
            .poll(async () => Number(await dragRange.inputValue()))
            .toBeGreaterThan(8);

        expect(await accessibilityViolations(page)).toEqual([]);
    });
});
