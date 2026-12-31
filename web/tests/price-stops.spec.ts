import type { components } from "../src/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { publishedForecast } from "./support/forecast-series";
import {
    activeOutage,
    now,
    openPlant,
    signIn,
    type Outage,
} from "./support/plant-screens";
import { expect, test, type Page } from "./support/test";
import { answer, paged } from "./support/workspace";

// Another zone than the plant's: every time shown and saved is the plant's.
test.use({ timezoneId: "America/New_York" });

test.beforeEach(({ page }) => page.clock.setFixedTime(now));

const stop = (
    id: number,
    day: string,
    [first, last]: [number, number],
    [lowest_price, highest_price]: [number, number],
    learned_limit: number | null = null,
): Outage => ({
    ...activeOutage,
    id,
    kind: "price",
    title: "",
    status: Date.parse(day) > now.getTime() ? "planned" : "resolved",
    planned: true,
    starts_at: `${day}T${String(first).padStart(2, "0")}:00:00+03:00`,
    ends_at: `${day}T${String(last).padStart(2, "0")}:00:00+03:00`,
    acknowledgement_status: "pending",
    price_call: { lowest_price, highest_price, learned_limit },
});

const stops = [
    stop(72, "2026-11-11", [13, 18], [0, 139.99], 350),
    stop(71, "2026-11-11", [9, 12], [0, 0]),
    stop(70, "2026-11-08", [11, 12], [20, 20]),
];

type PriceStops = NonNullable<
    components["schemas"]["IncidentPage"]["price_stops"]
>;
const idle: PriceStops["runs"] = {
    grid_fee: 223.43,
    loss: null,
    always_ran: false,
};

