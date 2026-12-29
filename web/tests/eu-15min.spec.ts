import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import {
    DEFAULT_QUARTER_TENTHS,
    HOURLY_TOTAL_TENTHS,
    QUARTER_MAX_TENTHS,
    SDAC_FLOOR_EUR,
    evaluateStage6a,
    evaluateStage6b,
    formatEurCents,
    formatMw,
    formatMwh,
    rebalanceTenths,
    type QuarterIndex,
    type QuarterTenths,
} from "../src/features/public-site/instruments/eu15/model";
import {
    eu15Description,
    eu15Path,
    eu15Title,
    eu15Updated,
} from "../src/lib/eu15-metadata";

test("Stage 6A model preserves exact 6.0 MWh hourly sum across all quarter adjustments", () => {
    const base = evaluateStage6a(DEFAULT_QUARTER_TENTHS);
    expect(formatMwh(base.hourlySumTenths)).toBe("6.0 MWh");
    expect(formatMwh(base.hourlyErrorTenths)).toBe("0.0 MWh");
    expect(formatMwh(base.sumAbsQuarterErrorTenths)).toBe("3.0 MWh");
    expect(base.quarters.map((q) => formatMw(q.powerTenthsMw))).toEqual([
        "8.8 MW",
        "3.6 MW",
        "9.2 MW",
        "2.4 MW",
    ]);

    let state: QuarterTenths = DEFAULT_QUARTER_TENTHS;
    for (const index of [0, 1, 2, 3] as QuarterIndex[]) {
        for (let target = 0; target <= QUARTER_MAX_TENTHS; target++) {
            const next = rebalanceTenths(state, index, target);
            expect(next[index]).toBe(target);
            const sum = next[0] + next[1] + next[2] + next[3];
            expect(sum).toBe(HOURLY_TOTAL_TENTHS);
            for (const q of next) {
                expect(q).toBeGreaterThanOrEqual(0);
                expect(q).toBeLessThanOrEqual(QUARTER_MAX_TENTHS);
            }
            const summary = evaluateStage6a(next);
            expect(summary.hourlySumTenths).toBe(HOURLY_TOTAL_TENTHS);
            expect(summary.hourlyErrorTenths).toBe(0);
            state = next;
        }
    }
});

test("Stage 6B model computes exact signed revenue, EEG Anlage 1 premium, and unclamped SDAC floor", () => {
    const merchantNeg = evaluateStage6b("merchant", -45, "inject");
    expect(formatEurCents(merchantNeg.injectCents, true)).toBe("−€270.00");
    expect(formatEurCents(merchantNeg.curtailCents, true)).toBe("€0.00");
    expect(formatEurCents(merchantNeg.curtailAdvantageCents, true)).toBe(
        "+€270.00",
    );
    expect(merchantNeg.thresholdLabel).toBe("Breakeven");
    expect(merchantNeg.thresholdEurPerMwh).toBe(0);

    // Negative prices pass through unclamped even down to the -600 EUR/MWh SDAC floor
    const merchantFloor = evaluateStage6b("merchant", SDAC_FLOOR_EUR, "inject");
    expect(formatEurCents(merchantFloor.injectCents, true)).toBe("−€3,600.00");

    // EEG Anlage 1: €70 award - €50 solar market value = +€20/MWh market premium above €0
    const eegZero = evaluateStage6b("eeg", 0, "inject");
    expect(formatEurCents(eegZero.injectCents, true)).toBe("+€120.00");
    expect(eegZero.thresholdLabel).toBe("Support cutoff");
    expect(eegZero.shouldCurtail).toBe(false);

    const eegPos20 = evaluateStage6b("eeg", 20, "inject");
    expect(formatEurCents(eegPos20.injectCents, true)).toBe("+€240.00");

    const eegPos40 = evaluateStage6b("eeg", 40, "inject");
    expect(formatEurCents(eegPos40.injectCents, true)).toBe("+€360.00");

    const eegNeg = evaluateStage6b("eeg", -45, "inject");
    expect(formatEurCents(eegNeg.injectCents, true)).toBe("−€270.00");
    expect(formatEurCents(eegNeg.curtailCents, true)).toBe("€0.00");
    expect(eegNeg.shouldCurtail).toBe(true);

    const ppaNeg = evaluateStage6b("fixed-ppa", -45, "curtail");
    expect(formatEurCents(ppaNeg.injectCents, true)).toBe("+€390.00");
    expect(formatEurCents(ppaNeg.curtailCents, true)).toBe("+€660.00");
    expect(formatEurCents(ppaNeg.activeCents, true)).toBe("+€660.00");
    expect(formatEurCents(ppaNeg.curtailAdvantageCents, true)).toBe("+€270.00");
    expect(ppaNeg.thresholdLabel).toBe("Buyback breakeven");

    const ppaPos = evaluateStage6b("fixed-ppa", 40, "curtail");
    expect(formatEurCents(ppaPos.injectCents, true)).toBe("+€390.00");
    expect(formatEurCents(ppaPos.curtailCents, true)).toBe("+€150.00");
    expect(formatEurCents(ppaPos.curtailAdvantageCents, true)).toBe("−€240.00");
});

