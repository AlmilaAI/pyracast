import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { comparisonEvidence } from "./support/workspace";

const first = "2026-11-09";
const second = "2026-11-10";
const range = `${plantPath}/production/?view=comparison&start=${first}&end=${methodDate}`;
const words = {
    en: {
        mark: "Calculated afterwards",
        time: "Forecast time:",
        days: "3 days · 3 hours",
        two: "2 days calculated afterwards",
        one: "1 day calculated afterwards",
        provisional: "Partly provisional output",
        back: "Back to days",
    },
    tr: {
        mark: "Sonradan hesaplandı",
        time: "Tahmin saati:",
        days: "3 gün · 3 saat",
        two: "2 günün tahmini sonradan hesaplandı",
        one: "1 günün tahmini sonradan hesaplandı",
        provisional: "Kısmen geçici üretim",
        back: "Günlere dön",
    },
} as const;

function comparedDays(calculatedAfterwards: readonly string[]) {
    const base = hourlyComparison();
    return {
        ...base,
        start_date: first,
        end_date: methodDate,
        requested_days: 3,
        evidence: comparisonEvidence("some", calculatedAfterwards.length),
        compared_days: 3,
        compared_intervals: 3,
        days: [first, second, methodDate].map((date) => ({
            ...base.days[1]!,
            date,
            evidence: comparisonEvidence(
                date === methodDate ? "all" : "none",
                calculatedAfterwards.includes(date) ? 1 : 0,
            ),
            forecast_slot_at: "2026-11-08T05:40:00Z",
            forecast_calculated_afterwards: calculatedAfterwards.includes(date),
            provisional_production:
                date === methodDate ? ("all" as const) : ("none" as const),
            compared_intervals: 1,
            hours: [comparisonHour(date, 11, 20, 16.5)],
        })),
    };
}

for (const language of ["en", "tr"] as const) {
    const copy = words[language];
    for (const { name, days, line, rows } of [
        { name: "no day", days: [], line: [], rows: 0 },
        {
            name: "every day",
            days: [first, second, methodDate],
            line: [copy.mark],
            rows: 0,
        },
        {
            name: "the days up to one",
            days: [first, second],
            line: [copy.two],
            rows: 2,
        },
        {
            name: "a day between live ones",
            days: [second],
            line: [copy.one],
            rows: 1,
        },
    ]) {
        test(`Comparison marks ${name} as calculated afterwards in ${language}`, async ({
            page,
        }) => {
            await mockHourlyComparison(page, language, "viewer", () =>
                comparedDays(days),
            );
            for (const width of [390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                await page.goto(range);
                await expect(page.locator(".comparison-coverage")).toHaveText(
                    [copy.days, ...line, copy.provisional].join(" · "),
                );
                await expect(
                    page
                        .locator(".comparison-list-table tbody")
                        .getByText(copy.mark),
                ).toHaveCount(rows);
                const heading = page.locator(".comparison-day-heading");
                for (const date of [first, second, methodDate]) {
                    await page
                        .locator(".comparison-date-button")
                        .filter({ has: page.locator(`[datetime="${date}"]`) })
                        .click();
                    await expect(
                        heading.locator(`h3 [datetime="${date}"]`),
                    ).toBeVisible();
                    const afterwards = days.includes(date);
                    await expect(heading.locator(".tag")).toHaveText(
                        afterwards ? [copy.mark] : [],
                    );
                    await expect(
                        page
                            .locator(".comparison-timestamps")
                            .getByText(copy.time),
                    ).toHaveCount(afterwards ? 0 : 1);
                    if (width === 390)
                        await page
                            .getByRole("button", { name: copy.back })
                            .click();
                }
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            }
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}
