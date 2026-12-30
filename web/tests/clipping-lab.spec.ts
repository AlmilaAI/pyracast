import { accessibilityViolations } from "./support/accessibility";
import { expect, test } from "./support/test";
import budget from "../bundle-budget.json";
import { gzipBytes } from "../testing/bundle-budget";
import {
    clippingLabDescription,
    clippingLabPath,
    clippingLabTitle,
    clippingLabUpdated,
} from "../src/lib/clipping-lab-metadata";
import {
    evaluateClipping,
    formatCoverageSentence,
    formatLostEnergy,
    parseCloudDepth,
    formatRatio,
    parseDcAcRatio,
} from "../src/features/public-site/instruments/clipping-lab/model";

test("clipping model covers full absorption, partial absorption, unprotected loss, sub-hundredth loss, 1.0-2.0 ratio, and parsers", () => {
    // Default: DC/AC 1.4 absorbs 20% midday cloud completely (0 MWh lost).
    const absorbed = evaluateClipping(1.4, 20, 12.5);
    expect(absorbed.peakClippedMw).toBe(4);
    expect(absorbed.lostAcEnergyMwh).toBe(0);
    expect(absorbed.hasSubHundredthLoss).toBe(false);
    expect(absorbed.fullyAbsorbed).toBe(true);
    expect(absorbed.coverageKind).toBe("full");
    expect(absorbed.dcDropEnergyMwh).toBeCloseTo(absorbed.absorbedEnergyMwh, 2);
    expect(formatLostEnergy(absorbed)).toBe("0 MWh");
    expect(formatCoverageSentence(absorbed)).toContain(
        "tamamını kırpılan güç karşıladı.",
    );

    // Sub-hundredth loss is never mislabelled "0 MWh" or fully absorbed.
    const subHundredth = evaluateClipping(1.4, 1, 10.5);
    expect(subHundredth.fullyAbsorbed).toBe(false);
    expect(subHundredth.hasSubHundredthLoss).toBe(true);
    expect(subHundredth.coverageKind).toBe("partial");
    expect(formatLostEnergy(subHundredth)).toBe("< 0,01 MWh");

    // DC/AC 1.0 has zero clipping reserve -> unprotected loss.
    const unclipped = evaluateClipping(1.0, 20, 12.5);
    expect(unclipped.peakClippedMw).toBe(0);
    expect(unclipped.absorbedEnergyMwh).toBe(0);
    expect(unclipped.coverageKind).toBe("unprotected");
    expect(unclipped.lostAcEnergyMwh).toBeGreaterThan(1.8);
    expect(formatCoverageSentence(unclipped)).toContain(
        "kırpılan güç olmadığı için",
    );

    // Deep 45% cloud at DC/AC 1.4 -> partly covered, partly lost.
    const partial = evaluateClipping(1.4, 45, 12.5);
    expect(partial.coverageKind).toBe("partial");
    expect(partial.absorbedEnergyMwh).toBeGreaterThan(2);
    expect(partial.lostAcEnergyMwh).toBeGreaterThan(1);
    expect(partial.absorbedEnergyMwh + partial.lostAcEnergyMwh).toBeCloseTo(
        partial.dcDropEnergyMwh,
        1,
    );
    expect(formatCoverageSentence(partial)).toContain("kadarını kırpılan güç");

    // Custom DC/AC ratio up to 2.0 absorbs deeper clouds cleanly.
    const highRatio = evaluateClipping(2.0, 45, 12.5);
    expect(highRatio.peakClippedMw).toBe(10);
    expect(highRatio.yMaxMw).toBe(20);
    expect(highRatio.lostAcEnergyMwh).toBe(0);
    expect(highRatio.coverageKind).toBe("full");

    // The typed ratio counts as typed: 12.46 MW x 0.8 dips to 9.968 MW at 13:00, 8 kWh lost.
    const typedRatio = evaluateClipping(1.246, 20, 13);
    expect(typedRatio.dcAcRatio).toBe(1.246);
    expect(typedRatio.lostAcEnergyMwh).toBe(0.01);

    // Zero cloud -> no loss, clear sky message.
    const clear = evaluateClipping(1.4, 0, 12.5);
    expect(clear.coverageKind).toBe("none");
    expect(clear.lostAcEnergyMwh).toBe(0);
    expect(formatCoverageSentence(clear)).toContain("Bulut yok");

    // Parsers
    expect(parseDcAcRatio("1,4").value).toBe(1.4);
    expect(parseDcAcRatio("1.85").value).toBe(1.85);
    expect(parseDcAcRatio("1,246").value).toBe(1.246);
    expect(formatRatio(1.24996)).toBe("1,24996");
    expect(formatRatio(2)).toBe("2,0");
    expect(parseDcAcRatio("2").value).toBe(2);
    expect(parseDcAcRatio("0,9").problem).toBeDefined();
    expect(parseDcAcRatio("2,1").problem).toBeDefined();
    expect(parseCloudDepth("0").value).toBe(0);
    expect(parseCloudDepth("100").value).toBe(100);
    expect(parseCloudDepth("101").problem).toBeDefined();
    expect(parseCloudDepth("20,5").problem).toBeDefined();
});