test("formatEurCents formats zero, grouping boundaries, signs, and cents padding", () => {
    expect(formatEurCents(0)).toBe("€0.00");
    expect(formatEurCents(0, true)).toBe("€0.00");
    expect(formatEurCents(-0)).toBe("€0.00");
    expect(formatEurCents(5)).toBe("€0.05");
    expect(formatEurCents(5, true)).toBe("+€0.05");
    expect(formatEurCents(-5)).toBe("−€0.05");
    expect(formatEurCents(999)).toBe("€9.99");
    expect(formatEurCents(1000)).toBe("€10.00");
    expect(formatEurCents(99999)).toBe("€999.99");
    expect(formatEurCents(100000)).toBe("€1,000.00");
    expect(formatEurCents(1234567)).toBe("€12,345.67");
    expect(formatEurCents(1234567, true)).toBe("+€12,345.67");
    expect(formatEurCents(-1234567)).toBe("−€12,345.67");
    expect(formatEurCents(-1234567, true)).toBe("−€12,345.67");
    expect(formatEurCents(123456789)).toBe("€1,234,567.89");
    expect(formatEurCents(-123456789, true)).toBe("−€1,234,567.89");
});

test("eu-15min is SSR-readable without JavaScript, indexable, and has valid SEO metadata and OG image", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/eu-15min", { maxRedirects: 0 });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        eu15Path,
    );

    const switchTr = await request.get(`${eu15Path}?language=tr`, {
        maxRedirects: 0,
    });
    expect(switchTr.status()).toBe(307);
    expect(new URL(switchTr.headers().location!, "http://x").pathname).toBe(
        "/tr/",
    );

    const og = await request.get("/solar/eu-15min-cover-og.jpg");
    expect(og.status()).toBe(200);
    expect(og.headers()["content-type"]).toContain("image/jpeg");

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(`<loc>https://pyracast.app${eu15Path}</loc>`),
        );
    expect(entry).toContain(`<lastmod>${eu15Updated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        await page.goto("/tr/rehber/");
        await expect(page.locator(`a[href="${eu15Path}"]`)).toHaveCount(0);
        await expect(page.locator("main")).not.toContainText("eu-15min");

        const response = await page.goto(eu15Path);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        await expect(page).toHaveTitle(`${eu15Title} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "en");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${eu15Path}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            eu15Description,
        );
        await expect(page.locator('meta[property="og:image"]')).toHaveAttribute(
            "content",
            "https://pyracast.app/solar/eu-15min-cover-og.jpg",
        );
        await expect(page.locator("h1")).toBeVisible();
        await expect(page.getByTestId("hourly-sum")).toHaveText("6.0 MWh");
        await expect(page.getByTestId("quarter-abs-error")).toHaveText(
            "3.0 MWh",
        );
        await expect(page.getByTestId("inject-revenue")).toHaveText("−€270.00");
        await expect(page.locator("main")).toContainText(
            "clear-sky solar geometry",
        );
        await expect(page.locator("main")).toContainText("−€600/MWh");
        await expect(page.getByTestId("worked-table")).toContainText(
            "+€240.00",
        );

        const transitionNote = page.getByTestId("eeg-2027-note");
        await expect(transitionNote).toBeVisible();
        await expect(transitionNote).toContainText("29 December 2026");
        await expect(transitionNote).toContainText("BGBl. 2026 I Nr. 426");
        await expect(transitionNote).toContainText("BT-Drs. 21/9691");
        await expect(transitionNote).toContainText("§ 104");
        await expect(transitionNote).toContainText(
            "European Commission state-aid approval",
        );
        await expect(transitionNote).toContainText(
            "not post-year-20 § 51a support extensions",
        );
        await expect(
            transitionNote.locator(
                'a[href="https://www.recht.bund.de/bgbl/1/2026/426/VO.html"]',
            ),
        ).toHaveCount(1);
        await expect(
            transitionNote.locator(
                'a[href="https://dserver.bundestag.de/btd/21/096/2109691.pdf"]',
            ),
        ).toHaveCount(1);
        const noteStrongStyles = await transitionNote.evaluate((el) => {
            const title = el.querySelector<HTMLElement>(":scope > strong");
            const inlines = [...el.querySelectorAll<HTMLElement>("p strong")];
            return {
                titleDisplay: title ? getComputedStyle(title).display : null,
                inlineDisplays: inlines.map(
                    (node) => getComputedStyle(node).display,
                ),
            };
        });
        expect(noteStrongStyles.titleDisplay).toBe("block");
        expect(noteStrongStyles.inlineDisplays).toEqual(["inline", "inline"]);

        // Interactive controls stay hidden/disabled without JavaScript
        await expect(
            page.getByRole("group", { name: "Contract regime" }),
        ).toBeHidden();
        await expect(
            page.locator('input[type="range"][name="price-eur-mwh"]'),
        ).toBeDisabled();

        // Mobile worked table must fit cleanly inside 390px without clipping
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

        const html = await response!.text();
        expect(html).not.toMatch(/solcast|open[\s-]?meteo/i);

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
        const techArticle = graph.find(
            (node) => node["@type"] === "TechArticle",
        ) as { citation?: { url?: string }[] } | undefined;
        expect(techArticle).toBeDefined();
        const citationUrls = (techArticle?.citation ?? []).map((c) => c.url);
        expect(citationUrls).toContain(
            "https://www.recht.bund.de/bgbl/1/2026/426/VO.html",
        );
        expect(citationUrls).toContain(
            "https://dserver.bundestag.de/btd/21/096/2109691.pdf",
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

test("Stage 6A and 6B interactive controls update accurately with keyboard, zero CSP/console errors, and 390px layout safety", async ({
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
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.goto(eu15Path);

    // Existing /solar/guides.css reading progress bar is wired and respects reduced motion.
    await expect(page.locator('link[href^="/solar/guides.css"]')).toHaveCount(
        1,
    );
    const progressBar = page.locator("[data-guide-progress]");
    await expect(progressBar).toHaveCount(1);
    await expect(progressBar).toHaveAttribute("aria-hidden", "true");
    const progressNoPref = await progressBar.evaluate((el) => {
        const s = getComputedStyle(el);
        return {
            supportsScrollTimeline: CSS.supports(
                "animation-timeline",
                "scroll()",
            ),
            display: s.display,
            position: s.position,
        };
    });
    if (progressNoPref.supportsScrollTimeline) {
        expect(progressNoPref.display).toBe("block");
        expect(progressNoPref.position).toBe("fixed");
        const progressScales = await progressBar.evaluate(async (el) => {
            const measure = async (y: number) => {
                window.scrollTo(0, y);
                await new Promise<void>((r) =>
                    requestAnimationFrame(() =>
                        requestAnimationFrame(() => r()),
                    ),
                );
                return new DOMMatrixReadOnly(getComputedStyle(el).transform).a;
            };
            const maxY =
                document.documentElement.scrollHeight - window.innerHeight;
            const top = await measure(0);
            const mid = await measure(Math.round(maxY / 2));
            const end = await measure(maxY);
            window.scrollTo(0, 0);
            return { top, mid, end };
        });
        expect(progressScales.top).toBeLessThan(0.05);
        expect(progressScales.mid).toBeGreaterThan(0.25);
        expect(progressScales.mid).toBeLessThan(0.75);
        expect(progressScales.end).toBeGreaterThan(0.95);
    }
    await page.emulateMedia({ reducedMotion: "reduce" });
    expect(
        await progressBar.evaluate((el) => getComputedStyle(el).display),
    ).toBe("none");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    await expect(page.getByTestId("hourly-sum")).toHaveText("6.0 MWh");
    await expect(page.getByTestId("hourly-error")).toHaveText("0.0 MWh");
    await expect(page.getByTestId("quarter-abs-error")).toHaveText("3.0 MWh");
    await expect(page.getByTestId("quarter-0-mwh")).toHaveText("2.2 MWh");

    // Mobile 390px quarter-hour sliders expose at least a 44px touch target height.
    for (const index of [0, 1, 2, 3]) {
        const sliderBox = (await page
            .locator(`input[type="range"][name="quarter-${index}"]`)
            .boundingBox())!;
        expect(
            sliderBox.height,
            `quarter-${index} slider height on 390px mobile`,
        ).toBeGreaterThanOrEqual(44);
    }

    // Toggle Hourly average <-> Four 15-min quarters
    await page
        .getByRole("button", { name: "Hourly average (6.0 MWh)" })
        .click();
    await expect(page.getByTestId("hourly-block")).toBeVisible();
    await page.getByRole("button", { name: "Four 15-min quarters" }).click();
    await expect(page.getByTestId("quarter-0")).toBeVisible();

    // Adjust quarter :00 with stepper and keyboard slider -> assert changed values AND locked sum
    await page
        .getByRole("button", { name: "Increase quarter :00 by 0.1 MWh" })
        .click();
    await expect(page.getByTestId("quarter-0-mwh")).toHaveText("2.3 MWh");
    await expect(page.getByTestId("quarter-2-mwh")).toHaveText("2.2 MWh");
    await expect(page.getByTestId("hourly-sum")).toHaveText("6.0 MWh");
    await expect(page.getByTestId("hourly-error")).toHaveText("0.0 MWh");

    const q0Slider = page.getByRole("slider", {
        name: "Quarter :00 energy in MWh",
    });
    await q0Slider.focus();
    await page.keyboard.press("End");
    await expect(page.getByTestId("quarter-0-mwh")).toHaveText("3.0 MWh");
    await expect(page.getByTestId("quarter-abs-error")).toHaveText("3.6 MWh");
    await expect(page.getByTestId("hourly-sum")).toHaveText("6.0 MWh");
    await expect(page.getByTestId("hourly-error")).toHaveText("0.0 MWh");

    // Flat steady hour preset collapses 15-min absolute error to 0.0 MWh
    await page.getByRole("button", { name: "Flat steady hour" }).click();
    await expect(page.getByTestId("quarter-abs-error")).toHaveText("0.0 MWh");
    await page.getByRole("button", { name: "Broken cloud" }).click();
    await expect(page.getByTestId("quarter-abs-error")).toHaveText("3.0 MWh");

    // Stage 6B regime switching & negative-price breakeven math
    await expect(page.getByTestId("active-price")).toHaveText("−€45/MWh");
    await expect(page.getByTestId("inject-revenue")).toHaveText("−€270.00");
    await expect(page.getByTestId("curtail-revenue")).toHaveText("€0.00");

    await page.getByRole("button", { name: /EEG \/ 0-floor subsidy/ }).click();
    await expect(page.getByTestId("inject-revenue")).toHaveText("−€270.00");
    await page.getByRole("button", { name: "€0", exact: true }).click();
    await expect(page.getByTestId("inject-revenue")).toHaveText("+€120.00");
    await page.getByRole("button", { name: "+€40", exact: true }).click();
    await expect(page.getByTestId("inject-revenue")).toHaveText("+€360.00");

    await page.getByRole("button", { name: /Fixed PPA — sold D-1/ }).click();
    await page.getByRole("button", { name: "−€45", exact: true }).click();
    await page.getByRole("button", { name: "Curtail + buy back" }).click();
    await expect(page.getByTestId("inject-revenue")).toHaveText("+€390.00");
    await expect(page.getByTestId("curtail-revenue")).toHaveText("+€660.00");
    await expect(page.getByTestId("selected-revenue")).toHaveText("+€660.00");

    // Price slider keyboard interaction to −€150/MWh
    const priceSlider = page.getByRole("slider", {
        name: "Intraday buyback price in EUR per MWh",
    });
    // At positive price (+€40), verify €0/MWh axis label sits cleanly left of bar 0 without overlapping.
    await page.getByRole("button", { name: "+€40" }).click();
    await expect(page.getByTestId("active-price")).toHaveText("+€40/MWh");
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        const bar0 = (await page.getByTestId("price-bar-0").boundingBox())!;
        const axisLabel = (await page
            .getByTestId("zero-axis-label")
            .boundingBox())!;
        expect(
            axisLabel.x + axisLabel.width,
            `€0/MWh label overlaps positive bar 0 at ${width}px`,
        ).toBeLessThanOrEqual(bar0.x);
    }

    await priceSlider.focus();
    await page.keyboard.press("Home");
    await expect(page.getByTestId("active-price")).toHaveText("−€150/MWh");
    await expect(page.getByTestId("curtail-revenue")).toHaveText("+€1,290.00");

    // Verify negative bars do not overlap quarter labels, €0 label aligns with mark,
    // worked table does not clip, and zero overflow/a11y violations at 390px and 1440px
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        const barBox = (await page.getByTestId("price-bar-0").boundingBox())!;
        const tagBox = (await page.getByTestId("price-tag-0").boundingBox())!;
        expect(
            barBox.y + barBox.height,
            `negative bar overlaps label at ${width}px`,
        ).toBeLessThanOrEqual(tagBox.y);

        const markBox = (await page
            .getByTestId("price-zero-mark")
            .boundingBox())!;
        const labelBox = (await page
            .getByTestId("price-zero-label")
            .boundingBox())!;
        const maxLabelBox = (await page
            .getByTestId("price-max-label")
            .boundingBox())!;
        const markCenter = markBox.x + markBox.width / 2;
        const labelCenter = labelBox.x + labelBox.width / 2;
        expect(
            Math.abs(markCenter - labelCenter),
            `€0 axis label misaligned at ${width}px`,
        ).toBeLessThanOrEqual(3);
        expect(
            maxLabelBox.x - (labelBox.x + labelBox.width),
            `€0 and +€60 legend labels too close at ${width}px`,
        ).toBeGreaterThanOrEqual(8);
        const unitSpan = page.getByTestId("price-max-label").locator("span");
        if (width <= 512) await expect(unitSpan).toBeHidden();
        else await expect(unitSpan).toBeVisible();

        const layout = await page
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
                };
            });
        expect(layout.scrollWidth, `horizontal overflow at ${width}px`).toBe(
            layout.innerWidth,
        );
        expect(
            layout.maxCellRight,
            `worked table clipped at ${width}px`,
        ).toBeLessThanOrEqual(layout.innerWidth);

        expect(
            await accessibilityViolations(page),
            `a11y violations at ${width}px`,
        ).toEqual([]);
        await expect(page.getByTestId("eeg-2027-note")).toBeVisible();
        const q0Box = (await page
            .locator('input[type="range"][name="quarter-0"]')
            .boundingBox())!;
        if (width === 390) expect(q0Box.height).toBeGreaterThanOrEqual(44);
        else expect(q0Box.height).toBe(36);
    }

    await page.emulateMedia({ colorScheme: "dark" });
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        await expect(page.getByTestId("eeg-2027-note")).toBeVisible();
        expect(
            await accessibilityViolations(page),
            `dark a11y violations at ${width}px`,
        ).toEqual([]);
    }
    await page.emulateMedia({ colorScheme: "light" });

    // Verify €0 / +€60 legend separation across the 32rem (512px) responsive threshold.
    for (const width of [360, 512, 513]) {
        await page.setViewportSize({ width, height: 844 });
        const markBox = (await page
            .getByTestId("price-zero-mark")
            .boundingBox())!;
        const labelBox = (await page
            .getByTestId("price-zero-label")
            .boundingBox())!;
        const maxLabelBox = (await page
            .getByTestId("price-max-label")
            .boundingBox())!;
        expect(
            Math.abs(
                markBox.x +
                    markBox.width / 2 -
                    (labelBox.x + labelBox.width / 2),
            ),
            `€0 axis label misaligned at ${width}px`,
        ).toBeLessThanOrEqual(3);
        expect(
            maxLabelBox.x - (labelBox.x + labelBox.width),
            `€0 and +€60 legend labels too close at ${width}px`,
        ).toBeGreaterThanOrEqual(8);
        const unitSpan = page.getByTestId("price-max-label").locator("span");
        if (width <= 512) await expect(unitSpan).toBeHidden();
        else await expect(unitSpan).toBeVisible();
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
