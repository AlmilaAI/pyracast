import type { components } from "../src/lib/schema";
import { plantPath, publishedForecast } from "./support/forecast-series";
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

type State =
    | "noon"
    | "zero"
    | "silent"
    | "spare"
    | "tied"
    | "lost"
    | "denied"
    | "night"
    | "waiting"
    | "large"
    | "partial"
    | "covered"
    | "four"
    | "unlinked";
const path = plantPath + "/production/?view=inverters";
const stamp = (time: string) => `2026-11-10T${time}:00+03:00`;

function scenario(state: State) {
    const idle = state === "zero" || state === "partial";
    const missing = state === "silent" || state === "spare";
    const tied = state === "tied";
    const history = state === "lost" || state === "denied";
    const night = state === "night";
    const waiting = state === "waiting";
    const last = waiting
        ? null
        : stamp(
              history
                  ? "09:30"
                  : night
                    ? "17:15"
                    : state === "noon"
                      ? "12:15"
                      : "10:15",
          );
    const link =
        state === "unlinked"
            ? null
            : ({
                  state: history
                      ? state
                      : missing
                        ? "delayed"
                        : waiting
                          ? "waiting"
                          : "latest",
                  account: 1,
                  deadline: null,
                  last: missing ? stamp("08:00") : last,
                  ...(state === "partial" && { excess: true }),
                  ...(tied && { excess: true, unassigned: 1 }),
                  ...(idle && { idle: 2, idle_last: last }),
                  ...(missing && { missing: 1, missing_last: stamp("08:00") }),
              } satisfies components["schemas"]["SiteLinkOutput"]);
    const count = state === "large" ? 400 : state === "four" ? 4 : 24;
    const devices = Array.from({ length: count }, (_, i) => {
        const zero = (idle && (i === 6 || i === 17)) || (tied && i === 17);
        const covered = (state === "partial" || state === "covered") && i < 2;
        const previous = state === "large" && i >= 300;
        const silent = (missing || tied) && i === 6;
        const power =
            waiting || silent
                ? null
                : zero || covered
                  ? 0
                  : night
                    ? 1
                    : state === "large"
                      ? 7
                      : missing
                        ? 70
                        : 72;
        return {
            id: i + 1,
            serial: "INV-" + String(i + 1).padStart(count > 99 ? 3 : 2, "0"),
            station: "",
            address: false,
            last: silent ? stamp("08:00") : previous ? stamp("10:00") : last,
            idle: zero,
            missing: silent,
            since: zero ? stamp(tied ? "08:15" : "09:45") : null,
            power_kw: power,
            day_kwh: power === null ? null : 320 + i,
            current: !previous && !night && !history && power !== null,
        };
    });
    if (state === "spare")
        devices.push({
            ...devices[0]!,
            id: 25,
            serial: "spare",
            last: null,
            current: false,
            power_kw: null,
            day_kwh: null,
        });
    const current = devices.filter((d) => d.current);
    const observed = current.length;
    const readings = {
        devices,
        as_of: stamp(night ? "21:00" : state === "noon" ? "12:20" : "10:20"),
        daylight: !night,
        quarter: observed ? last : null,
        observed,
        power_kw: observed
            ? current.reduce((n, d) => n + (d.power_kw ?? 0), 0)
            : null,
        idle_kw: idle ? 200 : null,
        unassigned: tied ? 1 : 0,
    } satisfies components["schemas"]["InvertersOutput"];
    return { link, readings };
}

async function setup(
    page: Page,
    state: State,
    language: "tr" | "en" = "en",
    role: "admin" | "viewer" = "admin",
) {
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
                tenantRow({ id: 1, name: "01", role }, { plant_links: true }),
            ]),
        }),
    );
    const states: State[] = [
        state,
        "noon",
        "silent",
        "lost",
        "denied",
        "waiting",
        "unlinked",
    ];
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged(
                states.map((s, i) => ({
                    ...region,
                    id: 11 + i,
                    name: String(i + 1),
                    plant: {
                        ...plant,
                        id: 21 + i,
                        region_id: 11 + i,
                        name: "S-0" + (i + 1),
                    },
                    link: scenario(s).link,
                })),
            ),
        }),
    );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({ json: publishedForecast(60) }),
    );
    const requests: string[] = [];
    await page.route("**/inverters/", (route) => {
        requests.push(route.request().method());
        return route.fulfill({ json: scenario(state).readings });
    });
    return requests;
}

