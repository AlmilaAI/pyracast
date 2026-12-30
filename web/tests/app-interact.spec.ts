import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { plantPath } from "./support/forecast-series";
import { activeOutage } from "./support/plant-screens";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed30KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];

const NOW_ISO = "2027-01-05T07:20:00Z"; // 10:20 Europe/Istanbul
const START_ISO = "2027-01-05T07:15:00Z"; // 10:15 Europe/Istanbul -> DBP deadline 11:15
const TARGET_DAY = "2027-01-06";

async function watchCspViolations(page: Page) {
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __cspViolations?: string[] }).__cspViolations =
            list;
        window.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}: ${event.blockedURI}`);
        });
    });
    return () =>
        page.evaluate(
            () =>
                (window as unknown as { __cspViolations?: string[] })
                    .__cspViolations ?? [],
        );
}

async function setupWorkspace(
    page: Page,
    {
        language = "tr",
        role = "admin",
        units = defaultDisplayUnits,
        supportVisit = false,
        viewport = { width: 390, height: 844 },
        clockMode = "fixed",
    }: {
        language?: "tr" | "en";
        role?: "admin" | "viewer";
        units?: typeof defaultDisplayUnits;
        supportVisit?: boolean;
        viewport?: { width: number; height: number };
        clockMode?: "fixed" | "install";
    } = {},
) {
    await page.setViewportSize(viewport);
    if (clockMode === "install") {
        await page.clock.install({ time: new Date(NOW_ISO) });
    } else {
        await page.clock.setFixedTime(new Date(NOW_ISO));
    }
    const account = await mockApi(page);
    account.current = accountWith({
        language_preference: language,
        is_platform_account: supportVisit,
        can_admin: supportVisit,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                ...(supportVisit
                    ? {
                          support: {
                              visit_id: 9,
                              tenant_id: 1,
                              workspace: "Güneş Enerji",
                              editing: true,
                              ends_at: "2099-01-01T00:00:00Z",
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Güneş Enerji", role }),
                tenantRow({ id: 2, name: "Anadolu Portföy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 11,
                    name: "Antalya GES",
                    plant: {
                        ...plant,
                        display_units: units,
                        id: 21,
                        name: "Antalya Güneş 1",
                        market_code: {
                            code: "40W000005013701Q",
                            registered_name: "ANTALYA GES",
                        },
                    },
                },
                {
                    ...region,
                    id: 12,
                    name: "Konya GES",
                    plant: {
                        ...plant,
                        id: 22,
                        name: "Konya Bozkır GES",
                        market_code: {
                            code: "40W000009998887K",
                            registered_name: "KONYA BOZKIR GES",
                        },
                    },
                },
            ]),
        }),
    );
    return account;
}

function comparisonDay(
    kind: "sent" | "morning" | "confirmed" | "published",
    moved: boolean,
    quarter = false,
    date = TARGET_DAY,
) {
    const start = Date.parse(date + "T06:00:00Z");
    const at = (hour: number) => new Date(start + hour * 3600000).toISOString();
    const energy = [1.5, 3.8, 5.2, 6, 6.4, 5.7, 4.2, 2.1, 0.7];
    const steps = quarter ? 4 : 1;
    const intervals = energy.flatMap((value, i) =>
        Array.from({ length: steps }, (_, j) => ({
            start: at(i + j / steps),
            end: at(i + (j + 1) / steps),
            energy_mwh: value / steps,
            mean_power_mw: value,
        })),
    );
    return {
        date,
        timezone: region.timezone,
        freshness: "fresh",
        configuration_id: 31,
        forecast_reasons: [],
        as_of: NOW_ISO,
        issue: {
            slot_at: "2027-01-05T07:00:00Z",
            issued_at: "2027-01-05T07:12:00Z",
        },
        result: {
            complete: true,
            resolution_minutes: 60 / steps,
            intervals,
            energy_mwh: 35.6,
        },
        reference: {
            kind,
            at:
                kind === "morning"
                    ? "2027-01-05T05:52:00Z"
                    : "2027-01-05T06:03:00Z",
            hours: energy.map((v, i) => ({
                start: at(i),
                delta_mwh: moved && i === 5 ? -1.2 : moved && i === 6 ? 1.2 : 0,
                energy_mwh:
                    moved && i === 5 ? v + 1.2 : moved && i === 6 ? v - 1.2 : v,
            })),
        },
        plan_deadlines: {
            sale: "2027-01-05T09:30:00Z",
            plan: "2027-01-05T12:30:00Z",
            day_start:
                date === TARGET_DAY
                    ? "2027-01-05T21:00:00Z"
                    : "2027-01-04T21:00:00Z",
            revision_minutes: 30,
        },
    };
}

test("Forecast counts opposite changes once per hour and compares above expanded quarters", async ({
    page,
}) => {
    await setupWorkspace(page);
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: comparisonDay("sent", true, true) }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(
            /E-postadaki tahmine göre \(09:03\).*2 saat değişti.*14:00'te −1,2/,
        ),
    ).toBeVisible();
    const table = page.locator(".forecast-interval-table");
    await expect(
        table.getByRole("columnheader", { name: /E-posta/ }),
    ).toBeVisible();
    const hour = table
        .getByRole("row")
        .filter({ has: page.getByRole("button", { name: /14:00/ }) })
        .last();
    await expect(hour).toContainText("−1,20");
    await expect(hour.locator("td").last()).toHaveCSS("font-weight", "600");
    await expect(
        table.locator("tbody tr").first().locator("td").last(),
    ).toHaveCSS("font-weight", "400");
    await hour.getByRole("button").click();
    await expect(table.locator(".forecast-quarter-row")).toHaveCount(4);
    expect(
        await table.evaluate(
            (el) =>
                el.parentElement!.scrollWidth - el.parentElement!.clientWidth,
        ),
    ).toBe(0);
});

test("Forecast keeps the two day-ahead deadlines while no forecast is ready", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", clockMode: "install" });
    const day = comparisonDay("morning", false);
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({
            json: {
                ...day,
                freshness: "missing",
                issue: null,
                result: null,
                reference: null,
            },
        }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    const missing = page.getByText("No forecast for this day.");
    await expect(missing).toBeVisible();
    const line = page.locator(".forecast-changes");
    await expect(line).toHaveText("Day-ahead bids, standard close: 12:30");
    await page.clock.fastForward("02:10:00");
    await expect(line).toHaveText(
        "Production plan (KGÜP) market deadline: 15:30",
    );
    await page.clock.fastForward("03:00:00");
    await expect(line).toHaveCount(0);
    await page.clock.fastForward("08:31:00");
    await expect(missing).toBeVisible();
    await expect(line).toHaveCount(0);
});

test("Forecast names the two day-ahead deadlines in Turkish", async ({
    page,
}) => {
    await setupWorkspace(page, { clockMode: "install" });
    const day = comparisonDay("sent", true);
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    const deadline = page.locator(".forecast-changes span");
    await expect(deadline).toHaveText(
        "Gün öncesi teklifleri, standart kapanış: 12:30",
    );
    await page.clock.fastForward("02:50:00");
    await expect(deadline).toHaveText("Piyasaya KGÜP bildirimi: 15:30’a kadar");
});

test("Forecast names the latest KGÜP update for the next visible hour in Turkish", async ({
    page,
}) => {
    await setupWorkspace(page);
    const day = comparisonDay("confirmed", true, false, "2027-01-05");
    day.plan_deadlines.sale = "2027-01-04T09:30:00Z";
    day.plan_deadlines.plan = "2027-01-04T12:30:00Z";
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${day.date}`);
    await expect(
        page.getByText("11:00 için KGÜP güncellemesi: en geç 10:30"),
    ).toBeVisible();
});

