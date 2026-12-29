import type { Page } from "@playwright/test";
import type { components } from "../src/lib/schema";
import { comparedQuarterHours } from "../src/features/forecast/comparison-figures";
import { worstScoredInterval } from "../src/features/forecast/worst-interval";
import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    forecastIssue,
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    answer,
    defaultDisplayUnits,
    missingPerformanceDay,
    paged,
    plant,
    region,
    unlicensed800KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type PerformanceHour = Schemas["PerformanceHour"];

const comparison = `${plantPath}/production/?view=comparison`;

function quarterRow(
    date: string,
    hour: number,
    minute: number,
    forecast: number | null,
    actual: number | null,
    options: {
        outage?: boolean;
        curtailed?: boolean;
        scored?: boolean;
        error?: number | null;
    } = {},
): PerformanceHour {
    const startMs = Date.parse(
        `${date}T${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}:00+03:00`,
    );
    const outage = options.outage ?? false;
    const curtailed = options.curtailed ?? false;
    const scored =
        options.scored ??
        (!outage && !curtailed && actual !== null && forecast !== null);
    const error =
        options.error !== undefined
            ? options.error
            : scored && actual !== null && forecast !== null
              ? forecast - actual
              : null;
    return {
        start: new Date(startMs).toISOString(),
        end: new Date(startMs + 15 * 60_000).toISOString(),
        actual_energy_mwh: actual,
        forecast_energy_mwh: forecast,
        planned_energy_mwh: null,
        forecast_error_mwh: error,
        plan_error_mwh: null,
        lower_error: null,
        provisional_production: false,
        outage,
        curtailed,
        scored,
    };
}

function buildDay(
    date: string,
    hours: PerformanceHour[],
    intervalMinutes: 15 | 60 = 60,
    options: {
        units?: DisplayUnits;
        planState?: "none" | "paired";
    } = {},
) {
    const units = options.units ?? defaultDisplayUnits;
    const planState = options.planState ?? "none";
    const scored = hours.filter(
        (row) => row.scored && row.forecast_error_mwh != null,
    );
    const totalError = scored.reduce(
        (sum, row) => sum + Math.abs(row.forecast_error_mwh!),
        0,
    );
    const totalActual = scored.reduce(
        (sum, row) => sum + (row.actual_energy_mwh ?? 0),
        0,
    );
    const planTotal =
        planState === "paired"
            ? scored.reduce(
                  (sum, row) => sum + Math.abs(row.plan_error_mwh ?? 0),
                  0,
              )
            : null;
    const base = hourlyComparison();
    const day = {
        ...missingPerformanceDay(date),
        date,
        reason:
            scored.length === 0 ? ("incomplete_or_invalid_day" as const) : null,
        forecast_slot_at: forecastIssue.slot_at,
        provisional_production: "none" as const,
        plan_state: planState,
        compared_intervals: scored.length,
        forecast_error_total_mwh: scored.length > 0 ? totalError : null,
        forecast_error_average_mwh:
            scored.length > 0 ? totalError / scored.length : null,
        forecast_error_share:
            planState === "none" && scored.length > 0 && totalActual > 0
                ? totalError / totalActual
                : null,
        plan_error_total_mwh: planTotal,
        plan_error_average_mwh:
            planTotal != null && scored.length > 0
                ? planTotal / scored.length
                : null,
        lower_error: null,
        plan_matches_forecast: null,
        hours,
    };
    return {
        ...base,
        display_units: units,
        start_date: date,
        end_date: date,
        comparison_interval_minutes: intervalMinutes,
        requested_days: 1,
        compared_days: scored.length > 0 ? 1 : 0,
        compared_intervals: scored.length,
        plan_state: planState,
        all_provisional: false,
        forecast_error_total_mwh: day.forecast_error_total_mwh,
        forecast_error_average_mwh: day.forecast_error_average_mwh,
        forecast_error_share: day.forecast_error_share,
        plan_error_total_mwh: day.plan_error_total_mwh,
        plan_error_average_mwh: day.plan_error_average_mwh,
        lower_error: null,
        days: [day],
    };
}

async function routePlant(
    page: Page,
    interval: 15 | 60,
    units: DisplayUnits = defaultDisplayUnits,
) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    {
                        ...region,
                        plant: {
                            ...plant,
                            forecast_interval_minutes: interval,
                            display_units: units,
                        },
                        reminder: null,
                    },
                ]),
            ),
        }),
    );
}

