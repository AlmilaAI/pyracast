import Decimal from "big.js";
import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import { imbalanceOfHour, imbalanceRules } from "../src/lib/imbalance";
import { kupstOfHour, kupstRules } from "../src/lib/kupst";
import {
    clippingLabDescription,
    clippingLabPath,
    clippingLabTitle,
    clippingLabUpdated,
} from "../src/lib/clipping-lab-metadata";
import { marketHours } from "../src/features/public-site/instruments/market-days";
import { buildMarketTable } from "../src/features/public-site/instruments/clipping-lab/market-table";
import {
    MARKET_PRESETS,
    PLAN_SOLD_MWH,
    computeBaselineDeltas,
    createSnapshot,
    evaluateClipping,
    evaluateMarketComparison,
    formatLostEnergy,
    formatSignedMw,
    formatSignedMwh,
    formatSignedTl,
    formatTl,
} from "../src/features/public-site/instruments/clipping-lab/model";

test("Stage A, Stage B (real TR rules & market-days), missing-rule refusal, and pinned baseline deltas satisfy exact invariants", () => {
    // Stage A: DC/AC 1.4 absorbs a 20% midday cloud completely (0.00 MWh AC loss).
    const absorbed = evaluateClipping(1.4, 20, 12.5);
    expect(absorbed.peakClippedMw).toBe(4);
    expect(absorbed.lostAcEnergyMwh).toBe(0);
    expect(absorbed.hasSubHundredthLoss).toBe(false);
    expect(absorbed.fullyAbsorbed).toBe(true);
    expect(absorbed.peakAbsorbedMw).toBeCloseTo(2.78, 2);
    expect(absorbed.acAtCloudCenterMw).toBe(10);

    // Stage A regression: tiny positive unrounded loss (0.00365 MWh) is never mislabelled "fully absorbed".
    const subHundredth = evaluateClipping(1.4, 1, 10.5);
    expect(subHundredth.fullyAbsorbed).toBe(false);
    expect(subHundredth.hasSubHundredthLoss).toBe(true);
    expect(formatLostEnergy(subHundredth)).toBe("< 0,01 MWh");

    // Stage A: DC/AC 1.0 has zero clipping reserve, so the same cloud loses MWh directly.
    const unclipped = evaluateClipping(1.0, 20, 12.5);
    expect(unclipped.peakClippedMw).toBe(0);
    expect(unclipped.peakAbsorbedMw).toBe(0);
    expect(unclipped.fullyAbsorbed).toBe(false);
    expect(unclipped.lostAcEnergyMwh).toBeGreaterThan(1.8);
    expect(unclipped.acAtCloudCenterMw).toBeLessThan(8.2);

    // Stage A: Deep 45% cloud or morning 09:00 cloud pierces below the 10 MW AC cap even at DC/AC 1.4.
    const deepCloud = evaluateClipping(1.4, 45, 12.5);
    expect(deepCloud.peakAbsorbedMw).toBeGreaterThan(3);
    expect(deepCloud.lostAcEnergyMwh).toBeGreaterThan(1);
    const morningCloud = evaluateClipping(1.4, 20, 9.0);
    expect(morningCloud.lostAcEnergyMwh).toBeGreaterThan(0.5);

    // Missing or partial market rules refuse to fabricate hardcoded costs.
    expect(buildMarketTable(undefined)).toBeNull();
    expect(buildMarketTable({})).toBeNull();

    // Every preset matches the real EPİAŞ market-days.json sample verbatim.
    for (const preset of MARKET_PRESETS) {
        const sample = marketHours(preset.day, preset.hour, preset.hour)[0];
        expect(sample, `${preset.day} ${preset.hour}:00`).toBeDefined();
        expect(preset.dayAheadPrice).toBe(sample!.dayAheadPrice);
        expect(preset.systemMarginalPrice).toBe(sample!.systemMarginalPrice);
        expect(preset.direction).toBe(sample!.direction);
    }

    const realBook = readBundle().ruleData.rules;
    const marketTable = buildMarketTable(realBook)!;
    expect(marketTable).not.toBeNull();

    // Exhaustive equivalence: every 0.1 MWh step across all 3 presets matches kupstOfHour + imbalanceOfHour
    // evaluated against the real TR rule register on each preset's own date.
    for (const preset of MARKET_PRESETS) {
        const kRules = kupstRules(realBook, "licensed", false, preset.day)!;
        const iRules = imbalanceRules(realBook, preset.direction, preset.day)!;
        for (let tenths = 0; tenths <= 140; tenths++) {
            const producedMwh = tenths / 10;
            const res = evaluateMarketComparison(
                preset.id,
                producedMwh,
                marketTable,
            );
            const expectedKupst = kupstOfHour(
                {
                    planMwh: PLAN_SOLD_MWH,
                    producedMwh,
                    dayAheadPrice: preset.dayAheadPrice,
                    systemMarginalPrice: preset.systemMarginalPrice,
                },
                kRules,
            );
            const expectedImb = imbalanceOfHour(
                {
                    soldMwh: PLAN_SOLD_MWH,
                    producedMwh,
                    dayAheadPrice: preset.dayAheadPrice,
                    systemMarginalPrice: preset.systemMarginalPrice,
                    direction: preset.direction,
                    inGroup: false,
                },
                iRules,
            );
            expect(res.kupstAmount).toBe(
                new Decimal(expectedKupst.amount).round(2).toNumber(),
            );
            expect(res.imbalanceNetLoss).toBe(
                new Decimal(expectedImb.netLoss).round(2).toNumber(),
            );
            expect(res.imbalanceEpiasDirection).toBe(
                expectedImb.epiasDirection,
            );
        }
    }

    // Stage B: 10 Dec 2026 12:00 (PTF 2450, SMF 3200, deficit), 8 MWh short vs 12 MWh surplus.
    const highPtf = evaluateMarketComparison("high-ptf", 8, marketTable);
    expect(highPtf.kupstAmount).toBe(192);
    expect(highPtf.imbalanceNetLoss).toBe(1884);
    expect(highPtf.totalNetLossTl).toBe(2076);
    expect(highPtf.kupstFloorActive).toBe(false);
    expect(highPtf.largerBill).toBe("imbalance");

    const highPtfSurplus = evaluateMarketComparison(
        "high-ptf",
        12,
        marketTable,
    );
    expect(highPtfSurplus.kupstAmount).toBe(192);
    expect(highPtfSurplus.imbalanceNetLoss).toBe(147);
    expect(highPtfSurplus.kupstFloorActive).toBe(false);
    expect(highPtfSurplus.largerBill).toBe("kupst");
    expect(highPtfSurplus.imbalanceEpiasDirection).toBe("pays");

    // Near-equal comparison (112 vs 110.25 at 11.5 MWh) uses percentage instead of "1,0×".
    const nearEqual = evaluateMarketComparison("high-ptf", 11.5, marketTable);
    expect(nearEqual.ratioLabel).not.toContain("1,0×");
    expect(nearEqual.ratioLabel).toContain("%");

    // Stage B: 8 Nov 2026 14:00 (PTF 187, SMF 1.39, surplus), 8 MWh -> 750 TL floor flips ranking.
    const lowPtf = evaluateMarketComparison("low-ptf-floor", 8, marketTable);
    expect(lowPtf.kupstAmount).toBe(45);
    expect(lowPtf.imbalanceNetLoss).toBe(11.22);
    expect(lowPtf.totalNetLossTl).toBe(56.22);
    expect(lowPtf.kupstFloorActive).toBe(true);
    expect(lowPtf.largerBill).toBe("kupst");

    // Stage B: Both tolerance edges (9.2 MWh & 10.8 MWh) zero KÜPST while imbalance remains nonzero.
    const lowEdge = evaluateMarketComparison("high-ptf", 9.2, marketTable);
    expect(lowEdge.kupstAmount).toBe(0);
    expect(lowEdge.imbalanceNetLoss).toBe(753.6);
    const highEdge = evaluateMarketComparison("high-ptf", 10.8, marketTable);
    expect(highEdge.kupstAmount).toBe(0);
    expect(highEdge.imbalanceNetLoss).toBe(58.8);

    // Stage B: 1 Nov 2026 12:00 (PTF 324.99, SMF 100, surplus): KÜPST > imbalance at 8 MWh, flips at 12 MWh.
    const noonShort = evaluateMarketComparison("noon-surplus", 8, marketTable);
    expect(noonShort.kupstAmount).toBe(45);
    expect(noonShort.imbalanceNetLoss).toBe(19.5);
    expect(noonShort.largerBill).toBe("kupst");
    const noonLong = evaluateMarketComparison("noon-surplus", 12, marketTable);
    expect(noonLong.kupstAmount).toBe(45);
    expect(noonLong.imbalanceNetLoss).toBe(461.98);
    expect(noonLong.imbalanceEpiasDirection).toBe("pays");
    expect(noonLong.largerBill).toBe("imbalance");

    // Module 1: Pinned baseline exact signed deltas.
    const baseSnap = createSnapshot(absorbed, highPtf);
    const nextSnap = createSnapshot(unclipped, lowPtf);
    const deltas = computeBaselineDeltas(nextSnap, baseSnap);
    expect(formatSignedTl(deltas.kupstAmount!)).toBe("−147,00 TL fark");
    expect(formatSignedTl(deltas.imbalanceLoss!)).toBe("−1.872,78 TL fark");
    expect(formatSignedTl(deltas.totalNetLossTl!)).toBe("−2.019,78 TL fark");
    expect(formatSignedMw(deltas.peakAbsorbedMw)).toBe("−2,78 MW");
    expect(formatSignedMwh(deltas.lostAcEnergyMwh)).toMatch(/^\+1,\d\d MWh$/);
    expect(formatTl(highPtf.imbalanceNetLoss)).toBe("1.884,00 TL");
});

