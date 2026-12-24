import { expect, test } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    missingForecast,
    mockRetrospectiveForecast,
    plantPath,
    publishedForecast,
    retrospectiveDate,
    retrospectiveForecast,
} from "./support/forecast-series";
import { mockApi } from "./support/workspace";

const labels = {
    en: {
        heading: "Production forecast",
        tag: "Calculated afterwards",
        date: "Friday 6 November",
        total: "Daily total",
        energy: "22.00 MWh",
        file: "Download Excel",
        chart: "Hourly production (MWh)",
        interval: "Interval",
        time: "Forecast time",
        hourly: "Hourly values",
        column: "Forecast (MWh)",
        issuedDetails:
            /Forecast data:|Forecast of |Forecast made at |Model forecast|Calculated from the data|With outage|Closest to actual|technical details/i,
    },
    tr: {
        heading: "Üretim tahmini",
        tag: "Sonradan hesaplandı",
        date: "6 Kasım Cuma",
        total: "Günlük toplam",
        energy: "22,00 MWh",
        file: "Excel indir",
        chart: "Saatlik üretim (MWh)",
        interval: "Aralık",
        time: "Tahmin saati",
        hourly: "Saatlik değerler",
        column: "Tahmin (MWh)",
        issuedDetails:
            /Tahmin verisi:|Model tahmini|Bir gün önceden bilinen|Kesinti dahil|gerçeğe en yakın|teknik bilgiler/i,
    },
};

const forecastPath = `${plantPath}/forecast/?date=`;