test("Forecast keeps a single live deadline through the two closings and midnight", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", clockMode: "install" });
    const data = comparisonDay("morning", false);
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: data }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText("Same as the morning forecast (08:52)"),
    ).toBeVisible();
    await expect(page.getByText(/Day-ahead bid.*12:30/)).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: /Difference/ }),
    ).toHaveCount(0);
    await page.clock.fastForward("02:10:00");
    await expect(page.getByText(/Production plan .*15:30/)).toBeVisible();
    await page.clock.fastForward("03:00:00");
    await expect(page.getByText(/Production plan .*15:30/)).toHaveCount(0);
    await page.clock.fastForward("08:31:00");
    await expect(
        page.getByText(/KGÜP update for 09:00: by 08:30 at the latest/),
    ).toBeVisible();
    await page.clock.fastForward("08:30:00");
    await expect(
        page.getByText(/KGÜP update for 10:00: by 09:30 at the latest/),
    ).toBeVisible();
});

test("Forecast keeps filing closed after a slow response and a later poll", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", clockMode: "install" });
    const day = comparisonDay("morning", false);
    day.as_of = "2027-01-05T12:29:58Z";
    await page.clock.setSystemTime(new Date(day.as_of));
    let first = true;
    await page.route("**/plants/21/forecast/?**", async (route) => {
        if (first) {
            first = false;
            await page.clock.fastForward(5000);
            return route.fulfill({ json: day });
        }
        const next = comparisonDay("morning", true);
        next.as_of = "2027-01-05T12:29:59Z";
        return route.fulfill({ json: next });
    });
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(page.getByText(/Same as the morning forecast/)).toBeVisible();
    const line = page.locator(".forecast-changes");
    expect(await line.innerText()).not.toContain("15:30");
    await page.clock.fastForward(120_000);
    await expect(
        page.getByText(/2 hours changed, most at 14:00/),
    ).toBeVisible();
    expect(await line.innerText()).not.toContain("15:30");
});

test("Forecast closes a revision hour while a slow response is in flight", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", clockMode: "install" });
    const day = comparisonDay("confirmed", true, false, "2027-01-05");
    day.as_of = "2027-01-05T07:29:58Z";
    day.plan_deadlines.sale = "2027-01-04T09:30:00Z";
    day.plan_deadlines.plan = "2027-01-04T12:30:00Z";
    await page.clock.setSystemTime(new Date(day.as_of));
    await page.route("**/plants/21/forecast/?**", async (route) => {
        await page.clock.fastForward(5000);
        await route.fulfill({ json: day });
    });
    await page.goto(`${plantPath}/forecast/?date=${day.date}`);
    await expect(
        page.getByText(/Against your recorded first KGÜP/),
    ).toBeVisible();
    expect(await page.locator(".forecast-changes").innerText()).toMatch(
        /KGÜP update for 12:00: by 11:30 at the latest/,
    );
    const table = page.getByRole("table", { name: "Hourly values" });
    await expect(
        table.getByRole("row").filter({ hasText: "11:00–12:00" }),
    ).toHaveAttribute("data-closed", "true");
});

test("Forecast respects a closed filing deadline when the device is two minutes slow", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });
    await page.clock.setFixedTime(new Date("2027-01-05T12:29:00Z"));
    const day = comparisonDay("confirmed", true);
    day.as_of = "2027-01-05T12:31:00Z";
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(/Against your recorded first KGÜP/),
    ).toBeVisible();
    await expect(page.getByText(/Production plan .*15:30/)).toHaveCount(0);
});

