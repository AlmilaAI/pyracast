import { accessibilityViolations } from "./support/accessibility";
import { plantPath } from "./support/forecast-series";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const TOMORROW = "2026-12-22";
const unread = {
    ...plant,
    market_code: null,
    readings_unavailable: true,
    parameters: { ...plant.parameters, forecast_reasons: [] },
};
const missing = {
    date: TOMORROW,
    timezone: region.timezone,
    freshness: "missing",
    unavailable_reason: "forecast_unavailable",
    result: null,
    retrospective: null,
    forecast_reasons: [],
    readings_unavailable: true,
};
const issued = {
    ...missing,
    freshness: "fresh",
    unavailable_reason: null,
    issue: {
        slot_at: "2026-12-21T05:40:00Z",
        issued_at: "2026-12-21T05:45:00Z",
    },
    result: {
        complete: true,
        energy_mwh: 4.2,
        resolution_minutes: 60,
        intervals: [8, 9].map((hour) => ({
            start: `${TOMORROW}T0${hour}:00:00Z`,
            end: `${TOMORROW}T${String(hour + 1).padStart(2, "0")}:00:00Z`,
            mean_power_mw: 2.1,
            energy_mwh: 2.1,
        })),
    },
};

async function phone(
    page: Page,
    language: "en" | "tr",
    { pending = false }: { pending?: boolean } = {},
) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.install({ time: new Date("2026-12-21T09:00:00Z") });
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    status: pending ? "pending" : "approved",
                    plant: {
                        ...unread,
                        current_configuration: pending
                            ? null
                            : unread.current_configuration,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
}

async function fitsThePhone(page: Page) {
    expect(await accessibilityViolations(page, "main")).toEqual([]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
        ),
    ).toBe(true);
}

for (const [language, line, download] of [
    [
        "en",
        "Production readings cannot be read right now. The forecast stands; this page refreshes itself.",
        "Download Excel",
    ],
    [
        "tr",
        "Üretim ölçümleri şu an okunamıyor. Tahmin geçerli; bu sayfa kendini yeniler.",
        "Excel indir",
    ],
] as const)
    test(`the forecast shows in ${language} without readings and tells their return by itself`, async ({
        page,
    }) => {
        await phone(page, language);
        let readings = false;
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: { ...issued, readings_unavailable: !readings },
            }),
        );
        await page.route("**/plants/21/forecast/export/**", (route) =>
            route.fulfill({
                status: 200,
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: "forecast-workbook",
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=${TOMORROW}`);

        const notice = page.getByText(line, { exact: true });
        await expect(notice).toBeVisible();
        const total = page.locator(".day-total").first();
        await expect(total).toContainText("4");
        const shown = await total.textContent();
        const file = page.waitForEvent("download");
        await page.getByRole("button", { name: download }).click();
        expect((await file).suggestedFilename()).toContain(TOMORROW);
        await fitsThePhone(page);

        readings = true;
        await page.clock.runFor(120_000);
        await expect(notice).toHaveCount(0);
        await expect(total).toHaveText(shown!);
    });

test("a day without a forecast says that the reason cannot be read", async ({
    page,
}) => {
    await phone(page, "en");
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({ json: missing }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TOMORROW}`);
    await expect(page.getByText("No forecast for this day.")).toBeVisible();
    await expect(
        page.getByText(
            "Why there is no forecast yet cannot be read right now. This page refreshes itself.",
        ),
    ).toBeVisible();
    await fitsThePhone(page);
});

test("a plant awaiting approval says that its reasons cannot be read", async ({
    page,
}) => {
    await phone(page, "tr", { pending: true });
    await page.goto(`${plantPath}/forecast/`);
    await expect(
        page.getByText("Pyracast bilgilerinizi inceliyor"),
    ).toBeVisible();
    await expect(
        page.getByText(
            "Tahminin neden hazır olmadığı şu an okunamıyor. Bu sayfa kendini yeniler.",
        ),
    ).toBeVisible();
    await fitsThePhone(page);
});

test("the production of a plant awaiting approval is unread, not closed", async ({
    page,
}) => {
    await phone(page, "en", { pending: true });
    await page.goto(`${plantPath}/production/`);
    await expect(
        page.getByText(
            "Production cannot be read right now. This page refreshes itself.",
        ),
    ).toBeVisible();
    await fitsThePhone(page);
});

test("a market code that cannot be read is not shown as missing", async ({
    page,
}) => {
    await phone(page, "en");
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await page.goto(`${plantPath}/settings/`);
    await page.getByRole("button", { name: "Technical details" }).click();
    const code = page.locator("dl div").filter({
        has: page.locator("dt").filter({ hasText: /^EIC code$/ }),
    });
    await expect(code.locator("dd")).toHaveText("Cannot be read right now");
});
