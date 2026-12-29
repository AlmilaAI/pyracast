import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import { eu15Path } from "../src/lib/eu15-metadata";
import { forecastFilePath } from "../src/lib/forecast-file-metadata";
import { methodologyPath } from "../src/lib/methodology-metadata";
import {
    CITY_PRESETS,
    DATE_PRESETS,
    evaluateSunriseTest,
    formatPct,
    isValidDateInRange,
    sanitizeDate,
} from "../src/features/public-site/instruments/timestamp-alignment/model";
import {
    timestampAlignmentDescription,
    timestampAlignmentPath,
    timestampAlignmentTitle,
    timestampAlignmentUpdated,
} from "../src/lib/timestamp-alignment-metadata";

test("Sunrise Test model computes true 23h/25h DST days, clear-day dark leaks, and the exact midday-only counterexample", () => {
    // Berlin 2026-03-29: spring-forward DST (23 hours = 92 quarters)
    const spring = evaluateSunriseTest("berlin", "2026-03-29", "clear-day", 0);
    expect(spring.durationHours).toBe(23);
    expect(spring.quarterCount).toBe(92);
    expect(spring.quarters).toHaveLength(92);
    expect(spring.dstKind).toBe("spring-forward");
    expect(spring.startOffsetLabel).toBe("UTC+1");
    expect(spring.endOffsetLabel).toBe("UTC+2");
    expect(spring.dstMarkerFrac).toBeCloseTo(2 / 23, 5);
    expect(spring.ticks.find((t) => t.label === "06:00")?.frac).toBeCloseTo(
        5 / 23,
        5,
    );
    expect(spring.ticks.find((t) => t.label === "12:00")?.frac).toBeCloseTo(
        11 / 23,
        5,
    );
    expect(spring.ticks.find((t) => t.label === "18:00")?.frac).toBeCloseTo(
        17 / 23,
        5,
    );

    // Berlin 2026-10-25: fall-back DST (25 hours = 100 quarters)
    const fall = evaluateSunriseTest("berlin", "2026-10-25", "clear-day", 0);
    expect(fall.durationHours).toBe(25);
    expect(fall.quarterCount).toBe(100);
    expect(fall.quarters).toHaveLength(100);
    expect(fall.dstKind).toBe("fall-back");
    expect(fall.startOffsetLabel).toBe("UTC+2");
    expect(fall.endOffsetLabel).toBe("UTC+1");
    expect(fall.dstMarkerFrac).toBeCloseTo(3 / 25, 5);
    expect(fall.ticks.find((t) => t.label === "06:00")?.frac).toBeCloseTo(
        7 / 25,
        5,
    );
    expect(fall.ticks.find((t) => t.label === "12:00")?.frac).toBeCloseTo(
        13 / 25,
        5,
    );
    expect(fall.ticks.find((t) => t.label === "18:00")?.frac).toBeCloseTo(
        19 / 25,
        5,
    );

    // Konya (Europe/Istanbul, permanent UTC+3): 24h / 96 quarters on EU DST dates
    for (const date of ["2026-03-29", "2026-10-25"]) {
        const konya = evaluateSunriseTest("konya", date, "clear-day", 0);
        expect(konya.durationHours, date).toBe(24);
        expect(konya.quarterCount, date).toBe(96);
        expect(konya.dstKind, date).toBe("standard");
        expect(konya.dstMarkerFrac, date).toBeNull();
        expect(konya.startOffsetLabel, date).toBe("UTC+3");
    }

    // Clear-day invariant across all cities & date presets: 0 min has zero leak; ±60 min leaks with 0% daily error
    for (const city of CITY_PRESETS) {
        for (const preset of DATE_PRESETS) {
            const aligned = evaluateSunriseTest(
                city.id,
                preset.date,
                "clear-day",
                0,
            );
            expect(aligned.darkQuarterCount, `${city.id} ${preset.date}`).toBe(
                0,
            );
            expect(aligned.darkEnergyMwh, `${city.id} ${preset.date}`).toBe(0);
            expect(aligned.verdict, `${city.id} ${preset.date}`).toBe(
                "aligned",
            );

            for (const shift of [-60, 60]) {
                const shifted = evaluateSunriseTest(
                    city.id,
                    preset.date,
                    "clear-day",
                    shift,
                );
                expect(
                    Math.abs(shifted.dailyErrorPct),
                    `${city.id} ${preset.date} ${shift}`,
                ).toBeLessThan(0.01);
                expect(
                    shifted.darkQuarterCount,
                    `${city.id} ${preset.date} ${shift}`,
                ).toBeGreaterThan(0);
                expect(
                    shifted.darkEnergyMwh,
                    `${city.id} ${preset.date} ${shift}`,
                ).toBeGreaterThan(0);
                expect(
                    shifted.verdict,
                    `${city.id} ${preset.date} ${shift}`,
                ).toBe("dark-leak");
                expect(
                    shifted.daylightNmaePct,
                    `${city.id} ${preset.date} ${shift}`,
                ).toBeGreaterThan(aligned.daylightNmaePct * 2);
            }
        }
    }

    // Exact midday-only counterexample: Berlin 2026-06-21, 10 MW AC
    // 0% daily MWh error AND 0 dark-hour leak across -60..+60 min, yet daylight nMAE rises 5.00% -> 10.11%
    const expectedMidday: readonly [number, string][] = [
        [-60, "10.11%"],
        [-30, "6.02%"],
        [-15, "5.16%"],
        [0, "5.00%"],
        [15, "5.16%"],
        [30, "6.02%"],
        [60, "10.11%"],
    ];
    for (const [shift, expectedNmae] of expectedMidday) {
        const res = evaluateSunriseTest(
            "berlin",
            "2026-06-21",
            "midday-counterexample",
            shift,
        );
        expect(res.durationHours).toBe(24);
        expect(res.daylightHourCount).toBe(18);
        expect(res.dailyEnergyMwh).toBeCloseTo(50, 6);
        expect(res.dailyErrorPct).toBeCloseTo(0, 6);
        expect(res.darkEnergyMwh).toBe(0);
        expect(res.darkQuarterCount).toBe(0);
        expect(res.singleDayCheckPasses).toBe(true);
        expect(res.verdict).toBe(shift === 0 ? "aligned" : "silent-shift");
        expect(formatPct(res.daylightNmaePct, 2), `shift=${shift}`).toBe(
            expectedNmae,
        );
        expect(formatPct(res.baselineNmaePct, 2)).toBe("5.00%");
    }

    // Defensive date validation & sanitization
    expect(isValidDateInRange("2026-06-21")).toBe(true);
    expect(isValidDateInRange("0002-06-21")).toBe(false);
    expect(isValidDateInRange("2019-12-31")).toBe(false);
    expect(isValidDateInRange("2031-01-01")).toBe(false);
    expect(isValidDateInRange("2026-02-30")).toBe(false);
    expect(sanitizeDate("not-a-date")).toBe("2026-06-21");
    expect(sanitizeDate("2026-02-30")).toBe("2026-06-21");
    expect(sanitizeDate("2015-01-01")).toBe("2020-01-01");
    expect(sanitizeDate("2099-01-01")).toBe("2030-12-31");
});

