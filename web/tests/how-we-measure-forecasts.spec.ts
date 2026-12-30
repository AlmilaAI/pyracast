import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import { eu15Path } from "../src/lib/eu15-metadata";
import {
    GATE_LOCK_STEP,
    MAX_STEP,
    NOON_STEP,
    PLOT_LEFT,
    SCENARIOS,
    edgeToX,
    evaluateScrubber,
    formatMw,
    formatMwhTenths,
    formatPct,
    type ScenarioId,
} from "../src/features/public-site/instruments/methodology/model";
import {
    methodologyDescription,
    methodologyPath,
    methodologyTitle,
    methodologyUpdated,
} from "../src/lib/methodology-metadata";

test("Forecast-Freeze model preserves strict gate-lock path invariance, exact zero-lookahead clip, and exact daylight vs outage math", () => {
    for (const id of ["fog", "clear", "outage"] as ScenarioId[]) {
        const scenario = SCENARIOS[id];
        const pre0 = evaluateScrubber(id, 0);
        const pre1 = evaluateScrubber(id, 1);
        const lock = evaluateScrubber(id, GATE_LOCK_STEP);

        expect(pre0.isLocked).toBe(false);
        expect(pre1.isLocked).toBe(false);
        expect(lock.isLocked).toBe(true);
        expect(pre0.forecastPath).not.toBe(lock.forecastPath);
        expect(pre1.forecastPath).not.toBe(lock.forecastPath);
        expect(pre0.revealWidth).toBe(0);
        expect(lock.revealWidth).toBe(0);

        // Forecast SVG path stays byte-for-byte identical from KGÜP forecast through D 20:00
        for (let step = GATE_LOCK_STEP; step <= MAX_STEP; step++) {
            const state = evaluateScrubber(id, step);
            expect(state.isLocked).toBe(true);
            expect(state.forecastPath).toBe(scenario.paths.runLocked);
            // Clip width stops dead at cursorX (zero pixels of future segment peek)
            expect(state.revealWidth).toBeCloseTo(
                state.completedCount > 0 ? state.cursorX - PLOT_LEFT : 0,
                5,
            );
        }
    }

    const fogFull = evaluateScrubber("fog", MAX_STEP);
    expect(fogFull.completedCount).toBe(14);
    expect(formatMwhTenths(fogFull.scoredAbsErrorTenths)).toBe("16.7 MWh");
    expect(formatPct(fogFull.errorSharePct!)).toBe("28.9%");
    expect(formatMw(fogFull.daylightMaeMw!)).toBe("1.19 MW");
    expect(formatMw(fogFull.padded24hMaeMw!)).toBe("0.70 MW");
    expect(formatPct(fogFull.padded24hAccuracyPct!)).toBe("93.0%");
    expect(formatMwhTenths(fogFull.baselineAbsErrorTenths)).toBe("23.4 MWh");

    // At D 12:00, exactly 6 completed daylight hours (06:00–12:00) have metered; zero lookahead
    const fogNoon = evaluateScrubber("fog", NOON_STEP);
    expect(fogNoon.completedCount).toBe(6);
    expect(fogNoon.scoredHourCount).toBe(6);
    expect(fogNoon.cursorX).toBeCloseTo(edgeToX(6), 5);
    expect(fogNoon.revealWidth).toBeCloseTo(edgeToX(6) - PLOT_LEFT, 5);
    expect(formatMwhTenths(fogNoon.scoredAbsErrorTenths)).toBe("15.5 MWh");
    expect(formatPct(fogNoon.errorSharePct!)).toBe("116.5%");

    const clearFull = evaluateScrubber("clear", MAX_STEP);
    expect(formatMwhTenths(clearFull.scoredAbsErrorTenths)).toBe("1.2 MWh");
    expect(formatPct(clearFull.errorSharePct!)).toBe("1.5%");
    expect(formatMwhTenths(clearFull.baselineAbsErrorTenths)).toBe("16.2 MWh");
    expect(formatPct(clearFull.baselineErrorSharePct!)).toBe("20.1%");

    const outageFull = evaluateScrubber("outage", MAX_STEP);
    expect(outageFull.scoredHourCount).toBe(11);
    expect(outageFull.excludedOutageCount).toBe(3);
    expect(formatMwhTenths(outageFull.scoredAbsErrorTenths)).toBe("1.6 MWh");
    expect(formatPct(outageFull.errorSharePct!)).toBe("3.2%");
    expect(formatMwhTenths(outageFull.outageShortfallTenths)).toBe("16.6 MWh");
    expect(formatMwhTenths(outageFull.rawUnseparatedAbsErrorTenths)).toBe(
        "18.2 MWh",
    );
    expect(formatPct(outageFull.rawUnseparatedSharePct!)).toBe("29.6%");
    expect(formatPct(outageFull.padded24hAccuracyPct!)).toBe("99.3%");
});