async function serve(
    page: Page,
    results: Outage[],
    automatic?: boolean,
    runs = idle,
) {
    const data = { results, automatic, writes: [] as unknown[] };
    await page.route("**/plants/21/outages/**", (route) => {
        const request = route.request();
        const path = new URL(request.url()).pathname;
        if (request.method() === "GET")
            return route.fulfill({
                json: answer("IncidentPage", {
                    ...paged(data.results),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                    ...(data.automatic === undefined
                        ? {}
                        : {
                              price_stops: {
                                  automatic: data.automatic,
                                  runs: data.automatic ? runs : null,
                              },
                          }),
                }),
            });
        const body = request.postDataJSON() as { automatic?: boolean };
        data.writes.push({ method: request.method(), path, body });
        if (path.endsWith("/price-stops/")) {
            data.automatic = body.automatic;
            data.results = data.results.filter(
                ({ status }) => status !== "planned",
            );
            return route.fulfill({ json: { automatic: body.automatic } });
        }
        const id = Number(/outages\/(\d+)\//.exec(path)![1]);
        const saved: Outage = {
            ...data.results.find((row) => row.id === id)!,
            revision: 2,
            status: "cancelled",
            price_call: null,
        };
        data.results = data.results.map((row) => (row.id === id ? saved : row));
        return route.fulfill({ json: saved });
    });
    return data;
}

const texts = {
    en: {
        section: "Outages",
        group: "Stops at low prices · 9 hours",
        later: "11 Nov 2026, 13:00–18:00",
        prices: "PTF 0–139.99 TL/MWh · Automatic · Limit 350 TL/MWh, from the plant's earlier stops",
        free: "PTF 0 TL/MWh · Automatic",
        cancel: "Cancel planned outage",
        cancelled: "1 cancelled",
        name: "Stop at low prices",
        line: "Plant expected to stand at low prices: tomorrow 09:00–12:00",
        awaited: "PTF pending",
        fee: "Output sold below the grid fee (223.43 TL/MWh) loses money. We recommend setting KGÜP to zero and stopping the plant.",
        loss: "In the last 12 months it ran in 12 such hours: 34.50 MWh, a loss of 4,310 TL.",
        doubt: "It never stood on the last 10 days with low prices. Does it really sell at the market price?",
        sales: "Licence and sales",
        nextDay: "Stops for the next day",
        off: "Off",
        save: "Save",
    },
    tr: {
        section: "Kesintiler",
        group: "Düşük fiyatta duruş · 9 saat",
        later: "11 Kas 2026 13:00–18:00",
        prices: "PTF 0–139,99 TL/MWh · Otomatik · Sınır 350 TL/MWh, santralin önceki duruşlarından",
        free: "PTF 0 TL/MWh · Otomatik",
        cancel: "Planlı kesintiyi iptal et",
        cancelled: "1 iptal edilen kayıt",
        name: "Düşük fiyatta duruş",
        line: "Düşük fiyatta santralin durması bekleniyor: yarın 09:00–12:00",
        awaited: "PTF bekleniyor",
        fee: "Fiyat şebeke bedelinin (223,43 TL/MWh) altındayken üretim zarar ettirir. KGÜP'ü sıfır girip santrali durdurmanız önerilir.",
        loss: "Son 12 ayda böyle 12 saatte çalıştı: 34,50 MWh, 4.310 TL kayıp.",
        doubt: "Düşük fiyatlı son 10 günde hiç durmadı. Elektriğini gerçekten piyasa fiyatından mı satıyor?",
        sales: "Lisans ve satış",
        nextDay: "Ertesi günün duruşları",
        off: "Kapalı",
        save: "Kaydet",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const text = texts[language];
    test(`the system's stops lie folded apart from the outages and give way to the firm (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        const data = await serve(page, [activeOutage, ...stops], true);
        await openPlant(page, text.section);
        const group = page.getByText(text.group, { exact: true });
        await expect(group).toBeVisible();
        const rows = page.getByRole("article");
        await expect(rows).toHaveCount(1);

        await group.click();
        await expect(rows).toHaveCount(4);
        await expect(rows.nth(1)).toContainText(text.prices);
        await expect(rows.nth(2)).toContainText(text.free);
        expect(await accessibilityViolations(page)).toEqual([]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        const later = rows.nth(1);
        await later.locator("summary").first().click();
        await later.getByText(text.cancel, { exact: true }).click();
        await later
            .getByRole("button", { name: text.cancel, exact: true })
            .click();
        await expect.poll(() => data.writes.length).toBe(1);
        expect(data.writes[0]).toMatchObject({
            method: "POST",
            path: "/api/tenants/1/regions/11/plants/21/outages/72/cancel/",
        });
        await page.getByText(text.cancelled, { exact: true }).click();
        await expect(
            page.getByRole("heading", { name: text.name, exact: true }),
        ).toBeVisible();
    });

    test(`the forecast names the stop and tells while prices are awaited (${language})`, async ({
        page,
    }) => {
        await signIn(page, { language });
        const day = {
            ...publishedForecast(60),
            price_awaited: true,
            day_outages: [] as object[],
        };
        await page.route("**/api/**/plants/*/forecast/**", (route) =>
            route.fulfill({ json: day }),
        );
        await openPlant(page);
        await expect(
            page.getByText(text.awaited, { exact: true }),
        ).toBeVisible();

        day.price_awaited = false;
        day.day_outages = [
            {
                effect: "plant_stopped",
                starts_at: stops[1]!.starts_at,
                ends_at: stops[1]!.ends_at,
                stations_out: [],
                available_dc_mw: null,
                low_price: true,
            },
        ];
        await page.reload();
        await expect(page.getByText(text.line, { exact: true })).toBeVisible();
        await expect(page.getByText(text.awaited, { exact: true })).toHaveCount(
            0,
        );
    });

    test(`a plant that runs below the grid fee reads what it cost and is asked about its pay (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language, role: "viewer" });
        await serve(page, stops, true, {
            grid_fee: 223.43,
            loss: { hours: 12, mwh: 34.5, tl: 4310 },
            always_ran: true,
        });
        await openPlant(page, text.section);
        await page.getByText(text.group, { exact: true }).click();
        for (const line of [text.fee, text.loss])
            await expect(page.getByText(line, { exact: true })).toBeVisible();
        const question = page.getByText(text.doubt);
        expect(await accessibilityViolations(page)).toEqual([]);
        await question.getByRole("link", { name: text.sales }).click();
        await expect(page).toHaveURL(/\/settings\/\?view=sales$/);
    });

    test(`one switch ends the stops of a plant (${language})`, async ({
        page,
    }) => {
        await signIn(page, { language });
        const data = await serve(page, stops, true);
        await openPlant(page, text.section);
        await page.getByText(text.group, { exact: true }).click();
        const choice = page.getByLabel(text.nextDay, { exact: true });
        await expect(choice).toHaveValue("automatic");
        await expect(page.getByText(text.fee, { exact: true })).toBeVisible();
        await expect(page.getByText(text.sales, { exact: true })).toHaveCount(
            0,
        );
        await choice.selectOption({ label: text.off });
        await page
            .getByRole("button", { name: text.save, exact: true })
            .click();
        await expect(page.getByRole("article")).toHaveCount(1);
        await expect(choice).toHaveValue("off");
        await expect(page.getByText(text.fee, { exact: true })).toHaveCount(0);
        expect(data.writes).toEqual([
            {
                method: "PUT",
                path: "/api/tenants/1/regions/11/plants/21/outages/price-stops/",
                body: { automatic: false },
            },
        ]);
    });
}

test("a viewer reads the switch, and a plant without it and without stops has no group", async ({
    page,
}) => {
    await signIn(page, { role: "viewer" });
    const data = await serve(page, [], false);
    await openPlant(page, "Outages");
    await page.getByText("Stops at low prices", { exact: true }).click();
    await expect(
        page.getByText("Stops for the next day: Off", { exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel(texts.en.nextDay)).toHaveCount(0);

    data.automatic = undefined;
    await page.reload();
    await expect(page.getByText("No outages recorded.")).toBeVisible();
    await expect(page.getByText(/Stops at low prices/)).toHaveCount(0);
});