test("solar-timestamp-alignment is SSR-readable without JavaScript, indexable, and has valid SEO metadata and cross-links", async ({
    browser,
    baseURL,
    request,
}) => {
    const noSlash = await request.get("/solar-timestamp-alignment", {
        maxRedirects: 0,
    });
    expect(noSlash.status()).toBe(308);
    expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
        timestampAlignmentPath,
    );

    const switchTr = await request.get(
        `${timestampAlignmentPath}?language=tr`,
        {
            maxRedirects: 0,
        },
    );
    expect(switchTr.status()).toBe(307);
    expect(new URL(switchTr.headers().location!, "http://x").pathname).toBe(
        "/tr/",
    );

    const sitemap = await (await request.get("/sitemap.xml")).text();
    const entry = sitemap
        .split("<url>")
        .find((block) =>
            block.includes(
                `<loc>https://pyracast.app${timestampAlignmentPath}</loc>`,
            ),
        );
    expect(entry).toContain(`<lastmod>${timestampAlignmentUpdated}</lastmod>`);

    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();

        await page.goto(methodologyPath);
        await expect(
            page.locator(`main a[href="${timestampAlignmentPath}"]`),
        ).toHaveCount(1);

        const response = await page.goto(timestampAlignmentPath);
        expect(response?.status()).toBe(200);
        expect(response?.headers()["x-robots-tag"]).toBeUndefined();
        expect(response?.headers()["content-security-policy"]).toContain(
            "style-src-elem 'self'",
        );
        await expect(page).toHaveTitle(`${timestampAlignmentTitle} | Pyracast`);
        await expect(page.locator("html")).toHaveAttribute("lang", "en");
        await expect(page.locator('link[rel="canonical"]')).toHaveAttribute(
            "href",
            `https://pyracast.app${timestampAlignmentPath}`,
        );
        await expect(page.locator('meta[name="description"]')).toHaveAttribute(
            "content",
            timestampAlignmentDescription,
        );

        await expect(page.locator("h1")).toBeVisible();
        await expect(page.getByTestId("daily-energy")).toContainText("0.0%");
        await expect(page.getByTestId("dark-leak")).toContainText("MWh");
        await expect(page.getByTestId("verdict-badge")).toContainText(
            "Dark-hour leak",
        );

        // Worked midday counterexample table is SSR-rendered with accurate per-row verdicts
        const middayRows = page.getByTestId("midday-table").locator("tbody tr");
        await expect(middayRows).toHaveCount(4);
        const expectedRows = [
            [
                "0 min",
                "50.0 MWh (0.0%)",
                "0.00 MWh (0q)",
                "5.00%",
                "Passes (aligned)",
            ],
            [
                "±15 min",
                "50.0 MWh (0.0%)",
                "0.00 MWh (0q)",
                "5.16%",
                "Passes (still shifted)",
            ],
            [
                "±30 min",
                "50.0 MWh (0.0%)",
                "0.00 MWh (0q)",
                "6.02%",
                "Passes (still shifted)",
            ],
            [
                "±60 min",
                "50.0 MWh (0.0%)",
                "0.00 MWh (0q)",
                "10.11%",
                "Passes (still shifted)",
            ],
        ] as const;
        for (const [idx, cells] of expectedRows.entries()) {
            const row = middayRows.nth(idx);
            for (const text of cells) {
                await expect(row).toContainText(text);
            }
        }
        await expect(page.getByTestId("sun-window")).toContainText(
            "Sunrise 04:43 · Sunset 21:33",
        );

        // Honest conventions table names all 6 sources accurately
        const convTable = page.getByTestId("conventions-table");
        for (const source of [
            "Open-Meteo",
            "Solcast",
            "PVsyst",
            "ENTSO-E",
            "EPİAŞ",
            "SCADA",
        ]) {
            await expect(convTable).toContainText(source);
        }
        await expect(convTable).toContainText(
            "not explicitly guaranteed by the API schema",
        );

        // Cross-links present and no public CSV upload control
        await expect(
            page.locator(`main a[href="${methodologyPath}"]`).first(),
        ).toBeVisible();
        await expect(page.locator(`main a[href="${eu15Path}"]`)).toHaveCount(1);
        await expect(
            page.locator(`main a[href="${forecastFilePath}"]`),
        ).toHaveCount(1);
        await expect(page.locator('input[type="file"]')).toHaveCount(0);

        // Interactive controls hidden cleanly under scripting: none
        await expect(
            page.getByRole("group", { name: "Location preset" }),
        ).toBeHidden();
        await expect(
            page.locator('input[type="range"][name="meter-timestamp-shift"]'),
        ).toBeDisabled();

        // Zero horizontal overflow without JS on mobile
        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(overflow).toBe(true);

        // Zero internal codename or SNOW1 leaks
        const html = await response!.text();
        expect(html).not.toMatch(/open-blend|SNOW1|weathernext/i);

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

test("Sunrise Test Explorer supports DST transitions, midday counterexample, keyboard slider, mobile/desktop layouts, and zero CSP/a11y/console errors", async ({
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
    await page.goto(timestampAlignmentPath);

    // Default state: Berlin 2026-06-21 Clear-day at +60 min shows dark-hour leak
    await expect(page.getByTestId("shift-readout")).toHaveText("+60 min");
    await expect(page.getByTestId("verdict-badge")).toContainText(
        "Dark-hour leak",
    );
    await expect(page.locator('[data-leak="true"]').first()).toBeVisible();

    // Verify all 5 quick-shift chips meet >= 48x48px touch target requirement
    for (const label of ["−60 min", "−30 min", "0 min", "+30 min", "+60 min"]) {
        const chip = page.getByRole("button", { name: label, exact: true });
        const box = (await chip.boundingBox())!;
        expect(box.width, `${label} width`).toBeGreaterThanOrEqual(48);
        expect(box.height, `${label} height`).toBeGreaterThanOrEqual(48);
    }

    // Click 0 min -> dark-hour leak disappears completely
    await page.getByRole("button", { name: "0 min", exact: true }).click();
    await expect(page.getByTestId("dark-leak")).toHaveText("0.00 MWh (0q)");
    await expect(page.getByTestId("verdict-badge")).toHaveText(
        "Aligned with solar window",
    );
    await expect(page.locator('[data-leak="true"]')).toHaveCount(0);

    // Keyboard navigation on shift slider: ArrowRight (+15), ArrowLeft (0), Home (-60), End (+60)
    const slider = page.getByRole("slider", {
        name: "Meter timestamp shift in minutes",
    });
    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await expect(slider).toHaveValue("15");
    await expect(page.getByTestId("shift-readout")).toHaveText("+15 min");
    await page.keyboard.press("ArrowLeft");
    await expect(slider).toHaveValue("0");
    await page.keyboard.press("Home");
    await expect(slider).toHaveValue("-60");
    await expect(page.getByTestId("shift-readout")).toHaveText("−60 min");
    await expect(page.getByTestId("verdict-badge")).toContainText(
        "Dark-hour leak",
    );
    await page.keyboard.press("End");
    await expect(slider).toHaveValue("60");
    await expect(page.getByTestId("shift-readout")).toHaveText("+60 min");

    // DST transition presets: Spring DST (23h / 92q) & Fall DST (25h / 100q) on Berlin
    await page.getByRole("button", { name: "Spring DST (23h)" }).click();
    await expect(page.getByTestId("day-length")).toHaveText(
        "23 h · 92 quarters",
    );
    await expect(page.getByTestId("dst-marker")).toBeVisible();

    await page.getByRole("button", { name: "Fall DST (25h)" }).click();
    await expect(page.getByTestId("day-length")).toHaveText(
        "25 h · 100 quarters",
    );
    await expect(page.getByTestId("dst-marker")).toBeVisible();

    // Switch city to Konya (permanent UTC+3) on 2026-10-25 -> 24 h · 96 quarters, no DST marker
    await page.getByRole("button", { name: "Konya (37.9°N)" }).click();
    await expect(page.getByTestId("day-length")).toHaveText(
        "24 h · 96 quarters",
    );
    await expect(page.getByTestId("dst-marker")).toHaveCount(0);

    // Date input supports real keyboard typing into the year field without clamping intermediate years
    const dateInput = page.getByLabel("Date", { exact: true });
    await dateInput.focus();
    // Move to the year segment in Chromium's mm/dd/yyyy date input (ArrowRight twice from month)
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("ArrowRight");
    await page.keyboard.type("2027");
    await expect(dateInput).toHaveValue("2027-10-25");
    await expect(page.getByTestId("day-summary")).toContainText("2027-10-25");
    await expect(page.getByTestId("date-range-note")).toHaveCount(0);

    // Out-of-range year shows inline notice while holding the last valid computed day
    await dateInput.fill("2019-06-21");
    await expect(page.getByTestId("date-range-note")).toContainText(
        "2020-01-01 and 2030-12-31 (showing 2027-10-25)",
    );
    await expect(page.getByTestId("day-summary")).toContainText("2027-10-25");

    // Valid date fill clears inline notice and updates day summary
    await dateInput.fill("2026-09-22");
    await expect(page.getByTestId("date-range-note")).toHaveCount(0);
    await expect(page.getByTestId("day-summary")).toContainText("2026-09-22");

    // Switch to Midday-only counterexample -> 50.0 MWh (0.0%), 0.00 MWh dark leak, 10.11% nMAE at +60 min
    await page
        .getByRole("button", { name: "Midday-only counterexample" })
        .click();
    await expect(page.getByTestId("daily-energy")).toHaveText(
        "50.0 MWh · 0.0%",
    );
    await expect(page.getByTestId("dark-leak")).toHaveText("0.00 MWh (0q)");
    await expect(page.getByTestId("daylight-nmae")).toHaveText("10.11%");
    await expect(page.getByTestId("verdict-badge")).toHaveText(
        "Passes sunrise check · Still shifted",
    );

    await page.getByRole("button", { name: "+30 min", exact: true }).click();
    await expect(page.getByTestId("daylight-nmae")).toHaveText("6.02%");
    await expect(page.getByTestId("dark-leak")).toHaveText("0.00 MWh (0q)");

    await page.getByRole("button", { name: "0 min", exact: true }).click();
    await expect(page.getByTestId("daylight-nmae")).toHaveText("5.00%");
    await expect(page.getByTestId("verdict-badge")).toHaveText(
        "Aligned with solar window",
    );

    // Switch back to Berlin Spring DST +60 min for layout/SVG verification
    await page.getByRole("button", { name: "Spring DST (23h)" }).click();
    await page.getByRole("button", { name: "+60 min", exact: true }).click();

    // Layout safety (zero horizontal overflow, SVG text containment) & axe a11y at 390x844 and 1440x900
    for (const viewport of [
        { width: 390, height: 844 },
        { width: 1440, height: 900 },
    ]) {
        await page.setViewportSize(viewport);

        const svgCheck = await page
            .locator("[data-sunrise-instrument] svg")
            .evaluate((svg) => {
                const svgRect = svg.getBoundingClientRect();
                const labels = [...svg.querySelectorAll("text")].map((el) => {
                    const r = el.getBoundingClientRect();
                    return {
                        text: el.textContent ?? "",
                        left: r.left,
                        right: r.right,
                    };
                });
                return {
                    svgLeft: svgRect.left,
                    svgRight: svgRect.right,
                    labels,
                };
            });
        for (const label of svgCheck.labels) {
            expect(
                label.left,
                `SVG label "${label.text}" clipped left at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(svgCheck.svgLeft - 2);
            expect(
                label.right,
                `SVG label "${label.text}" clipped right at ${viewport.width}px`,
            ).toBeLessThanOrEqual(svgCheck.svgRight + 2);
        }

        // Readable HTML sunrise/sunset window outside the SVG (>= 13px even on 390px mobile)
        const sunWindowMetrics = await page
            .getByTestId("sun-window")
            .evaluate((el) => ({
                text: el.textContent ?? "",
                fontSize: parseFloat(getComputedStyle(el).fontSize),
            }));
        expect(sunWindowMetrics.text).toMatch(
            /Sunrise \d{2}:\d{2} · Sunset \d{2}:\d{2}/,
        );
        expect(
            sunWindowMetrics.fontSize,
            `sun-window font size at ${viewport.width}px`,
        ).toBeGreaterThanOrEqual(13);

        // Verify primary & secondary CTA links have readable WCAG AA contrast (>= 4.5:1)
        const ctaContrast = await page.evaluate(() => {
            const parseRgb = (css: string) => {
                const m = css.match(/\d+(\.\d+)?/g);
                if (!m || m.length < 3) return [0, 0, 0];
                return [Number(m[0]), Number(m[1]), Number(m[2])];
            };
            const relLum = ([r, g, b]: number[]) => {
                const chan = (v: number) => {
                    const s = v / 255;
                    return s <= 0.03928
                        ? s / 12.92
                        : Math.pow((s + 0.055) / 1.055, 2.4);
                };
                return (
                    0.2126 * chan(r!) + 0.7152 * chan(g!) + 0.0722 * chan(b!)
                );
            };
            const ratio = (fg: string, bg: string) => {
                const l1 = relLum(parseRgb(fg));
                const l2 = relLum(parseRgb(bg));
                return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
            };
            const links = [
                ...document.querySelectorAll("main section a"),
            ].filter(
                (el) =>
                    el.textContent?.trim() === "Start free trial" ||
                    el.textContent?.trim() === "How we measure forecasts",
            );
            return links.map((el) => {
                const s = getComputedStyle(el);
                return {
                    label: el.textContent?.trim() ?? "",
                    color: s.color,
                    bg: s.backgroundColor,
                    contrast: ratio(s.color, s.backgroundColor),
                };
            });
        });
        expect(ctaContrast).toHaveLength(2);
        for (const cta of ctaContrast) {
            expect(
                cta.color,
                `${cta.label} fg != bg at ${viewport.width}px`,
            ).not.toBe(cta.bg);
            expect(
                cta.contrast,
                `${cta.label} contrast at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(4.5);
        }

        const layout = await page.evaluate(() => ({
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
        }));
        expect(
            layout.scrollWidth,
            `horizontal overflow at ${viewport.width}px`,
        ).toBe(layout.innerWidth);

        expect(
            await accessibilityViolations(page),
            `a11y violations at ${viewport.width}px`,
        ).toEqual([]);
    }

    // Verify prefers-reduced-motion disables button transitions
    await page.emulateMedia({ reducedMotion: "reduce" });
    const buttonDuration = await page
        .getByRole("button", { name: "+60 min", exact: true })
        .evaluate((el) => getComputedStyle(el).transitionDuration);
    expect(buttonDuration).toBe("0s");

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
