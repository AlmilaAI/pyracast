import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { comparisonEvidence } from "./support/workspace";

const dates = ["2026-12-01", "2026-12-02", "2026-12-03"];
const hours = [8, 9, 10, 11];

function planDay(date: string, copied: boolean) {
    return {
        date,
        reason: null,
        forecast_slot_at: `${date}T05:40:00Z`,
        plan_state: "paired" as const,
        compared_intervals: 4,
        evidence: { ...comparisonEvidence(), gap_mwh: copied ? null : 4 },
        forecast_error_total_mwh: copied ? 8.04 : 4,
        forecast_error_average_mwh: copied ? 2.01 : 1,
        forecast_error_share: copied ? 0.201 : 0.1,
        plan_error_share: 0.2,
        plan_error_total_mwh: 8,
        plan_error_average_mwh: 2,
        lower_error: copied ? null : ("forecast" as const),
        plan_matches_forecast: copied
            ? { kind: "compared" as const, forecast_time: null }
            : null,
        hours: hours.map((hour) =>
            comparisonHour(date, hour, copied ? 12.01 : 11, 10, {
                planned: 12,
                lowerError: copied ? null : "forecast",
            }),
        ),
    };
}

function range(ownDays: number) {
    const days = dates.map((date, index) => planDay(date, index >= ownDays));
    const forecastTotal = ownDays * 4 + (days.length - ownDays) * 8.04;
    return {
        ...hourlyComparison(),
        start_date: dates[0]!,
        end_date: dates.at(-1)!,
        requested_days: days.length,
        compared_days: days.length,
        daylight_intervals: 12,
        compared_intervals: 12,
        evidence: { ...comparisonEvidence(), gap_mwh: ownDays ? 3.92 : null },
        plan_state: "paired" as const,
        forecast_error_total_mwh: forecastTotal,
        forecast_error_average_mwh: forecastTotal / 12,
        forecast_error_share: ownDays ? 0.167 : 0.201,
        plan_error_share: 0.2,
        plan_error_total_mwh: 24,
        plan_error_average_mwh: 2,
        lower_error: ownDays > 0 ? ("forecast" as const) : null,
        days,
    };
}

for (const { language, forecast, plan, allDays, someDays } of [
    {
        language: "en",
        forecast: "KGÜP forecast",
        plan: "KGÜP",
        allDays: "KGÜP matches the rounded forecast on 3 of 3 days.",
        someDays: "KGÜP matches the rounded forecast on 2 of 3 days.",
    },
    {
        language: "tr",
        forecast: "KGÜP tahmini",
        plan: "KGÜP",
        allDays: "KGÜP, 3 günün 3 gününde yuvarlanmış tahminle aynı.",
        someDays: "KGÜP, 3 günün 2 gününde yuvarlanmış tahminle aynı.",
    },
] as const)
    for (const width of [390, 1280])
        test(`a range says where the plan was our own forecast in ${language} at ${width} px`, async ({
            page,
        }) => {
            let ownDays = 0;
            await mockHourlyComparison(page, language, "viewer", () =>
                range(ownDays),
            );
            await page.clock.setFixedTime(new Date("2026-12-04T09:00:00Z"));
            await page.setViewportSize({ width, height: 844 });
            const address = `${plantPath}/production/?view=comparison&start=${dates[0]}&end=${dates.at(-1)}`;
            const overview = page.locator(".comparison-range-overview");
            const marked = overview.locator(".comparison-lower-error");

            await page.goto(address);
            await expect(overview.getByRole("rowheader")).toHaveText([
                `${forecast} Pyracast`,
                `${plan} ${language === "tr" ? "Santral" : "Plant"}`,
            ]);
            await expect(marked).toHaveCount(0);
            await expect(overview.locator(".comparison-verdict")).toHaveCount(
                0,
            );
            await expect(overview.getByText(allDays)).toBeVisible();
            await expect(
                overview.locator(".comparison-error-card tbody td:last-child"),
            ).toHaveText(
                language === "tr" ? ["%20,1", "%20,0"] : ["20.1%", "20.0%"],
            );
            await expect(overview.getByText(someDays)).toHaveCount(0);
            expect(await accessibilityViolations(page)).toEqual([]);

            ownDays = 1;
            await page.goto(address);
            await expect(overview.getByText(someDays)).toBeVisible();
            await expect(
                overview.getByRole("rowheader", {
                    name: `${plan} ${language === "tr" ? "Santral" : "Plant"}`,
                }),
            ).toBeVisible();
            await expect(marked).toHaveCount(1);
            await expect(marked).toContainText(forecast);
            await expect(overview.locator(".comparison-verdict")).toHaveText(
                language === "tr"
                    ? "KGÜP tahmini 3,92 MWh daha yakın."
                    : "KGÜP forecast is closer by 3.92 MWh.",
            );
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            expect(await accessibilityViolations(page)).toEqual([]);
        });
