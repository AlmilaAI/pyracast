import type { components } from "../src/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    hourlyComparison,
    methodComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { comparisonEvidence, mockApi } from "./support/workspace";

type Gate = components["schemas"]["MarketChoiceEnum"];

const address = `${plantPath}/production/?view=comparison`;
const day = `&start=${methodDate}&end=${methodDate}`;
const range = "&start=2026-11-10&end=2026-11-11";
const forecasts: Record<Gate, number[]> = {
    sale: [11, 11, 11, 11, 11, 11, 11, 11, 11],
    plan: [10, 10, 10, 10, 10, 10, 10, 10, 10],
    intraday: [8, 8, 8, 9, 9, 6, 6, 6, 6],
};
const words = {
    en: {
        group: "Forecast",
        buttons: {
            sale: "Day-ahead forecast until 12:30 the day before",
            plan: "KGÜP forecast until 15:30 the day before",
            intraday: "Intraday forecast until 1 hour before each hour",
        },
        joint: "Day-ahead and KGÜP forecast until 12:30 the day before",
        names: {
            sale: "Day-ahead forecast",
            plan: "KGÜP forecast",
            intraday: "Intraday forecast",
        },
        plant: "Plant",
        table: ["Hour", "Output"],
        closer: {
            sale: "KGÜP is closer by 13.50 MWh.",
            plan: "KGÜP is closer by 4.50 MWh.",
            intraday: "Intraday forecast is closer by 8.00 MWh.",
        },
        missing: "No intraday forecast",
        download: "Download Excel",
        period: "Date range",
        file: "comparison",
        totals: { sale: "27.00", plan: "18.00", intraday: "10.00" },
        shares: { sale: "37.5%", plan: "25.0%", intraday: "13.9%" },
    },
    tr: {
        group: "Tahmin",
        buttons: {
            sale: "GÖP tahmini önceki gün 12:30'a kadar",
            plan: "KGÜP tahmini önceki gün 15:30'a kadar",
            intraday: "GİP tahmini her saatin 1 saat öncesine kadar",
        },
        joint: "GÖP ve KGÜP tahmini önceki gün 12:30'a kadar",
        names: {
            sale: "GÖP tahmini",
            plan: "KGÜP tahmini",
            intraday: "GİP tahmini",
        },
        plant: "Santral",
        table: ["Saat", "Üretim"],
        closer: {
            sale: "KGÜP 13,50 MWh daha yakın.",
            plan: "KGÜP 4,50 MWh daha yakın.",
            intraday: "GİP tahmini 8,00 MWh daha yakın.",
        },
        missing: "GİP tahmini yok",
        download: "Excel indir",
        period: "Tarih aralığı",
        file: "karsilastirma",
        totals: { sale: "27,00", plan: "18,00", intraday: "10,00" },
        shares: { sale: "%37,5", plan: "%25,0", intraday: "%13,9" },
    },
} as const;

const missed = (energies: readonly number[]) =>
    energies.reduce((sum, energy) => sum + Math.abs(energy - 8), 0);
const share = (energies: readonly number[]) =>
    Math.round((missed(energies) / 72) * 1000) / 1000;

function marketDay(query: URLSearchParams, gates: Gate[]) {
    const asked = (query.get("gate") ?? "plan") as Gate;
    const gate = gates.includes(asked) ? asked : "plan";
    const intraday = gate === "intraday";
    const beside = intraday ? forecasts.plan : Array<number>(9).fill(9.5);
    const lead = missed(beside) - missed(forecasts[gate]);
    const score = {
        forecast_name: gate,
        evidence: {
            ...comparisonEvidence("all"),
            gap_mwh: Math.abs(lead),
        },
        plan_state: "paired" as const,
        compared_intervals: 9,
        forecast_error_total_mwh: missed(forecasts[gate]),
        forecast_error_average_mwh: missed(forecasts[gate]) / 9,
        forecast_error_share: share(forecasts[gate]),
        plan_error_total_mwh: missed(beside),
        plan_error_average_mwh: missed(beside) / 9,
        plan_error_share: share(beside),
        lower_error: intraday ? ("forecast" as const) : ("plan" as const),
    };
    return {
        ...hourlyComparison(),
        ...score,
        gate,
        gates,
        beside: intraday ? ("plan_forecast" as const) : ("plan" as const),
        start_date: methodDate,
        end_date: methodDate,
        requested_days: 1,
        compared_days: 1,
        daylight_intervals: 9,
        days: [
            {
                ...score,
                date: methodDate,
                reason: null,
                forecast_slot_at: null,
                provisional_production: "all" as const,
                score_intervals: 9,
                plan_matches_forecast: null,
                hours: forecasts[gate].map((energy, index) =>
                    comparisonHour(methodDate, index + 8, energy, 8, {
                        planned: beside[index],
                    }),
                ),
            },
        ],
    };
}