test("worstScoredInterval selects largest scored miss, ignores excluded/curtailed/null/zero and picks earliest start on ties", () => {
    const excludedOutage: PerformanceHour = {
        ...comparisonHour(methodDate, 9, 12, 2, {
            outage: true,
            scored: false,
        }),
        forecast_error_mwh: 10,
    };
    const curtailed: PerformanceHour = {
        ...comparisonHour(methodDate, 10, 14, 5, {
            curtailed: true,
            scored: false,
        }),
        forecast_error_mwh: 9,
    };
    const missing = comparisonHour(methodDate, 11, 10, null);
    const smaller = comparisonHour(methodDate, 12, 10.5, 10);
    const worst = comparisonHour(methodDate, 14, 10, 11.84);
    const result = worstScoredInterval([
        excludedOutage,
        curtailed,
        missing,
        smaller,
        worst,
    ]);
    expect(result).toEqual({ row: worst, hourStart: null, ties: 0 });

    const tieFirst = comparisonHour(methodDate, 10, 10.3, 10.1);
    const tieSecond = comparisonHour(methodDate, 13, 10.2, 10.4);
    const tieThird = comparisonHour(methodDate, 15, 9.6, 9.4);
    // Out-of-order input still chooses the earliest timestamp.
    expect(worstScoredInterval([tieThird, tieSecond, tieFirst])).toEqual({
        row: tieFirst,
        hourStart: null,
        ties: 2,
    });

    expect(
        worstScoredInterval([
            comparisonHour(methodDate, 10, 5, 5),
            comparisonHour(methodDate, 11, 8, 8),
        ]),
    ).toBeNull();
    expect(
        worstScoredInterval([excludedOutage, curtailed, missing]),
    ).toBeNull();

    const quarters = [
        quarterRow(methodDate, 14, 0, 2.0, 0.0, {
            outage: true,
            scored: false,
            error: 2.0,
        }),
        quarterRow(methodDate, 14, 15, 1.0, 2.45),
        quarterRow(methodDate, 14, 30, 1.2, 1.1),
        quarterRow(methodDate, 14, 45, 1.3, 1.2),
    ];
    const day = buildDay(methodDate, quarters, 15).days[0]!;
    const groups = comparedQuarterHours(day, region.timezone);
    const worstQuarter = worstScoredInterval(quarters, groups);
    expect(worstQuarter).toEqual({
        row: quarters[1],
        hourStart: groups[0]!.hour.start,
        ties: 0,
    });
});