test("Forecast advances the revision cutoff from server time despite a slow device", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", clockMode: "install" });
    const day = comparisonDay("confirmed", true, false, "2027-01-05");
    day.as_of = "2027-01-05T07:30:00Z";
    day.plan_deadlines.sale = "2027-01-04T09:30:00Z";
    day.plan_deadlines.plan = "2027-01-04T12:30:00Z";
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${day.date}`);
    await expect(
        page.getByText(/KGÜP update for 12:00: by 11:30 at the latest/),
    ).toBeVisible();
    const table = page.getByRole("table", { name: "Hourly values" });
    const closed = table.getByRole("row").filter({ hasText: "11:00–12:00" });
    await expect(closed).toHaveAttribute("data-closed", "true");
    await page.clock.fastForward("01:00:00");
    await expect(
        page.getByText(/KGÜP update for 13:00: by 12:30 at the latest/),
    ).toBeVisible();
    await expect(
        table.getByRole("row").filter({ hasText: "12:00–13:00" }),
    ).toHaveAttribute("data-closed", "true");
});

test("Forecast shows the first plan in the same table and leaves past days to Comparison", async ({
    page,
}) => {
    await setupWorkspace(page);
    await page.clock.setFixedTime(new Date("2027-01-05T13:10:00Z"));
    let oldRequests = 0;
    page.on("request", (request) => {
        if (request.url().includes("/market-clock/")) oldRequests++;
    });
    await page.route("**/plants/21/forecast/?**", (route) =>
        new URL(route.request().url()).searchParams.get("date") === TARGET_DAY
            ? route.fulfill({ json: comparisonDay("confirmed", true) })
            : route.fallback(),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(/Kaydedilen ilk KGÜP’e göre.*2 saat farklı/),
    ).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: /İlk KGÜP/ }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Dün", exact: true }).click();
    await expect(
        page.getByRole("link", { name: "Karşılaştırmada aç", exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/Kaydedilen ilk KGÜP’e göre/)).toHaveCount(0);
    expect(oldRequests).toBe(0);
});

for (const [language, kind, moved, expected] of [
    ["tr", "confirmed", true, /Kaydedilen ilk KGÜP’e göre: 2 saat farklı/],
    ["tr", "confirmed", false, /^Kaydedilen ilk KGÜP ile aynı$/],
    ["tr", "published", true, /Yayımlanan ilk KGÜP’e göre: 2 saat farklı/],
    ["tr", "published", false, /^Yayımlanan ilk KGÜP ile aynı$/],
    [
        "en",
        "confirmed",
        true,
        /Against your recorded first KGÜP: 2 hours differ/,
    ],
    ["en", "confirmed", false, /^Same as your recorded first KGÜP$/],
    [
        "en",
        "published",
        true,
        /Against the published first KGÜP: 2 hours differ/,
    ],
    ["en", "published", false, /^Same as the published first KGÜP$/],
] as const) {
    test(`Forecast distinguishes ${kind} first KGÜP (${language}, ${moved ? "changed" : "equal"})`, async ({
        page,
    }) => {
        await setupWorkspace(page, { language });
        await page.clock.setFixedTime(new Date("2027-01-05T13:10:00Z"));
        await page.route("**/plants/21/forecast/?**", (route) =>
            route.fulfill({ json: comparisonDay(kind, moved) }),
        );
        await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
        await expect(page.locator(".forecast-changes strong")).toHaveText(
            expected,
        );
        if (moved) {
            await expect(
                page.getByRole("columnheader", {
                    name: language === "tr" ? /İlk KGÜP/ : /First KGÜP/,
                }),
            ).toBeVisible();
        }
    });
}

test("Forecast keeps a lost daylight hour and a small site's kWh change", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en", units: unlicensed30KwUnits });
    const day = comparisonDay("sent", false);
    const intervals = day.result.intervals.map((row, index) => ({
        ...row,
        energy_mwh: index ? 0.010051 : 0,
        mean_power_mw: index ? 0.010051 : 0,
    }));
    const hours = day.reference.hours.map((row, index) => ({
        ...row,
        delta_mwh: index === 0 ? -0.0042 : index === 4 ? null : 0,
        energy_mwh: index === 0 ? 0.0042 : index === 4 ? null : 0.010051,
    }));
    Object.assign(hours[1]!, { energy_mwh: 0.010049, delta_mwh: 0.000002 });
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({
            json: {
                ...day,
                plan_deadlines: null,
                result: { ...day.result, intervals, energy_mwh: 0.080408 },
                reference: { ...day.reference, hours },
            },
        }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(/2 hours changed, most at 09:00, −4\.2\s*kWh/),
    ).toBeVisible();
    const table = page.getByRole("table", { name: "Hourly values" });
    const small = table.getByRole("row").filter({ hasText: "10:00–11:00" });
    await expect(small.getByRole("cell")).toContainText([
        "10.0",
        "10.1",
        "+0.1",
    ]);
    await expect(small).toHaveAttribute("data-changed", "true");
    await expect(
        table.getByRole("row").filter({ hasText: "13:00–14:00" }),
    ).toContainText("—");
    await expect(page.getByText(/Day-ahead bid/)).toHaveCount(0);
});

test("Forecast does not claim equality when the morning lacks the first daylight hour", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });
    const day = comparisonDay("morning", false);
    Object.assign(day.result.intervals[0]!, {
        energy_mwh: 0,
        mean_power_mw: 0,
    });
    Object.assign(day.reference.hours[0]!, {
        energy_mwh: null,
        delta_mwh: null,
    });
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(page.getByText(/Day-ahead bid.*12:30/)).toBeVisible();
    await expect(page.getByText(/Same as the morning forecast/)).toHaveCount(0);
});

for (const moved of [false, true]) {
    test(`Forecast shows the omitted daylight row when other hours ${moved ? "changed" : "match"}`, async ({
        page,
    }) => {
        await setupWorkspace(page, { language: "en" });
        const day = comparisonDay("morning", moved);
        const intervals = day.result.intervals;
        const daylight = {
            windows: [
                { start: intervals[0]!.start, end: intervals.at(-1)!.end },
            ],
        };
        intervals.pop();
        Object.assign(day.reference.hours.at(-1)!, {
            energy_mwh: null,
            delta_mwh: null,
        });
        await page.route("**/plants/21/forecast/?**", (route) =>
            route.fulfill({
                json: {
                    ...day,
                    result: {
                        ...day.result,
                        intervals,
                        daylight,
                        complete: false,
                        energy_mwh: null,
                    },
                },
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
        await expect(page.getByText(/Day-ahead bid.*12:30/)).toBeVisible();
        await expect(
            page.getByText(/Same as the morning forecast/),
        ).toHaveCount(0);
        if (moved)
            await expect(page.getByText(/2 hours changed/)).toBeVisible();
        const table = page.getByRole("table", { name: "Hourly values" });
        const gap = table.getByRole("row").filter({ hasText: "17:00–18:00" });
        await expect(gap).toContainText("—");
        if (moved) await expect(gap.locator("td").last()).toHaveText("—");
    });
}

for (const quarter of [false, true]) {
    for (const edge of ["first", "last"]) {
        test(`Forecast keeps a shared gap at the ${edge} daylight hour in ${quarter ? 15 : 60} minute mode`, async ({
            page,
        }) => {
            await setupWorkspace(page, { language: "en" });
            const day = comparisonDay("morning", false, quarter);
            const rows = day.result.intervals;
            const daylight = {
                windows: [{ start: rows[0]!.start, end: rows.at(-1)!.end }],
            };
            const count = quarter ? 4 : 1;
            const first = edge === "first";
            for (const row of first ? rows.slice(0, count) : rows.slice(-count))
                Object.assign(row, {
                    energy_mwh: null,
                    mean_power_mw: null,
                    complete: false,
                });
            day.reference.hours.splice(first ? 0 : -1, 1);
            await page.route("**/plants/21/forecast/?**", (route) =>
                route.fulfill({
                    json: {
                        ...day,
                        result: {
                            ...day.result,
                            daylight,
                            complete: false,
                            energy_mwh: null,
                        },
                    },
                }),
            );
            await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
            await expect(page.getByText(/Day-ahead bid.*12:30/)).toBeVisible();
            await expect(
                page.getByText(/Same as the morning forecast/),
            ).toHaveCount(0);
            const table = page.getByRole("table", { name: "Hourly values" });
            await expect(
                table
                    .getByRole("row")
                    .filter({ hasText: first ? "09:00" : "17:00" })
                    .last(),
            ).toContainText("—");
        });
    }

    test(`Forecast keeps a plan mismatch before sunrise in ${quarter ? 15 : 60} minute mode`, async ({
        page,
    }) => {
        await setupWorkspace(page, { language: "en" });
        await page.clock.setFixedTime(new Date("2027-01-05T13:10:00Z"));
        const day = comparisonDay("confirmed", false, quarter);
        const intervals = day.result.intervals;
        const sunrise = intervals[quarter ? 4 : 1]!.start;
        const daylight = {
            windows: [{ start: sunrise, end: intervals.at(-1)!.end }],
        };
        for (const row of intervals) {
            if (row.start < sunrise)
                Object.assign(row, { energy_mwh: 0, mean_power_mw: 0 });
        }
        Object.assign(day.reference.hours[0]!, { delta_mwh: -1.5 });
        await page.route("**/plants/21/forecast/?**", (route) =>
            route.fulfill({
                json: {
                    ...day,
                    result: {
                        ...day.result,
                        intervals,
                        daylight,
                        energy_mwh: 34.1,
                    },
                },
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
        await expect(
            page.getByText(/1 hour differs, most at 09:00, −1.5/),
        ).toBeVisible();
        await expect(
            page.locator(".forecast-interval-table tr[data-changed]"),
        ).toContainText("09:00");
    });
}

function roundingDay(crossesBoundary: boolean) {
    const day = comparisonDay("sent", false);
    const values = crossesBoundary ? [4.0006, 3.9996] : [3.9996];
    for (const [i, value] of values.entries()) {
        const hour = day.result.intervals[i]!;
        hour.energy_mwh = hour.mean_power_mw = value;
        day.reference.hours[i]!.energy_mwh = 4.0004;
        day.reference.hours[i]!.delta_mwh = value === 4.0006 ? 0.0002 : -0.0008;
    }
    day.result.energy_mwh = crossesBoundary ? 38.3002 : 38.0996;
    return day;
}

test("Forecast reports equality when both hourly values round to 4.000", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: roundingDay(false) }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(page.getByText(/Same as the emailed forecast/)).toBeVisible();
    await expect(
        page.getByRole("columnheader", { name: /Difference/ }),
    ).toHaveCount(0);
});

test("Forecast subtracts displayed hourly values across a rounding boundary", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: roundingDay(true) }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(/1 hour changed, most at 09:00, \+0\.001\s*MWh/),
    ).toBeVisible();
    const table = page.getByRole("table", { name: "Hourly values" });
    const row = (time: string) =>
        table.getByRole("row").filter({ hasText: time }).getByRole("cell");
    await expect(row("09:00–10:00")).toContainText([
        "4.000",
        "4.001",
        "+0.001",
    ]);
    await expect(row("10:00–11:00")).toContainText(["4.000", "4.000"]);
    await expect(row("10:00–11:00").last()).toHaveText("0.000");
});

for (const [previous, current, difference, highlights] of [
    [1.00049, 1.09951, "+0.100", 1],
    [1.00051, 1.09953, "+0.099", 2],
] as const) {
    test(`Forecast uses the displayed ${difference} MWh move for lot emphasis`, async ({
        page,
    }) => {
        await setupWorkspace(page, { language: "en" });
        const day = comparisonDay("sent", false);
        Object.assign(day.result.intervals[0]!, {
            energy_mwh: current,
            mean_power_mw: current,
        });
        day.result.energy_mwh = 34.1 + current;
        Object.assign(day.reference.hours[0]!, {
            energy_mwh: previous,
            delta_mwh: 0.09902,
        });
        Object.assign(day.reference.hours[1]!, {
            energy_mwh: 3.755,
            delta_mwh: 0.045,
        });
        await page.route("**/plants/21/forecast/?**", (route) =>
            route.fulfill({ json: day }),
        );
        await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
        await expect(
            page.getByText(/2 hours changed, most at 09:00/),
        ).toBeVisible();
        const table = page.getByRole("table", { name: "Hourly values" });
        const largest = table
            .getByRole("row")
            .filter({ hasText: "09:00–10:00" });
        await expect(largest).toContainText(difference);
        await expect(largest).toHaveAttribute("data-changed", "true");
        await expect(table.locator("tr[data-changed]")).toHaveCount(highlights);
    });
}

test("Forecast counts all moves but highlights only the two lot-sized changes", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });
    const day = comparisonDay("morning", true);
    day.reference.hours[0]!.energy_mwh = 1.45;
    day.reference.hours[0]!.delta_mwh = 0.05;
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: day }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByText(/3 hours changed, most at 14:00/),
    ).toBeVisible();
    const table = page.getByRole("table", { name: "Hourly values" });
    await expect(
        table.getByRole("row").filter({ hasText: "09:00–10:00" }),
    ).toContainText("+0.050");
    const highlighted = table.locator("tr[data-changed]");
    await expect(highlighted).toHaveCount(2);
    await expect(highlighted).toContainText(["14:00–15:00", "15:00–16:00"]);
    expect(
        await accessibilityViolations(page, ".forecast-interval-table"),
    ).toEqual([]);
});

test("RELAY1 sheet lets viewer confirm Gördüm, keeps button mounted with aria-busy during POST, formats non-negative loss magnitude, and restores focus", async ({
    page,
}) => {
    const getCsp = await watchCspViolations(page);
    await page.addInitScript(() => {
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
                readText: () => Promise.resolve(copied),
            },
        });
    });

    // Viewer member MUST be able to confirm Gördüm (backend permission is PERSONAL).
    await setupWorkspace(page, { language: "tr", role: "viewer" });

    const outageRow: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 77,
        revision: 2,
        kind: "inverter",
        effect: "stations_out",
        stations_out: [1, 2],
        title: "Köşk 1-2 açtı",
        notes: "Saha ekibi yolda",
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        dbp_notice: {
            certainty: "required",
            filer: "plant",
            facility: "ANTALYA GES",
            eic: "40W000005013701Q",
            uevcb: "40W000005013702O",
            planned: false,
            overlaps: false,
            rows: [
                {
                    starts_at: START_ISO,
                    ends_at: null,
                    available_mw: 10,
                    unavailable_mw: 30,
                },
            ],
        },
    };

    let acknowledged: Schemas["IncidentAcknowledgementOutput"] | null = null;
    let postedRevision: number | null = null;
    let releaseAck!: () => void;
    const ackGate = new Promise<void>((resolve) => {
        releaseAck = resolve;
    });

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([outageRow]),
                can_propose: true,
                proposal_unavailable_reason: null,
            }),
        }),
    );

    await page.route(
        "**/api/**/plants/*/outages/77/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged(
                        acknowledged
                            ? [
                                  {
                                      ...acknowledged,
                                      kind: outageRow.kind,
                                      title: outageRow.title,
                                      notes: outageRow.notes,
                                      effect: outageRow.effect,
                                      starts_at: outageRow.starts_at,
                                      ends_at: outageRow.ends_at,
                                      planned: outageRow.planned,
                                      stations_out: outageRow.stations_out,
                                      available_dc_mw:
                                          outageRow.available_dc_mw,
                                      grid_limit_mw: outageRow.grid_limit_mw,
                                  },
                              ]
                            : [],
                    ),
                    incident_id: 77,
                    revision: outageRow.revision,
                    acknowledgement_status: acknowledged
                        ? "acknowledged"
                        : "pending",
                    acknowledgement_status_label: acknowledged
                        ? "Seen"
                        : "Not seen yet",
                },
            }),
    );

    await page.route(
        "**/api/**/plants/*/outages/77/acknowledge/",
        async (route) => {
            const body = route.request().postDataJSON() as {
                expected_revision: number;
            };
            postedRevision = body.expected_revision;
            await ackGate;
            // Real DB constraint requires estimated_impact_mwh >= 0 (non-negative loss magnitude).
            acknowledged = {
                incident_id: 77,
                revision_acknowledged: 2,
                acknowledged_at: "2027-01-05T07:24:00Z", // 10:24 Istanbul
                acknowledged_by: { name: "A. Yılmaz" },
                estimated_impact_mwh: 6.8,
            };
            await route.fulfill({ json: acknowledged });
        },
    );

    await page.goto(`${plantPath}/outages/`);
    const trigger = page.locator(
        'button[data-opens="receipt"][data-outage="77"]',
    );
    await expect(trigger).toBeVisible();

    // Open -> verify native <dialog> + 48x48 close button -> Escape restores focus.
    await trigger.click();
    const sheet = page.locator('dialog[data-outage-receipt-sheet="77"]');
    await expect(sheet).toBeVisible();

    const closeBtn = sheet.getByRole("button", { name: "Kapat" });
    const closeSize = await closeBtn.evaluate((el) => ({
        w: (el as HTMLElement).offsetWidth,
        h: (el as HTMLElement).offsetHeight,
    }));
    expect(closeSize.w).toBeGreaterThanOrEqual(48);
    expect(closeSize.h).toBeGreaterThanOrEqual(48);

    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "— (Henüz hesaplanmadı)",
    );
    await expect(sheet.locator("[data-dbp-deadline]")).toHaveText(
        "En geç 11:15",
    );

    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
    await expect(trigger).toBeFocused();

    // Re-open -> click Gördüm -> verify button stays mounted with aria-busy="true" and sharing disabled while sending.
    await trigger.click();
    await expect(sheet).toBeVisible();

    const ackButton = sheet.getByRole("button", {
        name: "Gördüm",
        exact: true,
    });
    expect(
        await ackButton.evaluate((el) => (el as HTMLElement).offsetHeight),
    ).toBeGreaterThanOrEqual(48);
    await ackButton.click();

    const sendingButton = sheet.getByRole("button", {
        name: "Kaydediliyor…",
        exact: true,
    });
    await expect(sendingButton).toBeVisible();
    await expect(sendingButton).toHaveAttribute("aria-busy", "true");
    await expect(sendingButton).toBeDisabled();
    await expect(
        sheet.getByRole("button", { name: "WhatsApp metnini kopyala" }),
    ).toBeDisabled();

    releaseAck();

    expect(postedRevision).toBe(2);
    const ackBanner = sheet.locator('[data-ack-status="acknowledged"]');
    await expect(ackBanner).toBeVisible();
    await expect(ackBanner).toContainText("A. Yılmaz");
    await expect(ackBanner).toContainText("10:24");
    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "−6,80 MWh",
    );
    await expect(sheet).toContainText(
        "Gördüm demek KGÜP'ü veya DBP bildirimini göndermez.",
    );

    await sheet
        .getByRole("button", { name: "WhatsApp metnini kopyala" })
        .click();
    await expect(
        sheet.getByRole("button", { name: "Kopyalandı" }),
    ).toBeVisible();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    expect(copied).toContain("Köşk 1-2 açtı");
    expect(copied).toContain("En geç 11:15");
    expect(copied).toContain("−6,80 MWh");
    expect(copied).toContain("A. Yılmaz");

    // Download Canvas2D PNG summary card and verify suggested filename.
    const downloadPromise = page.waitForEvent("download");
    await sheet.getByRole("button", { name: "Özet PNG" }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/\.png$/);

    // Verify PNG card export failure surfaces an alert cleanly.
    await page.evaluate(() => {
        HTMLCanvasElement.prototype.toBlob = (cb) => cb(null);
    });
    await sheet.getByRole("button", { name: "Özet PNG" }).click();
    await expect(
        sheet.getByText("Özet PNG hazırlanamadı.", { exact: true }),
    ).toBeVisible();

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await getCsp()).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);

    await sheet.getByRole("button", { name: "Kapat" }).click();
    await expect(sheet).toBeHidden();
    await expect(trigger).toBeFocused();
});

test("RELAY1 prevents old revision impact/receipt leak, handles 400 incident_closed, 409 refresh, and uncertain POST honestly", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });

    let currentRevision = 3;
    const makeRow = (rev: number): Schemas["IncidentListOutput"] => ({
        ...activeOutage,
        id: 88,
        revision: rev,
        title: `Feeder trip v${rev}`,
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    });

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([makeRow(currentRevision)]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );

    // Realistic stale history: revision 2 was seen with 4.0 MWh impact, current revision is 3.
    await page.route(
        "**/api/**/plants/*/outages/88/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged([
                        {
                            incident_id: 88,
                            revision_acknowledged: 2,
                            acknowledged_at: "2027-01-05T07:10:00Z",
                            acknowledged_by: { name: "B. Kaya" },
                            estimated_impact_mwh: 4.0,
                            kind: activeOutage.kind,
                            title: "Feeder trip v2",
                            notes: "",
                            effect: activeOutage.effect,
                            starts_at: START_ISO,
                            ends_at: null,
                            planned: false,
                            stations_out: [],
                            available_dc_mw: null,
                            grid_limit_mw: null,
                        },
                    ]),
                    incident_id: 88,
                    revision: currentRevision,
                    acknowledgement_status: "stale",
                    acknowledgement_status_label: "Changed since seen",
                },
            }),
    );

    let mode: "409" | "400_closed" | "abort" = "409";
    await page.route("**/api/**/plants/*/outages/88/acknowledge/", (route) => {
        if (mode === "409") {
            currentRevision = 4;
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "incident_revision_changed",
                    "Outage changed since you opened it.",
                ),
            });
        }
        if (mode === "400_closed") {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "incident_closed",
                    "Closed outages cannot be acknowledged.",
                ),
            });
        }
        return route.abort("failed");
    });

    await page.goto(`${plantPath}/outages/`);
    await page
        .locator('button[data-opens="receipt"][data-outage="88"]')
        .click();

    const sheet = page.locator('dialog[data-outage-receipt-sheet="88"]');
    await expect(sheet.locator('[data-ack-status="stale"]')).toBeVisible();
    // Crucial: old v2 impact (4.0 MWh) MUST NOT leak onto current v3 impact snapshot!
    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "— (Not yet calculated)",
    );

    // 1) 409 conflict disables Seen and blocks sharing until refreshed; refresh updates to v4.
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.warning")).toContainText(
        "Outage changed since you opened it.",
    );
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toBeDisabled();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeDisabled();

    await sheet.getByRole("button", { name: "Refresh list" }).click();
    await expect(sheet).toContainText("v4");
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toBeEnabled();

    // 2) Uncertain network failure after POST aborts blocks sharing until refreshed.
    let failHistoryAfterAbort = true;
    await page.route(
        "**/api/**/plants/*/outages/88/acknowledgements/**",
        (route) => {
            if (failHistoryAfterAbort) {
                return route.abort("failed");
            }
            return route.fulfill({
                json: {
                    ...paged([]),
                    incident_id: 88,
                    revision: currentRevision,
                    acknowledgement_status: "pending",
                    acknowledgement_status_label: "Not seen yet",
                },
            });
        },
    );
    mode = "abort";
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.warning")).toBeVisible();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeDisabled();

    failHistoryAfterAbort = false;
    await sheet.getByRole("button", { name: "Refresh list" }).click();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeEnabled();

    // 3) HTTP 400 incident_closed hides Seen button and renders closed state (not stale prompt).
    mode = "400_closed";
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.error")).toContainText(
        "Closed outages cannot be acknowledged.",
    );
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toHaveCount(0);
    await expect(sheet.locator('[data-ack-status="closed"]')).toBeVisible();
});

test("RELAY1 hides Gördüm during support visit even with editing enabled, and formats genuine 0 MWh impact distinctly from null", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        supportVisit: true,
    });

    const outageRow: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 91,
        revision: 1,
        title: "Gece açması",
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    };

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([outageRow]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );

    await page.route(
        "**/api/**/plants/*/outages/91/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged([
                        {
                            incident_id: 91,
                            revision_acknowledged: 1,
                            acknowledged_at: "2027-01-05T07:22:00Z",
                            acknowledged_by: { name: "E. Demir" },
                            estimated_impact_mwh: 0,
                            kind: outageRow.kind,
                            title: outageRow.title,
                            notes: "",
                            effect: outageRow.effect,
                            starts_at: START_ISO,
                            ends_at: null,
                            planned: false,
                            stations_out: [],
                            available_dc_mw: null,
                            grid_limit_mw: null,
                        },
                    ]),
                    incident_id: 91,
                    revision: 1,
                    acknowledgement_status: "acknowledged",
                    acknowledgement_status_label: "Seen",
                },
            }),
    );

    await page.goto(`${plantPath}/outages/`);
    await page
        .locator('button[data-opens="receipt"][data-outage="91"]')
        .click();

    const sheet = page.locator('dialog[data-outage-receipt-sheet="91"]');
    await expect(sheet).toBeVisible();
    await expect(
        sheet.locator('[data-ack-status="acknowledged"]'),
    ).toContainText("E. Demir");
    // Genuine zero impact renders 0,00 MWh (never —).
    await expect(sheet.locator("[data-impact-snapshot]")).toHaveText(
        "0,00 MWh",
    );
    // Support visit is not a personal member -> no Gördüm button.
    await expect(
        sheet.getByRole("button", { name: "Gördüm", exact: true }),
    ).toHaveCount(0);
});

test("Cmd+K quick switcher keeps selection stable when sites load late, scrolls active option into view, styles /app/account/, and passes axe while open", async ({
    page,
}) => {
    const getCsp = await watchCspViolations(page);
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 390, height: 844 },
    });

    // Delay sites response on inbox screen to verify ID-pinned selection does not jump.
    let releaseSites!: () => void;
    const sitesGate = new Promise<void>((resolve) => {
        releaseSites = resolve;
    });
    await page.route("**/api/tenants/1/sites/", async (route) => {
        await sitesGate;
        await route.fulfill({
            json: paged(
                Array.from({ length: 12 }, (_, idx) => ({
                    ...region,
                    id: 100 + idx,
                    name: `Santral ${idx + 1}`,
                    plant: {
                        ...plant,
                        id: 200 + idx,
                        name:
                            idx === 1
                                ? "Konya Bozkır GES"
                                : `Güneş Santral ${idx + 1}`,
                        market_code: {
                            code:
                                idx === 1
                                    ? "40W000009998887K"
                                    : `40W0000000000${idx}Q`,
                            registered_name: `SANTRAL ${idx + 1}`,
                        },
                    },
                })),
            ),
        });
    });

    await page.goto("/app/w/1/inbox/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Değişiklik talepleri" }),
    ).toBeVisible();
    await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
    await page.keyboard.press("Control+k");
    const switcher = page.locator("dialog[data-quick-switcher]");
    await expect(switcher).toBeVisible();

    // Select "Değişiklik talepleri" (page-inbox) before sites finish loading.
    const inboxOption = switcher.getByRole("option", {
        name: "Değişiklik talepleri",
    });
    await expect(inboxOption).toBeVisible();
    await page.keyboard.press("ArrowDown");
    await expect(inboxOption).toHaveAttribute("aria-selected", "true");

    // Sites arrive -> selection MUST remain on "Değişiklik talepleri", NOT jump to a plant!
    releaseSites();
    await expect(
        switcher.getByRole("option", { name: /Konya Bozkır GES/ }),
    ).toBeVisible();
    await expect(inboxOption).toHaveAttribute("aria-selected", "true");

    // Options have tabIndex=-1 and End/ArrowUp/Home keys navigate and scroll inside listbox viewport.
    const options = switcher.getByRole("option");
    expect(await options.first().getAttribute("tabindex")).toBe("-1");
    await page.keyboard.press("End");
    const lastOption = options.last();
    await expect(lastOption).toHaveAttribute("aria-selected", "true");
    const visibleInListbox = await switcher.locator(".pyra-cmd-list").evaluate(
        (list, lastId) => {
            const opt = document.getElementById(lastId!);
            if (!opt) return false;
            const lr = list.getBoundingClientRect();
            const or = opt.getBoundingClientRect();
            return or.top >= lr.top - 1 && or.bottom <= lr.bottom + 1;
        },
        await lastOption.getAttribute("id"),
    );
    expect(visibleInListbox).toBe(true);
    await page.keyboard.press("ArrowUp");
    await expect(options.nth((await options.count()) - 2)).toHaveAttribute(
        "aria-selected",
        "true",
    );
    await page.keyboard.press("Home");
    await expect(options.first()).toHaveAttribute("aria-selected", "true");

    // Run axe WHILE dialog is open!
    expect(await accessibilityViolations(page)).toEqual([]);

    // Non-matching query renders empty state cleanly, then Turkish folding & EIC search navigates with Enter.
    const input = switcher.getByRole("combobox");
    await input.fill("eslesmeyen-santral");
    await expect(switcher.locator(".pyra-cmd-empty")).toBeVisible();
    await input.fill("bozkir");
    await expect(options).toHaveCount(1);
    await expect(options.first()).toContainText("40W000009998887K");
    await page.keyboard.press("Enter");
    await expect(switcher).toBeHidden();
    await expect(page).toHaveURL(/\/app\/w\/1\/plants\/101\/forecast\//);

    // Verify /app/account/ loads Quick Switcher styles, trigger button opens & closes cleanly, and pointer select navigates.
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Hesap" }),
    ).toBeVisible();
    const triggerBtn = page.locator(".pyra-cmd-trigger");
    await triggerBtn.click();
    await expect(switcher).toBeVisible();
    const optDisplay = await switcher
        .getByRole("option")
        .first()
        .evaluate((el) => getComputedStyle(el).display);
    expect(optDisplay).toBe("flex");
    await switcher.getByRole("button", { name: "Kapat" }).click();
    await expect(switcher).toBeHidden();
    await expect(triggerBtn).toBeFocused();
    await triggerBtn.click();
    await expect(switcher).toBeVisible();
    const workspaceOption = switcher.getByRole("option", {
        name: /Anadolu Portföy/,
    });
    await workspaceOption.hover();
    await workspaceOption.click();
    await expect(switcher).toBeHidden();
    await expect(page).toHaveURL(/\/app\/w\/2\//);
    expect(await getCsp()).toEqual([]);
});

test("reduced motion disables dialog motion", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await setupWorkspace(page, { language: "tr" });

    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await expect(
        page.getByRole("button", { name: "Dün", exact: true }),
    ).toBeVisible();

    // Also verify reduced-motion disables dialog and backdrop transitions and transform.
    await page.keyboard.press("Control+k");
    const switcher = page.locator("dialog[data-quick-switcher]");
    await expect(switcher).toBeVisible();
    const motion = await switcher.evaluate((el) => {
        const s = getComputedStyle(el);
        const backdrop = getComputedStyle(el, "::backdrop");
        return {
            duration: s.transitionDuration,
            transform: s.transform,
            backdropDuration: backdrop.transitionDuration,
        };
    });
    expect(motion.duration).toBe("0s");
    expect(motion.transform).toBe("none");
    expect(motion.backdropDuration).toBe("0s");
});

test("Ctrl+K indexes Comparison and eligible Error cost for active plant while respecting #539 rules and excluding Reminders/Sales", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 1280, height: 844 },
    });

    const trLicensed = {
        ...region,
        id: 11,
        name: "Antalya GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 21,
            name: "Antalya Güneş 1",
            regime: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: "2025-01-01",
                        state: "current" as const,
                        licence_kind: "licensed" as const,
                        seller: "self" as const,
                        feeds_consumer_at_connection_point: false,
                        field_sources: {},
                    },
                ],
            },
        },
    };
    const trUnlicensed = {
        ...region,
        id: 12,
        name: "Konya Lisanssız GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 22,
            name: "Konya Lisanssız GES",
            regime: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: "2025-01-01",
                        state: "current" as const,
                        licence_kind: "unlicensed" as const,
                        seller: "incumbent_supplier" as const,
                        feeds_consumer_at_connection_point: true,
                        field_sources: {},
                    },
                ],
            },
        },
    };
    const trStorage = {
        ...region,
        id: 13,
        name: "İzmir Depolamalı GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 23,
            name: "İzmir Depolamalı GES",
            capacity: {
                ...plant.capacity,
                rows: [
                    {
                        ...plant.capacity.rows[0]!,
                        storage: { present: true },
                    },
                ],
            },
        },
    };
    const deLicensed = {
        ...region,
        id: 14,
        name: "Bavaria Solar",
        timezone: "Europe/Berlin",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 24,
            name: "Bavaria Solar",
        },
    };
    const pendingNew = {
        ...region,
        id: 15,
        name: "Onay Bekleyen GES",
        timezone: "Europe/Istanbul",
        status: "pending" as const,
        plant: {
            ...plant,
            id: 25,
            name: "Onay Bekleyen GES",
            current_configuration: null,
        },
    };

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                trLicensed,
                trUnlicensed,
                trStorage,
                deLicensed,
                pendingNew,
            ]),
        }),
    );
    await page.route("**/api/**/error-cost/**", (route) =>
        route.fulfill({
            status: 200,
            json: {
                tenant_id: 1,
                workspace_name: "Güneş Enerji",
                region_id: 11,
                plant_id: 21,
                timezone: "Europe/Istanbul",
                month: "2027-01",
                start_date: "2027-01-01",
                end_date: "2027-01-05",
                month_end: "2027-01-31",
                is_partial_month: true,
                evaluated_at: NOW_ISO,
                display_units: defaultDisplayUnits,
                quarter_hour_unsupported: false,
                rates_missing_all: true,
                plan_mode: "none",
                production_basis: "none",
                compared_hours: 0,
                outage_hours: 0,
                no_forecast_hours: 0,
                not_calculated_hours: 0,
                not_calculated_by_reason: {},
                compared_plan: null,
                compared_forecast: null,
                compared_difference: null,
                no_forecast_plan: null,
                market_rules: null,
                days: [],
            },
        }),
    );

    const openSwitcher = async () => {
        await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
        await page.keyboard.press("Control+k");
        const switcher = page.locator("dialog[data-quick-switcher]");
        await expect(switcher).toBeVisible();
        return switcher;
    };

    // 1) Approved TR licensed non-storage plant -> both Comparison and Error cost indexed; no Reminders/Sales.
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Antalya Güneş 1" }),
    ).toBeVisible();
    let switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Tahmin e-postası" }),
    ).toHaveCount(0);
    await expect(
        switcher.getByRole("option", { name: "Lisans ve satış" }),
    ).toHaveCount(0);

    // Selecting Karşılaştırma via diacritic-free query navigates straight to ?view=comparison.
    await switcher.getByRole("combobox").fill("karsilastirma");
    await expect(switcher.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(
        /\/app\/w\/1\/plants\/11\/production\/\?view=comparison$/,
    );

    // Selecting Hata maliyeti navigates straight to ?view=error-cost.
    switcher = await openSwitcher();
    await switcher.getByRole("combobox").fill("hata maliyeti");
    await expect(switcher.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(
        /\/app\/w\/1\/plants\/11\/production\/\?view=error-cost$/,
    );

    // 2) Unlicensed TR plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/12/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Konya Lisanssız GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 3) Storage TR plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/13/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "İzmir Depolamalı GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 4) Non-TR licensed plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/14/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Bavaria Solar" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 5) Pending never-approved plant -> neither Comparison nor Error cost indexed.
    await page.goto("/app/w/1/plants/15/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Onay Bekleyen GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toHaveCount(0);
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");
});

test("Ctrl+K merges active plant latest revision after regime save even when /sites/ refresh fails", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 1280, height: 844 },
    });

    const baseRegimeRow = {
        entry: 1,
        first_day: "2025-01-01",
        state: "current" as const,
        licence_power_mwe: null,
        connection_power_mw: null,
        seller_other: null,
        scheme: null,
        scheme_ends_on: null,
        purchase_start: null,
        grid_level: null,
        field_sources: {},
        warnings: [] as const,
    };

    const trLicensed = {
        ...region,
        id: 11,
        name: "Antalya GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 21,
            name: "Antalya Güneş 1",
            regime: {
                revision: 1,
                rows: [
                    {
                        ...baseRegimeRow,
                        licence_kind: "licensed" as const,
                        seller: "self" as const,
                        feeds_consumer_at_connection_point: false,
                    },
                ],
            },
        },
    };

    let failSitesRefresh = false;
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (failSitesRefresh) {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Liste yenilenemedi."),
            });
        }
        return route.fulfill({ json: paged([trLicensed]) });
    });
    await page.route("**/plants/21/regime/", (route) =>
        route.fulfill({
            json: {
                ...trLicensed.plant,
                regime: {
                    revision: 2,
                    rows: [
                        {
                            ...baseRegimeRow,
                            licence_kind: "unlicensed",
                            seller: "incumbent_supplier",
                            feeds_consumer_at_connection_point: true,
                        },
                    ],
                },
            },
        }),
    );

    const openSwitcher = async () => {
        await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
        await page.keyboard.press("Control+k");
        const switcher = page.locator("dialog[data-quick-switcher]");
        await expect(switcher).toBeVisible();
        return switcher;
    };

    await page.goto("/app/w/1/plants/11/settings/?view=sales");
    await expect(
        page.getByRole("heading", { level: 1, name: "Antalya Güneş 1" }),
    ).toBeVisible();
    let switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toBeVisible();
    await page.keyboard.press("Escape");

    failSitesRefresh = true;
    await page
        .getByRole("button", { name: "Bu kaydı düzelt", exact: true })
        .click();
    await page.getByRole("radio", { name: "Lisanssız", exact: true }).check();
    await page
        .getByRole("button", {
            name: "Lisans ve satış bilgilerini kaydet",
            exact: true,
        })
        .click();
    await expect(page.locator(".notice.error[role='alert']")).toContainText(
        "Liste yenilenemedi.",
    );

    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");
});
