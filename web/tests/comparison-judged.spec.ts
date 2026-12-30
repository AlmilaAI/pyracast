import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { comparisonEvidence } from "./support/workspace";

const estimated = "2026-12-01";
const live = "2026-12-02";
const updated = "2026-12-03";
const page0 = `${plantPath}/production/?view=comparison`;

function day(date: string, slot: string) {
    return {
        date,
        reason: null,
        forecast_slot_at: slot,
        provisional_production: "none" as const,
        plan_state: "paired" as const,
        compared_intervals: 5,
        forecast_error_total_mwh: 7,
        forecast_error_average_mwh: 1.4,
        plan_error_total_mwh: 12.8,
        plan_error_average_mwh: 2.56,
        lower_error: "forecast" as const,
        hours: [
            comparisonHour(date, 8, 6, 7, { planned: 5.5 }),
            comparisonHour(date, 9, 12, 12, { planned: 14 }),
            comparisonHour(date, 10, 18, 15, { planned: 19 }),
            comparisonHour(date, 11, 22, 20, { planned: 25 }),
            comparisonHour(date, 12, 21, 20, { planned: 25 }),
            comparisonHour(date, 13, 12, null, {
                planned: 25,
                outage: true,
                scored: false,
            }),
        ],
    };
}

function record(query: URLSearchParams) {
    const days = [
        {
            ...day(estimated, "2026-11-30T05:40:00Z"),
            forecast_calculated_afterwards: true,
        },
        day(live, "2026-12-01T05:40:00Z"),
        {
            ...day(updated, "2026-12-02T05:40:00Z"),
            forecast_updated_at: "2026-12-02T11:12:00Z",
            assumed_state: {
                stations_in_service: 23,
                station_count: 28,
                panels_mwp: 107.18,
                since: "2026-12-02",
                whole_plant: false,
            },
            plan_matches_forecast: {
                kind: "other" as const,
                forecast_time: "08:40",
            },
        },
    ].filter(({ date }) => date >= (query.get("start_date") ?? updated));
    return {
        ...hourlyComparison(),
        evidence: comparisonEvidence(
            "none",
            days[0]!.date === estimated ? 1 : 0,
        ),
        first_forecast_date: estimated,
        first_daily_forecast_date: live,
        start_date: days[0]!.date,
        end_date: updated,
        requested_days: days.length,
        compared_days: days.length,
        daylight_intervals: 6 * days.length,
        compared_intervals: 5 * days.length,
        plan_state: "paired" as const,
        forecast_error_total_mwh: 7 * days.length,
        forecast_error_average_mwh: 1.4,
        plan_error_total_mwh: 12.8 * days.length,
        plan_error_average_mwh: 2.56,
        lower_error: "forecast" as const,
        days,
    };
}

for (const { language, copy } of [
    {
        language: "en",
        copy: {
            range: "Date range",
            daily: "Daily forecasts since 2 Dec",
            whole: "Whole record",
            wholeCoverage:
                "Common hours · 3 days · 15 of 18 hours · 1 day calculated afterwards",
            dailyCoverage: "Common hours · 2 days · 10 of 12 hours",
            plan: "KGÜP (production plan)",
            slot: "Forecast time: 2 Dec 2026, 08:40",
            update: "Updated: 14:12",
            stations: "In service: 23/28 stations, 107.18 MWp (since 2 Dec)",
            match: "KGÜP matches our rounded 08:40 forecast in all 5 compared hours.",
        },
    },
    {
        language: "tr",
        copy: {
            range: "Tarih aralığı",
            daily: "Günlük tahmin (2 Ara ve sonrası)",
            whole: "Tüm kayıt",
            wholeCoverage:
                "Ortak saatler · 3 gün · 18 saatten 15 saat · 1 günün tahmini sonradan hesaplandı",
            dailyCoverage: "Ortak saatler · 2 gün · 12 saatten 10 saat",
            plan: "KGÜP",
            slot: "Tahmin saati: 2 Aralık 2026, 08:40",
            update: "Güncellendi: 14:12",
            stations:
                "Devrede: 23/28 istasyon, 107,18 MWp (2 Ara tarihinden beri)",
            match: "KGÜP, karşılaştırılan 5 saatin tümünde yuvarlanmış 08:40 tahminimizle aynı.",
        },
    },
] as const)
    for (const width of [390, 1280])
        test(`Comparison says which forecast and plan it judges in ${language} at ${width} px`, async ({
            page,
        }) => {
            await mockHourlyComparison(page, language, "viewer", record);
            await page.clock.setFixedTime(new Date("2026-12-04T09:00:00Z"));
            await page.setViewportSize({ width, height: 844 });
            await page.goto(page0);
            const range = page.getByLabel(copy.range, { exact: true });
            const coverage = page.locator(".comparison-coverage");
            if (width === 390)
                await page.locator(".comparison-disclosure").click();
            await range.selectOption({ label: copy.whole });
            await expect(coverage).toHaveText(copy.wholeCoverage);
            if (width === 390)
                await page.locator(".comparison-disclosure").click();
            await range.selectOption({ label: copy.daily });
            await expect(page).toHaveURL(
                `${page0}&start=${live}&end=${updated}`,
            );
            await expect(coverage).toHaveText(copy.dailyCoverage);
            await expect(range.locator("option:checked")).toHaveText(
                copy.daily,
            );
            await expect(
                page
                    .locator(".comparison-range-overview")
                    .getByRole("rowheader", { name: copy.plan, exact: true }),
            ).toBeVisible();

            const heading = page.locator(".comparison-timestamps");
            const opened = page.locator(".comparison-day");
            const open = (date: string) =>
                page
                    .locator(".comparison-date-button")
                    .filter({ has: page.locator(`[datetime="${date}"]`) })
                    .click();
            await open(updated);
            await expect(heading.locator("> .fine")).toHaveText([
                copy.slot,
                copy.update,
            ]);
            await expect(opened.getByText(copy.stations)).toBeVisible();
            await expect(opened.getByText(copy.match)).toBeVisible();
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            expect(await accessibilityViolations(page)).toEqual([]);

            await page.goto(
                `${page0}&start=${live}&end=${updated}&day=${live}`,
            );
            await expect(heading.locator("> .fine")).toHaveText([
                copy.slot.replace("2 ", "1 "),
            ]);
            await expect(
                opened.getByText(copy.stations.split(":")[0]!),
            ).toHaveCount(0);
        });

for (const { kind, first, daily } of [
    { kind: "only estimates", first: "2026-04-04", daily: null },
    { kind: "only daily forecasts", first: live, daily: live },
    {
        kind: "daily forecasts for more than a year",
        first: "2025-02-01",
        daily: "2025-06-01",
    },
])
    test(`a record of ${kind} has no range of its own for daily forecasts`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, "en", "viewer", (query) => ({
            ...record(query),
            first_forecast_date: first,
            first_daily_forecast_date: daily,
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T09:00:00Z"));
        await page.goto(page0);
        const range = page.getByLabel("Date range", { exact: true });
        await expect(range.locator('option[value="whole_record"]')).toHaveCount(
            1,
        );
        await expect(range.locator('option[value="daily_record"]')).toHaveCount(
            0,
        );
    });