test("two zeroes open an editable report without submitting", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const calls = await setup(page, "zero", "tr");
    const writes: string[] = [];
    page.on("request", (request) => {
        if (request.method() === "POST" && request.url().includes("/outages/"))
            writes.push(request.url());
    });
    await page.goto("/app/w/1/");
    const row = page.getByRole("link", { name: /S-01/ });
    await expect(row).toContainText(
        "2 inverter üretmiyor · 0 kW · son veri 10:15",
    );
    expect(calls).toEqual([]);
    await row.press("Enter");
    await expect(
        page.getByRole("heading", { name: /24 inverter · 1,6 MW · 10:15/ }),
    ).toBeVisible();
    await expect(page.getByRole("row", { name: /INV-07/ })).toContainText(
        "09:45",
    );
    await expect(page.getByRole("row", { name: /INV-18/ })).toBeVisible();
    await expect(page.getByText("INV-01")).toBeHidden();
    await page.getByRole("button", { name: "Tahmin", exact: true }).click();
    await expect(page.getByText(/Uzun sürecekse bildirin/)).toBeVisible();
    await page
        .getByRole("link", { name: "Kesinti bildir", exact: true })
        .press("Enter");
    const form = page.getByRole("region", { name: "Kesinti bildir" });
    await expect(form.locator('input[name="starts_at"]')).toHaveValue(
        "2026-11-10T09:45",
    );
    await expect(form.locator("textarea")).toHaveValue(
        /200\s*kW[\s\S]+INV-07[\s\S]+INV-18/,
    );
    await expect(form.locator('input[name="effect"]:checked')).toHaveCount(0);
    expect(writes).toEqual([]);
});

test("a silent unit keeps its own time and only reporting units contribute", async ({
    page,
}) => {
    await setup(page, "silent", "en", "viewer");
    await page.goto(path);
    await expect(
        page.getByText(/No data from 1 inverter · latest data 08:00/),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", {
            name: "23 / 24 inverters · 1.6 MW · 10:15",
            exact: true,
        }),
    ).toBeVisible();
    await expect(page.getByRole("row", { name: /INV-07/ })).toContainText("—");
    await expect(page.getByRole("link", { name: "Report outage" })).toHaveCount(
        0,
    );
});

test("filter all 400 devices and reveal them in groups of forty", async ({
    page,
}) => {
    await setup(page, "large");
    await page.goto(path);
    await expect(
        page.getByRole("heading", {
            name: "300 / 400 inverters · 2.1 MW · 10:15",
        }),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: "Report outage" })).toHaveCount(
        0,
    );
    const search = page.getByRole("searchbox", { name: "Find inverter" });
    await search.fill("inv-400");
    await expect(page.getByRole("row", { name: /INV-400/ })).toContainText(
        "10:00",
    );
    await search.fill("z");
    await expect(page.getByText("No matching inverter")).toBeVisible();
    await search.clear();
    await page.getByText("Inverter list", { exact: true }).press("Enter");
    const more = page.getByRole("button", { name: "Show more" });
    for (let i = 0; i < 9; i++) await more.press("Enter");
    await expect(page.getByRole("row", { name: /INV-400/ })).toBeVisible();
    await expect(more).toBeHidden();
});