for (const language of ["tr", "en"] as const) {
    const tr = language === "tr";

    test(`hourly worst-miss jump banner ignores excluded/curtailed/null rows, focuses, highlights transiently and stays clean in ${language}`, async ({
        page,
    }) => {
        const consoleErrors: string[] = [];
        page.on("console", (msg) => {
            if (msg.type() === "error") consoleErrors.push(msg.text());
        });
        page.on("pageerror", (err) => consoleErrors.push(err.message));

        const hours: PerformanceHour[] = [
            comparisonHour(methodDate, 7, 1.0, null),
            comparisonHour(methodDate, 8, 12.0, 1.0, {
                outage: true,
                scored: false,
            }),
            comparisonHour(methodDate, 9, 14.0, 4.0, {
                curtailed: true,
                scored: false,
            }),
            comparisonHour(methodDate, 10, 8.2, 8.0),
            comparisonHour(methodDate, 11, 10.5, 10.0),
            comparisonHour(methodDate, 12, 12.0, 12.0),
            comparisonHour(methodDate, 13, 13.0, 12.6),
            comparisonHour(methodDate, 14, 10.16, 12.0),
            comparisonHour(methodDate, 15, 11.0, 10.7),
            comparisonHour(methodDate, 16, 8.0, 7.8),
            comparisonHour(methodDate, 17, 4.0, 3.9),
        ];

        await mockHourlyComparison(page, language, "viewer", () =>
            buildDay(methodDate, hours, 60),
        );

        for (const viewport of [
            { width: 390, height: 844 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );

            const banner = page.getByRole("button", {
                name: tr
                    ? /En büyük fark 14:00–15:00, −1,840\sMWh.*Satıra git/
                    : /Largest difference 14:00–15:00, −1\.840\sMWh.*Jump to row/,
            });
            await expect(banner).toBeVisible();
            await expect(banner).toHaveCSS(
                "font-variant-numeric",
                /tabular-nums/,
            );

            await banner.click();

            const targetRow = page
                .locator(".comparison-hours tbody tr")
                .filter({
                    has: page.getByRole("rowheader", {
                        name: "14:00–15:00",
                        exact: true,
                    }),
                });
            await expect(targetRow).toBeFocused();
            await expect(targetRow).toBeInViewport();
            // Transient highlight transitions smoothly and clears back to transparent.
            await expect(targetRow).toHaveCSS("transition-duration", "1.6s");
            await expect(targetRow).toHaveCSS(
                "background-color",
                "rgba(0, 0, 0, 0)",
                { timeout: 3500 },
            );

            // Re-clicking from the banner focuses and restarts the transient highlight.
            await banner.focus();
            await page.keyboard.press("Enter");
            await expect(targetRow).toBeFocused();
            await expect(targetRow).toHaveCSS("transition-duration", "1.6s");

            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(viewport.width);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
        expect(consoleErrors).toEqual([]);
    });

    test(`tie count indicator displays concise tie count and jumps to earliest tied row in ${language}`, async ({
        page,
    }) => {
        const hours: PerformanceHour[] = [
            comparisonHour(methodDate, 9, 5.0, 4.8),
            comparisonHour(methodDate, 10, 8.5, 10.0),
            comparisonHour(methodDate, 11, 11.0, 10.5),
            comparisonHour(methodDate, 13, 11.5, 10.0),
            comparisonHour(methodDate, 14, 7.0, 8.5),
        ];

        await mockHourlyComparison(page, language, "viewer", () =>
            buildDay(methodDate, hours, 60),
        );
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

        const banner = page.getByRole("button", {
            name: tr
                ? /En büyük fark 10:00–11:00, −1,500\sMWh \(\+2 eşit\).*Satıra git/
                : /Largest difference 10:00–11:00, −1\.500\sMWh \(\+2 tied\).*Jump to row/,
        });
        await expect(banner).toBeVisible();
        await banner.click();

        const targetRow = page.locator(".comparison-hours tbody tr").filter({
            has: page.getByRole("rowheader", {
                name: "10:00–11:00",
                exact: true,
            }),
        });
        await expect(targetRow).toBeFocused();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`15-min worst-miss jump auto-expands parent hour, focuses quarter row and resets expanded group on date switch in ${language}`, async ({
        page,
    }) => {
        const consoleErrors: string[] = [];
        page.on("console", (msg) => {
            if (msg.type() === "error") consoleErrors.push(msg.text());
        });
        page.on("pageerror", (err) => consoleErrors.push(err.message));

        const earlier = "2026-11-10";
        const day1Hours: PerformanceHour[] = [
            quarterRow(earlier, 14, 0, 1.0, 1.0),
            quarterRow(earlier, 14, 15, 1.0, 1.0),
            quarterRow(earlier, 14, 30, 1.0, 1.0),
            quarterRow(earlier, 14, 45, 1.0, 1.0),
        ];
        const day2Hours: PerformanceHour[] = [
            quarterRow(methodDate, 9, 0, 1.0, 0.9),
            quarterRow(methodDate, 9, 15, 1.0, 0.9),
            quarterRow(methodDate, 9, 30, 1.0, 0.9),
            quarterRow(methodDate, 9, 45, 1.0, 0.9),
            quarterRow(methodDate, 10, 0, 1.2, 1.1),
            quarterRow(methodDate, 10, 15, 1.2, 1.1),
            quarterRow(methodDate, 10, 30, 1.2, 1.1),
            quarterRow(methodDate, 10, 45, 1.2, 1.1),
            quarterRow(methodDate, 14, 0, 2.0, 0.0, {
                outage: true,
                scored: false,
            }),
            quarterRow(methodDate, 14, 15, 0.5, 1.75),
            quarterRow(methodDate, 14, 30, 1.5, 1.4),
            quarterRow(methodDate, 14, 45, 1.5, 1.4),
        ];

        const day1 = buildDay(earlier, day1Hours, 15).days[0]!;
        const day2 = buildDay(methodDate, day2Hours, 15).days[0]!;
        const range = {
            ...buildDay(methodDate, day2Hours, 15),
            start_date: earlier,
            end_date: methodDate,
            requested_days: 2,
            compared_days: 2,
            compared_intervals:
                day1.compared_intervals + day2.compared_intervals,
            days: [day1, day2],
        };

        await mockHourlyComparison(page, language, "viewer", () => range);
        await routePlant(page, 15);

        for (const viewport of [
            { width: 390, height: 844 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            await page.goto(
                `${comparison}&start=${earlier}&end=${methodDate}&day=${methodDate}`,
            );

            const parentToggle = page.getByRole("button", {
                name: /14:00–15:00/,
            });
            const otherToggle = page.getByRole("button", {
                name: /09:00–10:00/,
            });
            await expect(parentToggle).toHaveAttribute(
                "aria-expanded",
                "false",
            );
            await expect(otherToggle).toHaveAttribute("aria-expanded", "false");

            const banner = page.getByRole("button", {
                name: tr
                    ? /En büyük fark 14:15–14:30, −1,250\sMWh.*Satıra git/
                    : /Largest difference 14:15–14:30, −1\.250\sMWh.*Jump to row/,
            });
            await expect(banner).toBeVisible();
            await banner.click();

            await expect(parentToggle).toHaveAttribute("aria-expanded", "true");
            await expect(otherToggle).toHaveAttribute("aria-expanded", "false");

            const targetQuarter = page
                .locator(".comparison-hours tbody tr.forecast-quarter-row")
                .filter({
                    has: page.getByRole("rowheader", {
                        name: "14:15–14:30",
                        exact: true,
                    }),
                });
            await expect(targetQuarter).toBeVisible();
            await expect(targetQuarter).toBeFocused();
            await expect(targetQuarter).toBeInViewport();

            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(viewport.width);
            expect(await accessibilityViolations(page)).toEqual([]);
        }

        // Switching to an earlier day that also has a 14:00–15:00 group resets it to collapsed and hides the banner on a zero-error day.
        await page
            .getByRole("button", {
                name: tr ? "10 Kas" : "10 Nov",
                exact: true,
            })
            .click();
        await expect(page.locator(".comparison-hours caption")).toHaveText(
            tr ? "10 Kasım 2026" : "10 Nov 2026",
        );
        await expect(
            page.getByRole("button", {
                name: tr ? /En büyük fark/ : /Largest difference/,
            }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: /14:00–15:00/ }),
        ).toHaveAttribute("aria-expanded", "false");

        expect(consoleErrors).toEqual([]);
    });
}

test("jump banner respects prefers-reduced-motion: reduce with instant scroll, static tint and clean blur", async ({
    page,
}) => {
    const hours: PerformanceHour[] = [
        comparisonHour(methodDate, 9, 8.0, 7.9),
        comparisonHour(methodDate, 10, 10.0, 12.25),
        comparisonHour(methodDate, 11, 11.0, 10.8),
    ];
    await mockHourlyComparison(page, "en", "viewer", () =>
        buildDay(methodDate, hours, 60),
    );
    await page.addInitScript(() => {
        const calls: ScrollIntoViewOptions[] = [];
        (
            window as unknown as { __scrollCalls?: ScrollIntoViewOptions[] }
        ).__scrollCalls = calls;
        const descriptor = Object.getOwnPropertyDescriptor(
            Element.prototype,
            "scrollIntoView",
        );
        const nativeScroll =
            typeof descriptor?.value === "function"
                ? (descriptor.value as (
                      arg?: boolean | ScrollIntoViewOptions,
                  ) => void)
                : null;
        if (!nativeScroll) return;
        Element.prototype.scrollIntoView = function (
            arg?: boolean | ScrollIntoViewOptions,
        ) {
            if (arg && typeof arg === "object") calls.push(arg);
            return Reflect.apply(nativeScroll, this, [arg]);
        };
    });

    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
    const banner = page.getByRole("button", {
        name: /Largest difference 10:00–11:00, −2\.250\sMWh.*Jump to row/,
    });
    await banner.click();

    const targetRow = page.locator(".comparison-hours tbody tr").filter({
        has: page.getByRole("rowheader", { name: "10:00–11:00", exact: true }),
    });
    await expect(targetRow).toBeFocused();
    await expect(targetRow).toHaveCSS("background-color", "rgb(254, 242, 223)");
    const calls = await page.evaluate(
        () =>
            (window as unknown as { __scrollCalls?: ScrollIntoViewOptions[] })
                .__scrollCalls ?? [],
    );
    expect(calls.at(-1)?.behavior).toBe("auto");
    const motion = await targetRow.evaluate((el) => ({
        transitionDuration: getComputedStyle(el).transitionDuration,
        animationName: getComputedStyle(el).animationName,
    }));
    expect(motion).toEqual({
        transitionDuration: "0s",
        animationName: "none",
    });

    // Moving focus away clears the static highlight cleanly.
    await banner.focus();
    await expect(targetRow).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");

    await page.emulateMedia({ reducedMotion: "no-preference" });
    await banner.click();
    await expect(targetRow).toBeFocused();
    const smoothCalls = await page.evaluate(
        () =>
            (window as unknown as { __scrollCalls?: ScrollIntoViewOptions[] })
                .__scrollCalls ?? [],
    );
    expect(smoothCalls.at(-1)?.behavior).toBe("smooth");
});

test("paired KGÜP day and scored outage row preserve WCAG AA contrast during highlight and kWh plant fits 320px", async ({
    page,
}) => {
    const pairedHours: PerformanceHour[] = [
        comparisonHour(methodDate, 10, 12.0, 10.5, { planned: 11.0 }),
        comparisonHour(methodDate, 11, 2.0, 0.0, {
            planned: 1.0,
            outage: true,
            scored: true,
        }),
    ];
    await mockHourlyComparison(page, "tr", "viewer", () =>
        buildDay(methodDate, pairedHours, 60, { planState: "paired" }),
    );
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

    const banner = page.getByRole("button", {
        name: /En büyük fark 11:00–12:00, \+2,000\sMWh.*Satıra git/,
    });
    await banner.click();
    const outageRow = page.locator(".comparison-hours tbody tr").filter({
        has: page.getByRole("rowheader", { name: /11:00–12:00/ }),
    });
    await expect(outageRow).toBeFocused();
    await expect(outageRow).toHaveCSS("background-color", "rgb(254, 242, 223)");
    expect(await accessibilityViolations(page)).toEqual([]);

    // Unlicensed kWh plant displays kWh (never MWh) and fits 320px width with zero overflow.
    const kwhHours: PerformanceHour[] = [
        comparisonHour(methodDate, 10, 0.05, 0.042),
        comparisonHour(methodDate, 11, 0.06, 0.095),
    ];
    await mockHourlyComparison(page, "tr", "viewer", () =>
        buildDay(methodDate, kwhHours, 60, { units: unlicensed800KwUnits }),
    );
    await routePlant(page, 60, unlicensed800KwUnits);
    await page.setViewportSize({ width: 320, height: 844 });
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

    const kwhBanner = page.getByRole("button", {
        name: /En büyük fark 11:00–12:00, −35\skWh.*Satıra git/,
    });
    await expect(kwhBanner).toBeVisible();
    await expect(page.locator(".comparison-results")).not.toContainText(/MWh/);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("same-day live refresh changing the worst hour updates the banner without stealing focus", async ({
    page,
}) => {
    const firstPayload = buildDay(
        methodDate,
        [
            comparisonHour(methodDate, 10, 10.0, 12.0),
            comparisonHour(methodDate, 14, 10.0, 10.5),
        ],
        60,
    );
    const refreshedPayload = buildDay(
        methodDate,
        [
            comparisonHour(methodDate, 10, 10.0, 11.0),
            comparisonHour(methodDate, 14, 10.0, 13.5),
        ],
        60,
    );
    let refreshed = false;
    await mockHourlyComparison(page, "en", "viewer", () =>
        refreshed ? refreshedPayload : firstPayload,
    );
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

    const firstBanner = page.getByRole("button", {
        name: /Largest difference 10:00–11:00, −2\.000\sMWh.*Jump to row/,
    });
    await firstBanner.click();
    const row10 = page.locator(".comparison-hours tbody tr").filter({
        has: page.getByRole("rowheader", { name: "10:00–11:00", exact: true }),
    });
    await expect(row10).toBeFocused();

    // Move focus to the Excel download button, then trigger a same-day refresh on return.
    const download = page.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await download.focus();
    await expect(download).toBeFocused();

    await page.clock.setFixedTime(new Date("2026-11-12T12:00:10Z"));
    refreshed = true;
    const response = page.waitForResponse((res) =>
        res.url().includes("/performance/"),
    );
    await page.evaluate(() => {
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        );
    });
    await response;
    await expect(
        page.getByRole("button", {
            name: /Largest difference 14:00–15:00, −3\.500\sMWh.*Jump to row/,
        }),
    ).toBeVisible();
    await expect(download).toBeFocused();
});

test("all-missing and all-excluded days hide the jump banner cleanly", async ({
    page,
}) => {
    const hours: PerformanceHour[] = [
        comparisonHour(methodDate, 9, 10, null),
        comparisonHour(methodDate, 10, 0, 0, { outage: true, scored: false }),
        comparisonHour(methodDate, 11, 12, 4, {
            curtailed: true,
            scored: false,
        }),
    ];
    await mockHourlyComparison(page, "tr", "viewer", () =>
        buildDay(methodDate, hours, 60),
    );
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

    await expect(
        page.getByRole("heading", { name: "Saatler (MWh)", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: /En büyük fark/ }),
    ).toHaveCount(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});