test("clipping lab is SSR-readable without JavaScript, indexable, in sitemap, and linked from guide index", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/tr/hesapla/kirpma", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        clippingLabPath,
    );

    const switchEn = await request.get(`${clippingLabPath}?language=en`, {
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
            block.includes(`<loc>https://pyracast.app${clippingLabPath}</loc>`),
        );
    expect(entry).toContain(`<lastmod>${clippingLabUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();

        await page.goto("/tr/rehber/");
        await expect(
            page.locator(`main #hesaplayicilar a[href="${clippingLabPath}"]`),
        ).toHaveCount(1);
        await expect(
            page.locator(`main #plan a[href="${clippingLabPath}"]`),
        ).toHaveCount(1);

        const response = await page.goto(clippingLabPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        await expect(page).toHaveTitle(`${clippingLabTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${clippingLabPath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            clippingLabDescription,
        );

        await expect(page.locator("h1")).toBeVisible();
        await expect(page.getByTestId("synthetic-disclaimer")).toContainText(
            "kendi santralinizde oranlar farklı olabilir",
        );
        await expect(page.getByTestId("lost-ac-energy")).toHaveText("0,00 MWh");
        await expect(page.getByTestId("imbalance-loss")).toHaveText(
            "1.884,00 TL",
        );
        await expect(page.getByTestId("kupst-amount")).toHaveText("192,00 TL");
        await expect(page.getByTestId("preset-prices")).toBeVisible();
        await expect(page.getByTestId("pin-strip")).toBeHidden();
        await expect(page.getByTestId("rules-2027-note")).toContainText(
            "Kasım–Aralık 2026 kurallarıyla hesaplar",
        );

        const tableBox = await page
            .getByTestId("worked-table")
            .evaluate((table) => {
                const cells = [...table.querySelectorAll("td")].map((cell) => {
                    const rect = cell.getBoundingClientRect();
                    return { left: rect.left, right: rect.right };
                });
                return {
                    scrollWidth: document.documentElement.scrollWidth,
                    innerWidth: window.innerWidth,
                    maxCellRight: Math.max(...cells.map((c) => c.right)),
                    minCellLeft: Math.min(...cells.map((c) => c.left)),
                };
            });
        expect(tableBox.scrollWidth).toBeLessThanOrEqual(tableBox.innerWidth);
        expect(tableBox.maxCellRight).toBeLessThanOrEqual(tableBox.innerWidth);
        expect(tableBox.minCellLeft).toBeGreaterThanOrEqual(0);

        const graph = await page
            .locator('script[type="application/ld+json"]')
            .evaluateAll((nodes) =>
                nodes.flatMap((node) => {
                    const parsed = JSON.parse(node.textContent || "{}");
                    return Array.isArray(parsed["@graph"])
                        ? parsed["@graph"]
                        : [parsed];
                }),
            );
        expect(graph.some((node) => node["@type"] === "TechArticle")).toBe(
            true,
        );
        expect(graph.some((node) => node["@type"] === "WebApplication")).toBe(
            true,
        );
        expect(graph.some((node) => node["@type"] === "BreadcrumbList")).toBe(
            true,
        );
    } finally {
        await context.close();
    }
});

test("Stage A clipping, Stage B 750 TL floor & non-floor surplus, pinned deltas, CTA contrast, SVG containment, reduced motion, and zero overflow/axe/CSP at 390px and 1440px", async ({
    page,
}) => {
    const consoleErrors: string[] = [];
    const pageErrors: string[] = [];
    const cspViolations: string[] = [];

    page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (error) => pageErrors.push(error.message));
    await page.addInitScript(() => {
        document.addEventListener("securitypolicyviolation", (event) => {
            (
                window as unknown as { __cspViolations?: string[] }
            ).__cspViolations = [
                ...((window as unknown as { __cspViolations?: string[] })
                    .__cspViolations ?? []),
                `${event.violatedDirective}: ${event.blockedURI}`,
            ];
        });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(clippingLabPath);

    // Default initial state: DC/AC 1.4 absorbs 20% cloud -> 0,00 MWh lost; high-PTF imbalance > KÜPST.
    await expect(page.getByTestId("dc-ac-1-4")).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    await expect(page.getByTestId("peak-clipped-mw")).toHaveText("4,00 MW");
    await expect(page.getByTestId("peak-absorbed-mw")).toHaveText("2,78 MW");
    await expect(page.getByTestId("lost-ac-energy")).toHaveText("0,00 MWh");
    await expect(page.getByTestId("absorbed-band")).toBeVisible();
    await expect(page.getByTestId("imbalance-loss")).toHaveText("1.884,00 TL");
    await expect(page.getByTestId("kupst-amount")).toHaveText("192,00 TL");
    await expect(page.getByTestId("market-verdict")).toContainText(
        "Dengesizlik daha pahalı",
    );

    // Regression P1 #3: CTA primary link text color must contrast against its dark background (never 1:1 inherit).
    const ctaColors = await page.getByTestId("cta-primary").evaluate((el) => {
        const s = getComputedStyle(el);
        return { color: s.color, bg: s.backgroundColor };
    });
    expect(ctaColors.color).not.toBe(ctaColors.bg);
    expect(ctaColors.color).toBe("rgb(255, 255, 255)");

    // Pin baseline and verify instant signed deltas (both top strip and inline metric deltas).
    const pinButton = page.getByTestId("pin-baseline-button");
    await expect(pinButton).toHaveText("Bu durumu sabitle");
    await expect(pinButton).toHaveAttribute("aria-pressed", "false");
    await pinButton.click();
    await expect(pinButton).toHaveText("Sabitlemeyi kaldır");
    await expect(pinButton).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("delta-lost-mwh")).toHaveText("0,00 MWh");
    await expect(page.getByTestId("delta-total")).toHaveText("0,00 TL fark");

    // Regression P1 #1: High PTF + 12 MWh -> KÜPST (192 TL) > Imbalance (147 TL), floor is NOT active!
    await page.getByRole("button", { name: "12,0 MWh", exact: true }).click();
    await expect(page.getByTestId("kupst-amount")).toHaveText("192,00 TL");
    await expect(page.getByTestId("imbalance-loss")).toHaveText("147,00 TL");
    await expect(page.getByTestId("market-verdict")).toContainText(
        "KÜPST daha pahalı",
    );
    await expect(page.getByTestId("market-verdict")).toContainText(
        "taban devre dışı",
    );
    await expect(page.getByTestId("market-verdict")).not.toContainText(
        "750 TL",
    );
    await expect(page.getByTestId("imbalance-direction-note")).toContainText(
        "EPİAŞ öder",
    );

    // Switch back to 8,0 MWh and test third preset (noon-surplus): KÜPST > imbalance at 8 MWh, flips at 12 MWh.
    await page.getByRole("button", { name: "8,0 MWh", exact: true }).click();
    await page.getByTestId("preset-noon-surplus").click();
    await expect(page.getByTestId("kupst-amount")).toHaveText("45,00 TL");
    await expect(page.getByTestId("imbalance-loss")).toHaveText("19,50 TL");
    await expect(page.getByTestId("market-verdict")).toContainText(
        "750 TL/MWh taban fiyatı devrede",
    );
    await page.getByRole("button", { name: "12,0 MWh", exact: true }).click();
    await expect(page.getByTestId("imbalance-loss")).toHaveText("461,98 TL");
    await expect(page.getByTestId("market-verdict")).toContainText(
        "Dengesizlik daha pahalı",
    );

    // Switch DC/AC to 1.0 -> AC loss jumps and signed delta updates immediately.
    await page.getByTestId("dc-ac-1-0").click();
    await expect(page.getByTestId("peak-clipped-mw")).toHaveText("0,00 MW");
    await expect(page.getByTestId("peak-absorbed-mw")).toHaveText("0,00 MW");
    await expect(page.getByTestId("ac-loss-band")).toBeVisible();
    await expect(page.getByTestId("delta-absorbed-mw")).toHaveText("−2,78 MW");
    await expect(page.getByTestId("delta-lost-mwh")).toHaveText(
        /^\+1,\d\d MWh$/,
    );
    await expect(page.getByTestId("inline-delta-lost-mwh")).toContainText(
        "+1,",
    );

    // Switch Stage B to low-PTF preset at 8 MWh -> 750 TL floor makes KÜPST larger than imbalance!
    await page.getByRole("button", { name: "8,0 MWh", exact: true }).click();
    await page.getByTestId("preset-low-ptf-floor").click();
    await expect(page.getByTestId("kupst-amount")).toHaveText("45,00 TL");
    await expect(page.getByTestId("imbalance-loss")).toHaveText("11,22 TL");
    await expect(page.getByTestId("kupst-base-price")).toHaveText(
        "750,00 TL/MWh",
    );
    await expect(page.getByTestId("market-verdict")).toContainText(
        "KÜPST daha pahalı",
    );
    await expect(page.getByTestId("delta-kupst")).toHaveText("−147,00 TL fark");
    await expect(page.getByTestId("delta-imbalance")).toHaveText(
        "−1.872,78 TL fark",
    );
    await expect(page.getByTestId("delta-total")).toHaveText(
        "−2.019,78 TL fark",
    );
    await expect(page.getByTestId("inline-delta-total")).toContainText(
        "−2.019,78 TL fark",
    );

    // Verify steppers and quick chips meet >= 48px touch targets and update values cleanly.
    const incDepth = page.getByRole("button", {
        name: "Bulut derinliğini yüzde 5 artır",
    });
    const incDepthBox = (await incDepth.boundingBox())!;
    expect(incDepthBox.width).toBeGreaterThanOrEqual(48);
    expect(incDepthBox.height).toBeGreaterThanOrEqual(48);
    await incDepth.click();
    await expect(
        page.getByRole("slider", { name: "Bulut derinliği yüzde" }),
    ).toHaveValue("25");

    const tolChip = page.getByRole("button", { name: "9,2 MWh (%8 sınır)" });
    const tolChipBox = (await tolChip.boundingBox())!;
    expect(tolChipBox.height).toBeGreaterThanOrEqual(48);
    await tolChip.click();
    await expect(page.getByTestId("kupst-amount")).toHaveText("0,00 TL");
    await expect(page.getByTestId("market-verdict")).toHaveText(
        "Dengesizlik daha pahalı — yalnızca dengesizlik (KÜPST tolerans içinde)",
    );
    await expect(page.getByTestId("market-verdict")).not.toContainText("))");

    // Cloud callout carries a visible theme-token halo behind digits and comparison table h3 has vertical breathing room
    const cloudHalo = await page
        .locator('[data-testid="cloud-indicator"] text')
        .evaluate((el) => {
            const style = getComputedStyle(el);
            const chartBox = el.closest("svg")?.parentElement;
            return {
                strokeAttr: el.getAttribute("stroke"),
                strokeColor: style.stroke,
                strokeWidth: Number.parseFloat(style.strokeWidth),
                paintOrder: style.paintOrder,
                surfaceBg: chartBox
                    ? getComputedStyle(chartBox).backgroundColor
                    : "",
            };
        });
    expect(cloudHalo.strokeAttr).toBe("var(--paper)");
    expect(cloudHalo.strokeColor).toBe(cloudHalo.surfaceBg);
    expect(cloudHalo.strokeWidth).toBeGreaterThanOrEqual(4);
    expect(cloudHalo.paintOrder).toContain("stroke");

    const tableHeading = await page
        .locator("#taban-ne-zaman-cevirir h3")
        .evaluate((el) => {
            const style = getComputedStyle(el);
            return {
                marginTop: Number.parseFloat(style.marginTop),
                fontSize: Number.parseFloat(style.fontSize),
            };
        });
    expect(tableHeading.marginTop).toBeGreaterThanOrEqual(20);
    expect(tableHeading.fontSize).toBeGreaterThanOrEqual(20);

    // Unpin removes delta grid cleanly.
    await pinButton.click();
    await expect(pinButton).toHaveText("Bu durumu sabitle");
    await expect(page.getByTestId("delta-grid")).toHaveCount(0);

    // Verify prefers-reduced-motion disables cloud marker transitions.
    await page.emulateMedia({ reducedMotion: "reduce" });
    const cloudTransition = await page
        .getByTestId("cloud-indicator")
        .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(cloudTransition).toBe("0s");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    // Check SVG label containment, zero horizontal overflow, and zero axe violations at 390px and 1440px.
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        await page.evaluate(async () => {
            await document.fonts.ready;
        });

        const svgCheck = await page
            .locator("[data-clipping-lab-instrument] svg")
            .evaluate((svg) => {
                const rect = svg.getBoundingClientRect();
                const labels = [...svg.querySelectorAll("text")].map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: el.textContent ?? "",
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                    };
                });
                return {
                    left: rect.left,
                    right: rect.right,
                    top: rect.top,
                    bottom: rect.bottom,
                    labels,
                };
            });
        for (const label of svgCheck.labels) {
            expect(
                label.left,
                `SVG label "${label.text}" clipped left at ${width}px`,
            ).toBeGreaterThanOrEqual(svgCheck.left - 2);
            expect(
                label.right,
                `SVG label "${label.text}" clipped right at ${width}px`,
            ).toBeLessThanOrEqual(svgCheck.right + 2);
            expect(
                label.top,
                `SVG label "${label.text}" clipped top at ${width}px`,
            ).toBeGreaterThanOrEqual(svgCheck.top - 2);
            expect(
                label.bottom,
                `SVG label "${label.text}" clipped bottom at ${width}px`,
            ).toBeLessThanOrEqual(svgCheck.bottom + 2);
        }

        const overflow = await page.evaluate(() => ({
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
        }));
        expect(overflow.scrollWidth, `overflow at ${width}px`).toBe(
            overflow.innerWidth,
        );

        expect(
            await accessibilityViolations(page),
            `a11y violations at ${width}px`,
        ).toEqual([]);
    }

    const reportedCsp = await page.evaluate(
        () =>
            (window as unknown as { __cspViolations?: string[] })
                .__cspViolations ?? [],
    );
    cspViolations.push(...reportedCsp);
    expect(consoleErrors).toEqual([]);
    expect(pageErrors).toEqual([]);
    expect(cspViolations).toEqual([]);
});

test.describe("CDP real touch arbitration on clipping-lab DragRange", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("vertical and diagonal swipes scroll the page without changing slider, horizontal swipe drags cleanly", async ({
        page,
    }) => {
        await page.goto(clippingLabPath);

        const range = page.getByRole("slider", {
            name: "Bulut derinliği yüzde",
        });
        await expect(range).toBeEnabled();
        await expect(range).toHaveValue("20");
        await expect(range).toHaveCSS("touch-action", "pan-y pinch-zoom");

        const cdp = await page.context().newCDPSession(page);
        async function settleScroll() {
            await page.evaluate(
                () =>
                    new Promise<void>((resolve) => {
                        let last = window.scrollY;
                        let same = 0;
                        const tick = () => {
                            if (window.scrollY === last) same++;
                            else {
                                last = window.scrollY;
                                same = 0;
                            }
                            if (same >= 3) resolve();
                            else requestAnimationFrame(tick);
                        };
                        requestAnimationFrame(tick);
                    }),
            );
        }
        async function swipe(at: number, dx: number, dy: number) {
            await settleScroll();
            await range.evaluate((el) =>
                el.scrollIntoView({ block: "center", behavior: "instant" }),
            );
            await settleScroll();
            const startScroll = await page.evaluate(() => scrollY);
            const box = (await range.boundingBox())!;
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
            return startScroll;
        }

        // Vertical swipe scrolls page and leaves slider at 20.
        const beforeVertical = await swipe(0.5, 3, -200);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(beforeVertical);
        await expect(range).toHaveValue("20");

        // Diagonal vertical-dominant swipe also scrolls without mutating slider.
        const beforeDiagonal = await swipe(0.5, 18, -160);
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(beforeDiagonal);
        await expect(range).toHaveValue("20");

        // Horizontal swipe moves slider value cleanly without page scroll.
        const beforeHorizontal = await swipe(0.45, 70, 2);
        await expect(range).not.toHaveValue("20");
        expect(
            Math.abs((await page.evaluate(() => scrollY)) - beforeHorizontal),
        ).toBeLessThanOrEqual(1);
    });
});
