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
const dates = [first, second, methodDate];
const range = `${plantPath}/production/?view=comparison&start=${first}&end=${methodDate}`;
const words = {
    en: {
        model: "Model forecast",
        live: "Forecast",
        days: "3 days · 3 hours",
        counted: (count: number) =>
            `Model forecast on ${count} ${count === 1 ? "day" : "days"}`,
        provisional: "Partly provisional output",
        back: "Back to days",
    },
    tr: {
        model: "Model tahmini",
        live: "Tahmin",
        days: "3 gün · 3 saat",
        counted: (count: number) => `${count} günde model tahmini`,
        provisional: "Kısmen geçici üretim",
        back: "Günlere dön",
    },
} as const;

function comparedDays(modelDays: readonly string[]) {
    const base = hourlyComparison();
    return {
        ...base,
        start_date: first,
        end_date: methodDate,
        requested_days: 3,
        evidence: comparisonEvidence("some", modelDays.length),
        compared_days: 3,
        compared_intervals: 3,
        forecast_name:
            modelDays.length === 3 ? ("model" as const) : ("forecast" as const),
        days: dates.map((date) => ({
            ...base.days[1]!,
            date,
            forecast_name: modelDays.includes(date)
                ? ("model" as const)
                : ("forecast" as const),
            evidence: comparisonEvidence(
                date === methodDate ? "all" : "none",
                modelDays.includes(date) ? 1 : 0,
            ),
            forecast_slot_at: "2026-11-08T05:40:00Z",
            forecast_calculated_afterwards: modelDays.includes(date),
            provisional_production:
                date === methodDate ? ("all" as const) : ("none" as const),
            compared_intervals: 1,
            hours: [comparisonHour(date, 11, 20, 16.5)],
        })),
    };
}

for (const language of ["en", "tr"] as const) {
    const copy = words[language];
    for (const days of [[], [second], [first, second], dates]) {
        test(`Comparison names ${days.length} of 3 days model forecasts in ${language}`, async ({
            page,
        }) => {
            await mockHourlyComparison(page, language, "viewer", () =>
                comparedDays(days),
            );
            const every = days.length === dates.length;
            const mixed = days.length > 0 && !every;
            for (const width of [390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                await page.goto(range);
                await expect(page.locator(".comparison-coverage")).toHaveText(
                    [
                        copy.days,
                        ...(mixed ? [copy.counted(days.length)] : []),
                        copy.provisional,
                    ].join(" · "),
                );
                await expect(
                    page.locator(".comparison-list-table thead th").nth(1),
                ).toHaveText(every ? copy.model : copy.live);
                await expect(
                    page
                        .locator(".comparison-list-table tbody")
                        .getByText(copy.model),
                ).toHaveCount(mixed ? days.length : 0);
                for (const date of dates) {
                    await page
                        .locator(".comparison-date-button")
                        .filter({ has: page.locator(`[datetime="${date}"]`) })
                        .click();
                    const opened = page.locator(".comparison-day");
                    await expect(
                        opened.locator(`h3 [datetime="${date}"]`),
                    ).toBeVisible();
                    const name = days.includes(date) ? copy.model : copy.live;
                    await expect(
                        opened.locator(".comparison-error-card tbody th"),
                    ).toContainText(name);
                    await expect(
                        opened.locator(".comparison-hours thead th").nth(2),
                    ).toHaveText(name);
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