test("clipping route is SSR-readable without JS, indexable, in sitemap, within HTML budget, and free of Stage B", async ({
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
        const response = await page.goto(clippingLabPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        const body = await response!.text();
        expect(gzipBytes(body)).toBeLessThanOrEqual(
            budget.instruments.htmlGzip,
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

        await expect(page.getByTestId("state-badge")).toHaveText("Örnek");
        await expect(page.locator("#tutar > span")).toHaveText("Sayaçta kayıp");
        await expect(page.getByTestId("lost-ac-energy")).toHaveText("0 MWh");
        await expect(page.getByTestId("coverage-summary")).toContainText(
            "tamamını kırpılan güç karşıladı.",
        );
        await expect(page.getByTestId("sample-plant-note")).toContainText(
            "10 MW inverter çıkışlı (AC) santral",
        );
        await expect(page.locator("main header")).toContainText("Güncellendi:");
        await expect(page.locator("#kirpma-neden-korur")).toContainText(
            "10 MW AC sınırının altına inmediği için sayaçta kayıp olmaz.",
        );

        // Next-step cost row replaces Stage B
        const nextRow = page.getByTestId("next-cost-row");
        await expect(nextRow).toContainText(
            "Sayaçta kalan eksik kaça mal olur?",
        );
        await expect(
            nextRow.getByRole("link", { name: "Enerji dengesizliği →" }),
        ).toHaveAttribute("href", "/tr/rehber/enerji-dengesizligi/");
        await expect(
            nextRow.getByRole("link", {
                name: "Plandan sapma bedeli (KÜPST) →",
            }),
        ).toHaveAttribute("href", "/tr/hesapla/kupst/");
        await expect(page.locator("main")).not.toContainText(
            "Referans karşılaştırması",
        );
        await expect(page.locator("main")).not.toContainText(
            "750 TL tabanı ne zaman öne geçer?",
        );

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
        expect(graph.some((n) => n["@type"] === "TechArticle")).toBe(true);
        expect(graph.some((n) => n["@type"] === "WebApplication")).toBe(true);
        expect(graph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);
    } finally {
        await context.close();
    }
});

test("inline DC/AC, hour and cloud controls, SVG containment, reduced motion, CSP and axe at 320, 390, 1440", async ({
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

    // Big answer visible above the fold on phone, uses normal figures, no wrap between number and unit
    const answerEl = page.getByTestId("lost-ac-energy");
    const answerBox = (await answerEl.boundingBox())!;
    expect(answerBox.y + answerBox.height).toBeLessThanOrEqual(844);
    await expect(answerEl).toHaveCSS("font-variant-numeric", "normal");
    await expect(answerEl).toHaveCSS("white-space", "nowrap");
    await expect(page.getByTestId("coverage-summary")).toHaveCSS(
        "font-variant-numeric",
        "normal",
    );
    await expect(
        page.getByRole("group", { name: "Hızlı DC/AC oranları" }),
    ).toHaveCount(0);

    // Type DC/AC 1,0 -> unprotected loss
    const ratioInput = page.getByLabel(
        "Panel/inverter gücü oranı (DC/AC, 1,0–2,0)",
    );
    const depthInput = page.getByLabel("Bulut karartması (%)");
    await ratioInput.fill("1,0");
    await expect(page.getByTestId("state-badge")).toHaveText("Sizin hesabınız");
    await expect(page.getByTestId("ac-loss-band")).toBeVisible();
    await expect(page.getByTestId("coverage-summary")).toContainText(
        "kırpılan güç olmadığı için",
    );

    // Type custom DC/AC 1,8 and deep 40% cloud -> fully covered
    await ratioInput.fill("1,8");
    await depthInput.fill("40");
    await expect(answerEl).toHaveText("0 MWh");
    await expect(page.getByTestId("coverage-summary")).toContainText(
        "tamamını kırpılan güç karşıladı.",
    );

    // Move cloud to morning 09:00 via select -> loss appears
    await page.getByLabel("Bulut geçiş saati").selectOption("9");
    await expect(answerEl).not.toHaveText("0 MWh");
    await expect(page.getByTestId("ac-loss-band")).toBeVisible();

    // Drag cloud back to midday and depth to 0 via sliders
    await page
        .getByRole("slider", { name: "Bulut saatini sürükleyin" })
        .fill("12.5");
    await page
        .getByRole("slider", { name: "Bulut karartması yüzde" })
        .fill("0");
    await expect(answerEl).toHaveText("0 MWh");
    await expect(page.getByTestId("coverage-summary")).toContainText(
        "Bulut yok",
    );

    // Restore 1,4 / 20% for layout & a11y checks
    await ratioInput.fill("1,4");
    await depthInput.fill("20");

    // Reduced motion disables cloud transitions
    await page.emulateMedia({ reducedMotion: "reduce" });
    const duration = await page
        .getByTestId("cloud-indicator")
        .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(duration).toBe("0s");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    for (const width of [320, 390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(overflow, `overflow at ${width}px`).toBe(true);

        const svgIssues = await page
            .getByTestId("clipping-svg")
            .evaluate((svg) => {
                const rect = svg.getBoundingClientRect();
                const bad: string[] = [];
                for (const el of svg.querySelectorAll("text")) {
                    const r = el.getBoundingClientRect();
                    if (
                        r.left < rect.left - 2 ||
                        r.right > rect.right + 2 ||
                        r.top < rect.top - 2 ||
                        r.bottom > rect.bottom + 2
                    ) {
                        bad.push(el.textContent ?? "");
                    }
                }
                return bad;
            });
        expect(svgIssues, `svg labels at ${width}px`).toEqual([]);

        if (width !== 320) {
            expect(
                await accessibilityViolations(page),
                `a11y at ${width}px`,
            ).toEqual([]);
        }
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

test.describe("CDP touch arbitration on clipping-lab cloud DragRange", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("vertical swipe scrolls page without mutating cloud hour, horizontal swipe moves cloud", async ({
        page,
    }) => {
        await page.goto(clippingLabPath);

        const cloudRange = page.getByRole("slider", {
            name: "Bulut saatini sürükleyin",
        });
        await expect(cloudRange).toBeEnabled();
        await expect(cloudRange).toHaveValue("12.5");
        await expect(cloudRange).toHaveCSS("touch-action", "pan-y pinch-zoom");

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
            await cloudRange.evaluate((el) =>
                el.scrollIntoView({ block: "center", behavior: "instant" }),
            );
            await settleScroll();
            const startScroll = await page.evaluate(() => window.scrollY);
            const box = (await cloudRange.boundingBox())!;
            const x = box.x + box.width * at;
            const y = box.y + box.height / 2;
            // The vertical fling can outlast touchEnd and pause between compositor updates.
            const fling =
                Math.abs(dy) > Math.abs(dx)
                    ? await page.evaluateHandle(() => {
                          const end = Promise.withResolvers<void>();
                          document.addEventListener(
                              "scrollend",
                              () => end.resolve(),
                              {
                                  once: true,
                              },
                          );
                          return end;
                      })
                    : null;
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
            if (fling) {
                await fling.evaluate((end) => end.promise);
                await fling.dispose();
            }
            return startScroll;
        }

        const beforeVertical = await swipe(0.5, 2, -180);
        await expect
            .poll(() => page.evaluate(() => window.scrollY))
            .toBeGreaterThan(beforeVertical);
        await expect(cloudRange).toHaveValue("12.5");

        const beforeHorizontal = await swipe(0.5, -90, 2);
        await expect(cloudRange).not.toHaveValue("12.5");
        await settleScroll();
        expect(
            Math.abs(
                (await page.evaluate(() => window.scrollY)) - beforeHorizontal,
            ),
        ).toBeLessThanOrEqual(2);
    });
});