for (const language of ["en", "tr"] as const) {
    const words = labels[language];
    for (const role of ["admin", "viewer"] as const) {
        test(`an estimate has its own day figures for a workspace ${role} in ${language}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            const reads = await mockRetrospectiveForecast(page, language, role);
            await page.goto(forecastPath + retrospectiveDate);
            const panel = page.locator("section.panel");
            const heading = panel.getByRole("heading", { name: words.heading });
            await expect(heading).toBeVisible();
            await expect(panel.locator(".section-heading .fine")).toHaveText([
                words.date,
            ]);
            const tag = panel.locator(".day-totals .tag");
            await expect(tag).toHaveText(words.tag);
            await expect(panel.locator(".day-total")).toContainText(
                words.total,
            );
            await expect(panel.locator(".day-total strong")).toHaveText(
                words.energy,
            );
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
            await expect(panel.getByText(words.issuedDetails)).toHaveCount(0);

            const chart = panel.getByRole("img", { name: words.chart });
            await expect(
                page.getByLabel(words.interval, { exact: true }),
            ).toHaveCount(0);
            const hourly = panel.getByRole("table", { name: words.hourly });
            await expect(
                hourly.getByRole("columnheader", { name: words.column }),
            ).toBeVisible();
            await expect(chart).toHaveClass("chart outlined");
            const bars = chart.locator(".chart-column > div");
            await expect(bars.nth(0)).toHaveCSS("border-top-width", "2px");
            await expect(bars.nth(0)).toHaveCSS("border-bottom-width", "0px");
            await expect(bars.nth(0)).toHaveCSS(
                "background-color",
                "rgba(0, 0, 0, 0)",
            );
            await expect(bars.nth(1)).toHaveCSS("border-top-width", "0px");

            const download = panel.getByRole("button", { name: words.file });
            for (const width of [390, 1440, 320]) {
                await page.setViewportSize({ width, height: 844 });
                await expect(tag).toBeVisible();
                const headingBox = await heading.boundingBox();
                const tagBox = await tag.boundingBox();
                const downloadBox = await download.boundingBox();
                expect(headingBox!.x + headingBox!.width).toBeLessThanOrEqual(
                    width,
                );
                expect(tagBox!.x).toBeGreaterThanOrEqual(0);
                expect(tagBox!.x + tagBox!.width).toBeLessThanOrEqual(width);
                expect(downloadBox!.height).toBeGreaterThanOrEqual(44);
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            }
            expect(await accessibilityViolations(page)).toEqual([]);
            expect(
                new Set(reads.map((query) => query.get("resolution_minutes"))),
            ).toEqual(new Set([null]));
        });
    }
}

test("a complete zero estimate shows zero with no outlined generation", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer", [0]);
    await page.goto(forecastPath + retrospectiveDate);
    await expect(page.locator(".day-total strong")).toHaveText("0.00 MWh");
    const bar = page
        .getByRole("img", { name: labels.en.chart })
        .locator(".chart-column > div");
    await expect(bar).toHaveCSS("border-top-width", "0px");
});

test("an estimate with a missing interval shows the missing-data notice and no total", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer", [10, null, 12]);
    await page.goto(forecastPath + retrospectiveDate);
    const panel = page.locator("section.panel");
    await expect(
        panel.getByRole("heading", { name: labels.en.heading }),
    ).toBeVisible();
    await expect(
        panel.getByText("Data is missing for some hours.", { exact: true }),
    ).toBeVisible();
    await expect(panel.locator(".day-total")).toHaveCount(0);
});

test("an unsupported Best forecast address returns to the Automatic estimate", async ({
    page,
}) => {
    await mockRetrospectiveForecast(page, "en", "viewer");
    await page.goto(`${forecastPath}${retrospectiveDate}&forecast=best`);
    await expect(page).toHaveURL((url) => !url.searchParams.has("forecast"));
    await expect(
        page.getByRole("heading", { name: labels.en.heading }),
    ).toBeVisible();
    await expect(page.locator("section.panel .day-totals .tag")).toHaveText(
        labels.en.tag,
    );
});

test("issued forecasts take precedence and dates clear the old figures while loading", async ({
    page,
}) => {
    await mockApi(page);
    const firstIssued = "2026-11-05";
    const empty = "2026-11-07";
    const lastIssued = "2026-11-08";
    const replies = new Map(
        [retrospectiveDate, empty, lastIssued].map((date) => [
            date,
            Promise.withResolvers<void>(),
        ]),
    );
    await page.route("**/plants/21/forecast/**", async (route) => {
        const date =
            new URL(route.request().url()).searchParams.get("date") ??
            firstIssued;
        await replies.get(date)?.promise;
        const json =
            date === empty
                ? missingForecast(date)
                : date === retrospectiveDate
                  ? retrospectiveForecast(date, 60)
                  : {
                        ...publishedForecast(60),
                        date,
                        retrospective: retrospectiveForecast(date, 60)
                            .retrospective,
                    };
        await route.fulfill({ json });
    });
    await page.goto(forecastPath + firstIssued);
    const panel = page.locator("section.panel");
    const issuedHeading = panel.getByRole("heading", {
        name: "Production forecast",
    });
    const estimateTag = panel.locator(".day-totals .tag", {
        hasText: labels.en.tag,
    });
    const missing = panel.getByText("No forecast for this day.");
    await expect(issuedHeading).toBeVisible();
    await expect(estimateTag).toHaveCount(0);
    for (const [date, loaded] of [
        [retrospectiveDate, estimateTag],
        [empty, missing],
        [lastIssued, issuedHeading],
    ] as const) {
        await page.getByLabel("Day", { exact: true }).fill(date);
        try {
            await expect(panel.getByRole("status")).toHaveText(
                "Loading generation forecast…",
            );
            await expect(panel.getByRole("heading")).toHaveCount(0);
            await expect(panel.locator(".day-total")).toHaveCount(0);
            await expect(
                panel.getByRole("button", { name: labels.en.file }),
            ).toHaveCount(0);
        } finally {
            replies.get(date)?.resolve();
        }
        await expect(loaded).toBeVisible();
        if (date === retrospectiveDate) {
            await expect(panel.locator(".day-total")).toContainText(
                labels.en.total,
            );
            await expect(panel.locator(".day-total strong")).toHaveText(
                labels.en.energy,
            );
        }
    }
    await expect(estimateTag).toHaveCount(0);
});
// trial