test("how-we-measure-forecasts is SSR-readable without JavaScript, indexable, and has valid SEO metadata and OG image", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/how-we-measure-forecasts", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        methodologyPath,
    );

    const switchTr = await request.get(`${methodologyPath}?language=tr`, {
        maxRedirects: 0,
    });
    expect(switchTr.status()).toBe(307);
    expect(new URL(switchTr.headers().location!, "http://x").pathname).toBe(
        "/tr/",
    );

    const og = await request.get("/solar/methodology-cover-og.jpg");
    expect(og.status()).toBe(200);
    expect(og.headers()["content-type"]).toContain("image/jpeg");

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(`<loc>https://pyracast.app${methodologyPath}</loc>`),
        );
    expect(entry).toContain(`<lastmod>${methodologyUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();

        await page.goto(eu15Path);
        await expect(
            page.locator(`main a[href="${methodologyPath}"]`),
        ).toHaveCount(1);

        await page.goto("/tr/rehber/");
        await expect(page.locator(`a[href="${methodologyPath}"]`)).toHaveCount(
            0,
        );

        const response = await page.goto(methodologyPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        await expect(page).toHaveTitle(`${methodologyTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "en");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${methodologyPath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            methodologyDescription,
        );
        await expect(page.locator('meta[property="og:image"]')).toHaveAttribute(
            "content",
            "https://pyracast.app/solar/methodology-cover-og.jpg",
        );

        await expect(page.locator("h1")).toBeVisible();
        await expect(page.locator("h1")).toHaveText(
            "How we measure solar forecast accuracy.",
        );
        await expect(page.locator("main")).not.toContainText(
            /without hindsight|zero leakage|nothing replaces/i,
        );
        await expect(page.locator("header p").first()).toContainText(
            "Sales reports use one KGÜP forecast per day.",
        );
        await expect(page.locator("#cutoff-discipline")).toContainText(
            "The clock chooses the forecast, never the result.",
        );
        await expect(page.locator("#live-vs-replay")).toContainText(
            "Model forecast: What would our model have forecast that day?",
        );
        await expect(page.locator("#live-vs-replay")).toContainText(
            "history can change when someone corrects an outage",
        );
        for (const anchor of [
            "forecast-freeze",
            "why-accuracy-inflates",
            "cutoff-discipline",
            "outage-separation",
            "live-vs-replay",
        ]) {
            await expect(page.locator(`#${anchor}`)).toHaveCount(1);
        }
        // Without the Turkish guide in the app-branch bundle, no hreflang="tr" is emitted
        // and the language switch names its actual destination.
        await expect(
            page.locator('link[rel="alternate"][hreflang="tr"]'),
        ).toHaveCount(0);
        await expect(
            page.locator('header a[hreflang="tr"]').first(),
        ).toHaveText("Türkçe ana sayfa");
        await expect(page.getByTestId("synthetic-disclaimer")).toContainText(
            "Illustrative synthetic day — method demonstration, not an accuracy claim",
        );
        await expect(page.getByTestId("daylight-error")).toHaveText(
            "16.7 MWh · 28.9%",
        );
        await expect(page.getByTestId("padded-illusion")).toHaveText(
            "93.0% “accuracy”",
        );
        await expect(page.getByTestId("worked-table")).toContainText(
            "16.7 MWh (28.9%)",
        );
        await expect(page.getByTestId("worked-table")).toContainText(
            "99.3% (0.07 MW)",
        );
        await expect(page.locator("main")).toContainText(
            "We label model forecasts separately, and they never fill gaps in a live sales comparison.",
        );

        await expect(
            page.getByRole("group", { name: "Scenario" }),
        ).toBeHidden();
        await expect(
            page.locator('input[type="range"][name="forecast-freeze-step"]'),
        ).toBeDisabled();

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

        // No upstream weather providers or internal model codenames leak into customer HTML
        const html = await response!.text();
        expect(html).not.toMatch(
            /solcast|open[\s-]?meteo|open-blend|weathernext|ecmwf|met\s*office/i,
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
        expect(graph.some((node) => node["@type"] === "TechArticle")).toBe(
            true,
        );
        const timeline = graph.find(
            (node) => node["@type"] === "WebApplication",
        );
        expect(timeline.name).toBe("From forecast updates to output");
        expect(timeline.description).toContain("KGÜP forecast");
        expect(timeline.description).toContain("15:30");
        expect(timeline.description).toContain("live forecast keeps updating");
        expect(graph.some((node) => node["@type"] === "BreadcrumbList")).toBe(
            true,
        );
    } finally {
        await context.close();
    }
});