for (const language of ["en", "tr"] as const) {
    for (const gates of [
        ["plan", "intraday"],
        ["sale", "plan", "intraday"],
    ] as Gate[][]) {
        const copy = words[language];
        const label = (gate: Gate) =>
            gate === "plan" && !gates.includes("sale")
                ? copy.joint
                : copy.buttons[gate];
        for (const width of [320, 390, 1440])
            test(`the reader picks one of ${gates.length} market decisions in ${language} at ${width} px`, async ({
                page,
            }) => {
                await mockHourlyComparison(page, language, "viewer", (query) =>
                    marketDay(query, gates),
                );
                await page.setViewportSize({ width, height: 844 });
                await page.goto(`${address}${day}&gate=intraday`);
                if (width === 390) {
                    const hour = page.locator(".comparison-hours tbody td");
                    await expect(hour.first()).toBeVisible();
                    const { y } = (await hour.first().boundingBox())!;
                    expect(y + 24).toBeLessThanOrEqual(844);
                }
                await page.goto(address + day);
                const group = page.getByRole("group", {
                    name: copy.group,
                    exact: true,
                });
                const button = (gate: Gate) =>
                    group.getByRole("button", {
                        name: label(gate),
                        exact: true,
                    });
                const fold = page.locator(".comparison-disclosure");
                if (width < 600) {
                    await expect(group).toBeHidden();
                    await fold.click();
                }
                await expect(group.getByRole("button")).toHaveCount(
                    gates.length,
                );
                await expect(button("plan")).toHaveAttribute(
                    "aria-pressed",
                    "true",
                );
                for (const gate of [...gates].reverse()) {
                    await button(gate).click();
                    await expect(button(gate)).toHaveAttribute(
                        "aria-pressed",
                        "true",
                    );
                    await expect(button(gate)).toBeFocused();
                    const rows = page.locator(
                        ".comparison-error-card tbody tr",
                    );
                    await expect(rows.first()).toContainText(copy.names[gate]);
                    await expect(rows.first()).toContainText("Pyracast");
                    await expect(rows.first()).toContainText(copy.totals[gate]);
                    await expect(rows.first()).toContainText(copy.shares[gate]);
                    const beside =
                        gate === "intraday" ? copy.names.plan : "KGÜP";
                    await expect(rows.nth(1)).toContainText(beside);
                    await expect(rows.nth(1)).toContainText(
                        gate === "intraday" ? "Pyracast" : copy.plant,
                    );
                    await expect(
                        page.locator(".comparison-hours thead th"),
                    ).toHaveText([...copy.table, copy.names[gate], beside]);
                    await expect(
                        page.locator(".comparison-verdict"),
                    ).toHaveText(copy.closer[gate]);
                    if (width < 600)
                        await expect(fold).toContainText(
                            ` · ${copy.names[gate]}`,
                        );
                    expect(
                        await page.evaluate(
                            () => document.documentElement.scrollWidth,
                        ),
                    ).toBe(width);
                    if (width === 390)
                        expect(await accessibilityViolations(page)).toEqual([]);
                }
                for (const choice of await group.getByRole("button").all())
                    expect(
                        await choice.evaluate(
                            (node) =>
                                node.scrollWidth <= node.clientWidth &&
                                node.scrollHeight <= node.clientHeight &&
                                node.clientHeight >= 43,
                        ),
                    ).toBe(true);
            });

        test(`the file and another period keep one of ${gates.length} market decisions in ${language}`, async ({
            page,
        }) => {
            const requests = await mockHourlyComparison(
                page,
                language,
                "viewer",
                (query) => marketDay(query, gates),
            );
            const exports: string[] = [];
            await page.route("**/plants/21/performance/export/**", (route) => {
                exports.push(new URL(route.request().url()).search);
                return route.fulfill({
                    contentType:
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    body: "comparison-workbook",
                });
            });
            await page.goto(address + day);
            await page
                .getByRole("button", { name: label("intraday"), exact: true })
                .click();
            await expect(page).toHaveURL(
                new RegExp(`${day}&gate=intraday$`.replaceAll("?", "\\?")),
            );
            await expect(
                page.locator(".comparison-hours thead th").nth(2),
            ).toContainText(copy.names.intraday);
            expect(requests.map(String)).toContain(
                `start_date=${methodDate}&end_date=${methodDate}&gate=intraday`,
            );
            const file = page.waitForEvent("download");
            await page.getByRole("button", { name: copy.download }).click();
            expect((await file).suggestedFilename()).toBe(
                `pyracast-w1-sunfield-energy-p11-east-array-${methodDate}-${methodDate}-${copy.file}-gip.xlsx`,
            );
            expect(exports).toEqual([
                `?start_date=${methodDate}&end_date=${methodDate}&gate=intraday`,
            ]);
            await page
                .getByLabel(copy.period, { exact: true })
                .selectOption("last_week");
            await expect(page).toHaveURL(/&gate=intraday$/);
            await expect
                .poll(() => requests.at(-1)?.get("gate"))
                .toBe("intraday");
        });
    }

    test(`days without the chosen forecast stay in the list in ${language}`, async ({
        page,
    }) => {
        const copy = words[language];
        await mockHourlyComparison(page, language, "viewer", (query) => {
            const answer = marketDay(query, ["plan", "intraday"]);
            const [compared] = answer.days;
            return {
                ...answer,
                start_date: "2026-11-10",
                requested_days: 2,
                days: [
                    {
                        ...compared!,
                        date: "2026-11-10",
                        reason: "forecast_not_available" as const,
                        plan_state: "missing" as const,
                        compared_intervals: 0,
                        score_intervals: 0,
                        hours: [],
                    },
                    compared!,
                ],
            };
        });
        await page.goto(`${address}${range}&gate=intraday`);
        const list = page.locator(".comparison-list-table");
        await expect(list.locator("thead th").nth(1)).toHaveText(
            copy.names.intraday,
        );
        await expect(list.locator("thead th").nth(2)).toHaveText(
            copy.names.plan,
        );
        await expect(list.locator("tbody tr").last()).toContainText(
            copy.missing,
        );
    });
}