for (const state of [
    "lost",
    "denied",
    "night",
    "four",
    "waiting",
    "unlinked",
    "noon",
] as const) {
    test(`inverter view for ${state}`, async ({ page }) => {
        const calls = await setup(page, state);
        await page.goto(path);
        if (state === "unlinked") {
            await expect(
                page.getByRole("button", { name: "Actual production" }),
            ).toBeVisible();
            await expect(
                page.getByRole("button", { name: "Inverters" }),
            ).toHaveCount(0);
            expect(calls).toEqual([]);
            return;
        }
        if (state === "waiting") {
            await expect(
                page.getByRole("heading", { name: "Waiting for data" }),
            ).toBeVisible();
            return;
        }
        const title =
            state === "night"
                ? "Night · 24 inverters"
                : state === "four"
                  ? "4 inverters · 288 kW · 10:15"
                  : state === "noon"
                    ? "24 inverters · 1.7 MW · 12:15"
                    : "24 inverters";
        await expect(
            page.getByRole("heading", { name: title, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("searchbox", { name: "Find inverter" }),
        ).toHaveCount(0);
        await page
            .locator("summary")
            .filter({ hasText: "Inverter list" })
            .press("Enter");
        const first = page.getByRole("row", { name: /INV-01/ });
        await expect(first).toContainText(
            state === "night" ? "320 kWh" : "72 kW",
        );
        if (state === "lost" || state === "denied") {
            await expect(first).toContainText("09:30");
            await expect(
                page.getByRole("link", { name: "Reconnect" }),
            ).toBeVisible();
        }
    });
}

test("a gap cannot supply the start or power of an outage", async ({
    page,
}) => {
    await setup(page, "silent");
    await page.goto(plantPath + "/forecast/");
    await page
        .getByRole("link", { name: "Report outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Report outage" });
    await expect(form.locator('input[name="starts_at"]')).toHaveValue("");
    await expect(form.locator("textarea")).toHaveValue("INV-07 · No data");
    await form.getByRole("button", { name: "Close", exact: true }).click();
    await expect(form).toBeHidden();
    await expect(page).toHaveURL(plantPath + "/outages/");
    await page.reload();
    await expect(
        page.getByRole("button", { name: "Report outage", exact: true }),
    ).toBeVisible();
    await expect(form).toBeHidden();
});

test("going offline keeps dated readings without a current total or report", async ({
    page,
    context,
}) => {
    await setup(page, "zero");
    await page.goto(path);
    const report = page.getByRole("link", {
        name: "Report outage",
        exact: true,
    });
    await expect(report).toBeVisible();
    await expect(page.getByRole("row", { name: /INV-07/ })).toBeVisible();
    await context.setOffline(true);
    await expect(report).toBeHidden();
    await expect(
        page.getByRole("heading", { name: "24 inverters", exact: true }),
    ).toBeVisible();
    await page.getByText("Inverter list", { exact: true }).press("Enter");
    await expect(page.getByRole("row", { name: /INV-07/ })).toContainText(
        "10:15",
    );
});

test("only the excess over a partial outage is offered for reporting", async ({
    page,
}) => {
    await setup(page, "partial", "tr");
    await page.goto(path);
    await expect(
        page.getByText(/Kayıtlı kesintiye ek olarak 2 inverter üretmiyor/),
    ).toBeVisible();
    await page
        .getByRole("link", { name: "Kesinti bildir", exact: true })
        .click();
    const notes = page
        .getByRole("region", { name: "Kesinti bildir" })
        .locator("textarea");
    await expect(notes).toHaveValue(/INV-07[\s\S]*INV-18/);
    await expect(notes).not.toHaveValue(/INV-0[12]/);
});

test("a recorded outage covering all zeros has no warning or reporting link", async ({
    page,
}) => {
    await setup(page, "covered");
    await page.goto(path);
    await expect(
        page.getByRole("heading", { name: "24 inverters · 1.6 MW · 10:15" }),
    ).toBeVisible();
    await expect(page.getByText(/inverters not producing/)).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Report outage" })).toHaveCount(
        0,
    );
});

test("an extra listed spare is outside the partial total", async ({ page }) => {
    await setup(page, "spare", "tr");
    await page.goto(path);
    await expect(
        page.getByRole("heading", {
            name: "23 / 24 inverter · 1,6 MW · 10:15",
        }),
    ).toBeVisible();
    await page.locator("summary").filter({ hasText: "Diğer" }).click();
    await expect(page.getByRole("row", { name: /spare/ })).toBeVisible();
});

test("tied starts show both candidates without naming a new unit in the draft", async ({
    page,
}) => {
    await setup(page, "tied");
    await page.goto(path);
    await expect(
        page.getByText("Beyond the recorded outage · Check 1 inverter", {
            exact: false,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("Check which inverters the recorded outage covers."),
    ).toBeVisible();
    await expect(page.getByRole("row", { name: /INV-07/ })).toBeVisible();
    await expect(page.getByRole("row", { name: /INV-18/ })).toBeVisible();
    await page
        .getByRole("link", { name: "Report outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Report outage" });
    await expect(form.locator("textarea")).toHaveValue("");
    await expect(form.locator('input[name="starts_at"]')).toHaveValue("");
});