test("Forecast-Freeze scrubber enforces gate-lock invariance, zero-lookahead clip, scenario/baseline switching, outage separation, 48px chips, reduced motion, and zero CSP/a11y/layout errors", async ({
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
    await page.goto(methodologyPath);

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

    // Opens directly on Sudden-fog day with full day revealed
    const fogTab = page.getByRole("button", { name: "Sudden-fog day" });
    await expect(fogTab).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("synthetic-disclaimer")).toBeVisible();
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "16.7 MWh · 28.9%",
    );
    await expect(page.getByTestId("gate-lock-line")).toHaveAttribute(
        "data-locked",
        "true",
    );

    // Verify all quick-jump chips meet >= 48x48px touch target requirement
    for (const label of [
        "D-1 forecast",
        "Update",
        "KGÜP forecast",
        "D 12:00",
        "D 20:00",
    ]) {
        const chip = page.getByRole("button", { name: label, exact: true });
        const box = (await chip.boundingBox())!;
        expect(box.width, `${label} width`).toBeGreaterThanOrEqual(48);
        expect(box.height, `${label} height`).toBeGreaterThanOrEqual(48);
    }

    // Jump to pre-cutoff D-1 forecast -> forecast is unlocked (18Z D-2)
    await page
        .getByRole("button", { name: "D-1 forecast", exact: true })
        .click();
    await expect(page.getByTestId("phase-badge")).toHaveText(
        "Current forecast",
    );
    await expect(page.getByTestId("gate-lock-line")).toHaveAttribute(
        "data-locked",
        "false",
    );
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "Awaiting delivery",
    );
    const preCutoffPath = await page
        .getByTestId("forecast-path")
        .getAttribute("d");

    await page.getByRole("button", { name: "Update", exact: true }).click();
    await expect(page.getByTestId("forecast-path")).not.toHaveAttribute(
        "d",
        preCutoffPath!,
    );
    await page
        .getByRole("button", { name: "KGÜP forecast", exact: true })
        .click();
    await expect(page.getByTestId("phase-badge")).toHaveText(
        "KGÜP forecast fixed",
    );
    await expect(page.getByTestId("gate-lock-line")).toHaveAttribute(
        "data-locked",
        "true",
    );
    const lockedPath = await page
        .getByTestId("forecast-path")
        .getAttribute("d");
    expect(lockedPath).not.toBe(preCutoffPath);
    expect(
        Number(
            await page.getByTestId("actual-clip-rect").getAttribute("width"),
        ),
    ).toBe(0);

    // Jump to D 12:00 -> forecast path stays strictly invariant; clip stops dead at 12:00
    await page.getByRole("button", { name: "D 12:00", exact: true }).click();
    await expect(page.getByTestId("forecast-path")).toHaveAttribute(
        "d",
        lockedPath!,
    );
    await expect(page.getByTestId("delivery-cursor")).toBeVisible();
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "15.5 MWh · 116.5%",
    );
    const clipWidthAtNoon = Number(
        await page.getByTestId("actual-clip-rect").getAttribute("width"),
    );
    expect(clipWidthAtNoon).toBeCloseTo(edgeToX(6) - PLOT_LEFT, 1);

    // Keyboard navigation: ArrowRight, ArrowLeft, Home, End
    const slider = page.getByRole("slider", {
        name: "KGÜP forecast and output timeline",
    });
    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await expect(slider).toHaveValue(String(NOON_STEP + 1));
    await expect(page.getByTestId("forecast-path")).toHaveAttribute(
        "d",
        lockedPath!,
    );
    await page.keyboard.press("ArrowLeft");
    await expect(slider).toHaveValue(String(NOON_STEP));
    await page.keyboard.press("Home");
    await expect(slider).toHaveValue("0");
    await expect(page.getByTestId("phase-badge")).toHaveText(
        "Current forecast",
    );
    await page.keyboard.press("End");
    await expect(slider).toHaveValue(String(MAX_STEP));
    await expect(page.getByTestId("forecast-path")).toHaveAttribute(
        "d",
        lockedPath!,
    );
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "16.7 MWh · 28.9%",
    );

    // Toggle "Same as yesterday" baseline overlay
    const baselineToggle = page.getByTestId("baseline-toggle");
    await expect(baselineToggle).toHaveAttribute("aria-pressed", "false");
    await baselineToggle.click();
    await expect(baselineToggle).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("baseline-path")).toBeVisible();
    await expect(page.getByTestId("baseline-error")).toHaveText(
        "23.4 MWh · 40.5%",
    );

    // Switch to Clear day
    await page.getByRole("button", { name: "Clear day" }).click();
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "1.2 MWh · 1.5%",
    );
    await expect(page.getByTestId("baseline-error")).toHaveText(
        "16.2 MWh · 20.1%",
    );

    // Switch to Outage / curtailed day -> verifies 11:00–14:00 curtailment separation
    await page.getByRole("button", { name: "Outage / curtailed day" }).click();
    await expect(page.getByTestId("outage-band")).toBeVisible();
    await expect(page.getByTestId("daylight-error")).toHaveText(
        "1.6 MWh · 3.2%",
    );
    await expect(page.getByTestId("outage-shortfall")).toHaveText(
        "16.6 MWh (3 h excluded)",
    );
    await expect(page.getByTestId("outage-separation-note")).toContainText(
        "18.2 MWh (29.6%)",
    );

    // Verify cover image sits below the interactive instrument stage
    const stageBox = (await page
        .locator("[data-methodology-instrument]")
        .boundingBox())!;
    const coverBox = (await page.locator("figure img").boundingBox())!;
    expect(coverBox.y).toBeGreaterThanOrEqual(stageBox.y + stageBox.height);

    // Verify prefers-reduced-motion disables cursor transitions
    await page.emulateMedia({ reducedMotion: "reduce" });
    const cursorDuration = await page
        .locator('[data-testid="delivery-cursor"] line')
        .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(cursorDuration).toBe("0s");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    // Layout safety (zero overflow, SVG label containment, zero overlap) & axe a11y at 390px and 1440px
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });

        const svgCheck = await page
            .locator("[data-methodology-instrument] svg")
            .evaluate((svg) => {
                const svgRect = svg.getBoundingClientRect();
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
                const curtailed = svg
                    .querySelector('[data-testid="outage-band-label"]')
                    ?.getBoundingClientRect();
                const gateLabel = svg
                    .querySelector('[data-testid="gate-lock-label"]')
                    ?.getBoundingClientRect();
                return {
                    svgLeft: svgRect.left,
                    svgRight: svgRect.right,
                    labels,
                    curtailedTop: curtailed?.top ?? 0,
                    gateBottom: gateLabel?.bottom ?? 0,
                };
            });
        for (const label of svgCheck.labels) {
            expect(
                label.left,
                `SVG label "${label.text}" clipped left at ${width}px`,
            ).toBeGreaterThanOrEqual(svgCheck.svgLeft - 2);
            expect(
                label.right,
                `SVG label "${label.text}" clipped right at ${width}px`,
            ).toBeLessThanOrEqual(svgCheck.svgRight + 2);
        }
        expect(
            svgCheck.curtailedTop,
            `curtailed label overlaps top gate label at ${width}px`,
        ).toBeGreaterThan(svgCheck.gateBottom + 10);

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

test("how-we-measure-forecasts distinguishes filing, publication and Comparison", async ({
    page,
}) => {
    await page.goto(methodologyPath);
    const intro = await page.locator("main header p").first().innerText();
    expect(intro).toContain("choose when to receive it");

    const section = page.locator("#cutoff-discipline");
    const gatesIntro = await section.locator("p").first().innerText();
    expect(gatesIntro).toContain("D-1 12:30");
    expect(gatesIntro).toContain("D-1 15:30");

    await expect(
        section.locator("li", { hasText: "Sales reports" }),
    ).toContainText("last forecast available before 15:30");
    await expect(
        section.locator("li", { hasText: "Published results" }),
    ).toContainText("protocol sealed for that study");

    const comparisonBullet = await section
        .locator("li", { hasText: "Comparison in the app" })
        .innerText();
    expect(comparisonBullet).toContain("shows the KGÜP forecast by default");
    expect(comparisonBullet).toContain("before 12:30 the day before");
    expect(comparisonBullet).toContain("an hour before each delivery hour");
});