test("a plant without market decisions has no choice, and an old time in the address is ignored", async ({
    page,
}) => {
    const requests = await mockHourlyComparison(page, "tr", "viewer");
    await page.goto(`${address}${range}&time=08%3A50`);
    const list = page.locator(".comparison-list-table");
    await expect(list.locator("thead th").nth(1)).toHaveText("Tahmin");
    await expect(page.locator(".market-choice")).toHaveCount(0);
    expect(requests.at(-1)?.toString()).toBe(
        "start_date=2026-11-10&end_date=2026-11-11",
    );
});

test("a choice the days do not offer shows the KGÜP forecast", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", (query) =>
        marketDay(query, ["plan", "intraday"]),
    );
    await page.goto(`${address}${day}&gate=sale`);
    await expect(
        page.getByRole("button", { name: words.en.joint, exact: true }),
    ).toHaveAttribute("aria-pressed", "true");
});

test("invalid drafts stay in the form and a refused address restores the default range", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        requests.push(query);
        if (query.get("start_date") === "2026-08-13")
            return route.fulfill({
                status: 400,
                json: {
                    code: "invalid_request",
                    message: "Check the highlighted values and try again.",
                    fields: {
                        start_date: "Choose a date range of up to one year.",
                    },
                },
            });
        return route.fulfill({ json: methodComparison() });
    });
    await page.goto(address + "&date=2026-11-09" + range);
    const table = page.locator(".comparison-list-table");
    await expect(table).toBeVisible();
    const displayed = await table.textContent();
    const initial = page.url();
    const rangeSelect = page.getByLabel("Date range", { exact: true });
    await expect(rangeSelect).toHaveValue("applied_custom");
    await rangeSelect.selectOption("custom_range");
    const start = page.getByLabel("Start date", { exact: true });
    const show = page.getByRole("button", { name: "Show", exact: true });
    const end = page.getByLabel("End date", { exact: true });
    const longDay = new Intl.DateTimeFormat("en-GB", {
        dateStyle: "long",
        timeZone: "UTC",
    });
    for (const [first, last, field, message] of [
        ["", "2026-11-11", "start", "Enter a start date."],
        ["2026-11-10", "", "end", "Enter an end date."],
        [
            "2026-11-12",
            "2026-11-11",
            "start",
            "Choose yesterday or an earlier date.",
        ],
        [
            "2025-11-11",
            "2026-11-11",
            "end",
            "Choose an end date that keeps the range within one year.",
        ],
        [
            "2026-11-10",
            "2026-11-12",
            "end",
            "Choose yesterday or an earlier date.",
        ],
        [
            "2026-11-10",
            "2026-11-09",
            "end",
            "Choose an end date on or after the start date.",
        ],
    ] as const) {
        const target = field === "start" ? start : end;
        await end.fill(last);
        await start.fill(first);
        await show.click();
        await expect(target).toHaveAttribute("aria-invalid", "true");
        // The refusal is read before the chosen day.
        const typed = field === "start" ? first : last;
        await expect(target).toHaveAccessibleDescription(
            typed ? `${message} ${longDay.format(new Date(typed))}` : message,
        );
        await expect(target).toBeFocused();
        expect(page.url()).toBe(initial);
        expect(await table.textContent()).toBe(displayed);
        expect(requests).toHaveLength(1);
        expect(requests[0]?.has("date")).toBe(false);
    }
    await rangeSelect.selectOption("applied_custom");
    await expect(start).toBeHidden();
    await expect(rangeSelect).toBeFocused();
    await page.goto(
        address + "&date=2026-11-09&start=2026-08-13&end=2026-11-11",
    );
    await expect(page).toHaveURL(/\?date=2026-11-09&view=comparison$/);
    await expect(rangeSelect).toHaveValue("latest_compared_day");
    await rangeSelect.selectOption("custom_range");
    await expect(start).toHaveValue("2026-11-11");
    await expect(table).toBeVisible();
    expect(requests.at(-1)?.toString()).toBe("");
});
