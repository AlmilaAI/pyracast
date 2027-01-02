import { effectChoice } from "./support/plant-screens";
import { reasonFor } from "./support/workspace";
import type { components } from "../src/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { withFont } from "./support/font";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    answer,
    defaultRowLayout,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { downloadedPairs } from "./support/workbook";

type Schemas = components["schemas"];
type Row = Schemas["CapacityRowOutput"];
type Operation = Schemas["CapacityOperationInput"];
const fallbackFont = "Arial, Liberation Sans, sans-serif";
const past: Row = {
    ...defaultRowLayout,
    entry: 1,
    first_day: "2025-10-23",
    export_limit_mw: 93.01,
    dc_capacity_mw: 121.08,
    inverter_station_count: null,
    state: "past",
};
const current: Row = {
    ...defaultRowLayout,
    entry: 2,
    first_day: "2026-03-08",
    export_limit_mw: 100,
    dc_capacity_mw: 130.48,
    inverter_station_count: null,
    state: "current",
};
const planned: Row = {
    ...defaultRowLayout,
    entry: 3,
    first_day: "2027-01-01",
    export_limit_mw: 110,
    dc_capacity_mw: 139,
    inverter_station_count: null,
    state: "planned",
};
const added: Row = {
    ...defaultRowLayout,
    entry: 4,
    first_day: "2025-11-01",
    export_limit_mw: 95,
    dc_capacity_mw: 121.08,
    inverter_station_count: null,
    state: "past",
};
const settings = "/app/w/1/plants/11/settings/?view=configuration";
const refusal = "Check the highlighted values and try again.";
const deleted =
    "This change was deleted meanwhile. You can save your values as a new change.";
const conflict =
    "This change was edited while you were editing. Check it and save again.";

function snapshot(rows: Row[] = [current, past], revision = 3) {
    return {
        ...plant,
        parameters: {
            inverter_capacity_mw: 4,
            measurement_basis: "net_export",
            mounting_type: "tracking",
            forecast_reasons: [] as Schemas["ForecastReasonOutput"][],
            production_start: "2025-10-01",
        },
        market_code: {
            code: "48W0000000001234",
            registered_name: "",
        },
        capacity: { revision, rows },
    } as const;
}

async function mockCapacity(
    page: Page,
    {
        rows = [current, past],
        role = "admin",
        blocked = false,
        language = "en",
        read = () => snapshot(rows),
    }: {
        rows?: Row[];
        role?: "admin" | "viewer";
        blocked?: boolean;
        language?: "en" | "tr";
        read?: () => ReturnType<typeof snapshot>;
    } = {},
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
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    let reads = 0;
    await page.route("**/api/tenants/1/sites/", (route) => {
        reads++;
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    status: blocked ? "suspended" : region.status,
                    edit_blocked_reason: blocked ? "suspended" : null,
                    plant: read(),
                },
            ]),
        });
    });
    return () => reads;
}

function panel(page: Page) {
    return page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Capacity (DC / AC)",
            exact: true,
        }),
    });
}

function fields(page: Page) {
    const capacity = panel(page);
    return {
        capacity,
        add: capacity.getByRole("button", {
            name: "Add a change",
            exact: true,
        }),
        date: capacity.getByLabel("Applies from"),
        limit: capacity.getByLabel("Grid export limit (AC, MW)", {
            exact: true,
        }),
        panels: capacity.getByLabel("Panel power (DC, MWp)", { exact: true }),
        stations: capacity.getByLabel(
            "Number of inverter stations (optional)",
            { exact: true },
        ),
        save: capacity.getByRole("button", { name: "Save", exact: true }),
        cancel: capacity.getByRole("button", { name: "Cancel", exact: true }),
        remove: capacity.getByRole("button", { name: "Delete", exact: true }),
        row: (name: RegExp) => capacity.getByRole("button", { name }),
    };
}

async function openCapacity(page: Page) {
    await page.goto(settings);
    const form = fields(page);
    await expect(form.capacity).toBeVisible();
    return form;
}

// A conflict notice is a status too until the saved correction closes the editor.
function savedReceipt(form: ReturnType<typeof fields>) {
    return form.capacity.getByRole("status").filter({ hasText: /^Saved\.$/ });
}

function stale(rows: Row[]) {
    return {
        ...errorBody("capacity_entry_changed", refusal),
        current: snapshot(rows, 4),
    };
}

test.use({ timezoneId: "America/Los_Angeles" });

test("the capacity row is current and Add uses the plant day across midnight", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-10T21:30:00Z"));
    await mockCapacity(page, {
        rows: [
            { ...current, entry: 5, first_day: "2026-12-11" },
            { ...current, state: "past" },
            past,
        ],
    });
    const form = await openCapacity(page);
    await expect(form.row(/Since 11 December 2026/)).toContainText("Current");
    await form.add.click();
    await expect(form.date).toHaveValue("2026-12-11");
    await expect(form.date).toHaveAttribute("min", "2025-10-01");
    expect(await form.date.getAttribute("max")).toBeNull();
});

test("an earlier period says that its inverter capacity was filled in", async ({
    page,
}) => {
    await mockCapacity(page, {
        rows: [
            { ...current, inverter_capacity_mw: 90, field_sources: {} },
            {
                ...past,
                inverter_capacity_mw: 90,
                field_sources: { inverter_capacity_mw: "derived" },
            },
        ],
    });
    const form = await openCapacity(page);
    await expect(form.row(/23 October 2025/)).toContainText(
        "Inverter capacity 90 MW AC (filled in automatically)",
    );
    await expect(form.row(/Since 8 March 2026/)).not.toContainText("Inverter");
});

test("capacity rows show stored figures and fit phone and desktop widths", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockCapacity(page, {
        language: "tr",
        rows: [planned, current, past],
    });
    await page.goto(settings);
    const capacity = page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Kurulu güç (DC / AC)",
            exact: true,
        }),
    });
    await expect(
        capacity.getByRole("button", { name: /Planlandı/ }),
    ).toBeVisible();
    await expect(
        capacity.getByRole("button", { name: /Güncel.*130,48 MWp/ }),
    ).toBeVisible();
    const rows = capacity.getByRole("button", { name: /MWp/ });
    await expect
        .soft(rows.first().locator('[aria-hidden="true"]'))
        .toBeVisible();
    expect.soft(await rows.nth(1).textContent()).toContain("130,48 MWp");
    await expect(rows).toHaveText([
        /Planlandı/,
        /Güncel/,
        /23 Ekim 2025.*7 Mart 2026/,
    ]);
    expect((await rows.first().boundingBox())?.height).toBeGreaterThanOrEqual(
        44,
    );
    expect(await accessibilityViolations(page)).toEqual([]);
    for (const width of [390, 320, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of [null, fallbackFont])
            await withFont(page, font, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            });
    }
});

test("adding capacity prefills as of the chosen day and keeps a typed value and the saved revision", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-10T12:00:00Z"));
    const reads = await mockCapacity(page);
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({ json: snapshot([current, added, past], 4) });
    });
    const form = await openCapacity(page);
    await form.add.click();
    await expect(
        form.capacity.getByRole("heading", { name: "Capacity change" }),
    ).toBeFocused();
    await expect(form.date).toHaveValue("2026-12-10");
    await expect(form.limit).toHaveValue("100");
    await expect(form.panels).toHaveValue("130.48");
    await expect(form.limit).toHaveAttribute("inputmode", "decimal");
    await form.date.fill("2025-11-01");
    await expect(form.limit).toHaveValue("93.01");
    await expect(form.panels).toHaveValue("121.08");
    await form.limit.fill("95");
    await form.date.fill("2025-10-01");
    await expect(form.limit).toHaveValue("95");
    await expect(form.panels).toHaveValue("");
    await form.date.fill("2025-11-01");
    await expect(form.panels).toHaveValue("121.08");
    const beforeSave = reads();
    await form.save.click();
    await expect(form.capacity.getByRole("status")).toHaveText("Saved.");
    await expect(form.row(/1 November 2025/)).toBeFocused();
    expect(writes).toEqual([
        {
            operation: "add",
            revision: 3,
            first_day: "2025-11-01",
            export_limit_mw: 95,
            dc_capacity_mw: 121.08,
            inverter_station_count: null,
        },
    ]);
    await expect.poll(reads).toBeGreaterThan(beforeSave);
    await expect(form.row(/1 November 2025/)).toBeVisible();
});

test("a duplicate day opens correction with only the typed values carried over", async ({
    page,
}) => {
    await mockCapacity(page);
    const form = await openCapacity(page);
    await form.add.click();
    await form.limit.fill("95");
    await form.date.fill("2026-03-08");
    await expect(
        form.capacity.getByText("There is already a change on this day."),
    ).toBeVisible();
    await form.capacity
        .getByRole("button", { name: "Correct this day's change" })
        .click();
    await expect(
        form.capacity.getByRole("heading", { name: "Correct this change" }),
    ).toBeFocused();
    await expect(form.limit).toHaveValue("95");
    await expect(form.panels).toHaveValue("130.48");
    await form.date.fill("2025-11-01");
    await expect(form.panels).toHaveValue("130.48");
    await form.cancel.click();
    await expect(form.row(/Since 8 March 2026/)).toBeFocused();
});

test("only one correction can open and deleting shows the preceding values and sends one operation", async ({
    page,
}) => {
    await mockCapacity(page);
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({
            json: snapshot([{ ...past, state: "current" }], 4),
        });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await expect(
        form.capacity.getByRole("heading", { name: "Correct this change" }),
    ).toBeFocused();
    await expect(form.limit).toHaveValue("100");
    await expect(form.panels).toHaveValue("130.48");
    await expect(form.row(/23 October 2025/)).toHaveCount(0);
    const otherDate = form.capacity.getByText("23 October 2025 – 7 March 2026");
    await expect(otherDate).toBeVisible();
    await expect(
        form.capacity.getByText(
            "Export limit 93.01 MW · Panel power (DC) 121.08 MWp",
            { exact: true },
        ),
    ).toBeVisible();
    await expect
        .soft(otherDate.locator("xpath=ancestor::*[@inert]"))
        .toHaveCount(0);
    await expect
        .soft(form.capacity.getByText("Add a change", { exact: true }))
        .toHaveCount(0);
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    await expect(confirmation).toContainText(
        "From 8 March 2026: export limit 93.01 MW · Panel power (DC) 121.08 MWp.",
    );
    const cancel = confirmation.getByRole("button", { name: "Cancel" });
    await expect(cancel).toBeFocused();
    await cancel.click();
    await expect(form.remove).toBeFocused();
    await form.remove.click();
    const confirmDelete = confirmation.getByRole("button", { name: "Delete" });
    await expect.soft(confirmDelete).toHaveClass("button danger");
    await confirmDelete.click();
    await expect(form.capacity.getByRole("status")).toHaveText("Deleted.");
    await expect(
        form.capacity.getByRole("heading", {
            name: "Capacity (DC / AC)",
            exact: true,
        }),
    ).toBeFocused();
    expect(writes).toEqual([{ operation: "delete", revision: 3, entry: 2 }]);
    await form.row(/Since 23 October 2025/).click();
    await expect(form.remove).toHaveCount(0);
});

const nearbyDelete =
    "A nearby change was edited meanwhile. Check the result and delete again.";
const nearbyEdit =
    "A nearby change was edited meanwhile. Check the list and save again.";
for (const { scenario, shown, rows, notice, result, listed, kept } of [
    {
        scenario: "the row itself changed",
        shown: [current, past],
        rows: [{ ...current, dc_capacity_mw: 140 }, past],
        notice: "This change was edited meanwhile. Check the result and delete again.",
        result: "From 8 March 2026: export limit 93.01 MW · Panel power (DC) 121.08 MWp.",
        listed: "Export limit 93.01 MW · Panel power (DC) 121.08 MWp",
        kept: { limit: "100", panels: "140", notice: conflict },
    },
    {
        scenario: "the row before changed the result",
        shown: [current, past],
        rows: [current, { ...past, export_limit_mw: 87 }],
        notice: nearbyDelete,
        result: "From 8 March 2026: export limit 87 MW · Panel power (DC) 121.08 MWp.",
        listed: "Export limit 87 MW · Panel power (DC) 121.08 MWp",
        kept: { limit: "100", panels: "130.48", notice: nearbyEdit },
    },
    {
        scenario: "the row after changed and the result stayed",
        shown: [planned, current, past],
        rows: [{ ...planned, dc_capacity_mw: 141 }, current, past],
        notice: nearbyDelete,
        result: "From 8 March 2026: export limit 93.01 MW · Panel power (DC) 121.08 MWp.",
        listed: "Export limit 110 MW · Panel power (DC) 141 MWp",
        kept: { limit: "100", panels: "130.48", notice: nearbyEdit },
    },
]) {
    test(`a delete conflict when ${scenario} shows the list again and asks for confirmation`, async ({
        page,
    }) => {
        await mockCapacity(page, { rows: shown });
        await page.route("**/plants/21/capacity/", (route) =>
            route.fulfill({ status: 409, json: stale(rows) }),
        );
        const form = await openCapacity(page);
        await form.row(/Since 8 March 2026/).click();
        await form.remove.click();
        const confirmation = form.capacity.getByRole("region", {
            name: "Delete this change?",
        });
        await confirmation.getByRole("button", { name: "Delete" }).click();
        await expect(confirmation).toContainText(notice);
        await expect(confirmation).toContainText(result);
        await expect(confirmation).not.toContainText("result of this delete");
        await expect(
            confirmation.getByRole("button", { name: "Cancel" }),
        ).toBeFocused();
        await expect(
            form.capacity.getByText(listed, { exact: true }),
        ).toHaveCount(1);
        await confirmation.getByRole("button", { name: "Cancel" }).click();
        await expect(form.limit).toHaveValue(kept.limit);
        await expect(form.panels).toHaveValue(kept.panels);
        await expect(
            form.capacity.getByRole("status").filter({ hasText: kept.notice }),
        ).toBeVisible();
    });
}

test("a delete opened after the list refreshed sends the revision the correction showed", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const older: Row = {
        ...defaultRowLayout,
        entry: 5,
        first_day: "2025-10-10",
        export_limit_mw: 90,
        dc_capacity_mw: 115,
        inverter_station_count: null,
        state: "past",
    };
    const changed = [{ ...current, dc_capacity_mw: 140 }, past, older];
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({ status: 409, json: stale(changed) });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    listing = snapshot(changed, 4);
    await page.clock.fastForward(120_000);
    await expect(
        form.capacity.getByText(
            "Export limit 90 MW · Panel power (DC) 115 MWp",
            {
                exact: true,
            },
        ),
    ).toBeVisible();
    await expect(form.panels).toHaveValue("130.48");
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    await confirmation.getByRole("button", { name: "Delete" }).click();
    await expect(confirmation).toContainText(
        "This change was edited meanwhile. Check the result and delete again.",
    );
    expect(writes).toEqual([{ operation: "delete", revision: 3, entry: 2 }]);
});

test("a delete confirmation follows a polled neighbour change and confirms against that list", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    const preceding = (export_limit_mw: number) => [
        current,
        { ...past, export_limit_mw },
    ];
    let listing = snapshot(preceding(90));
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return writes.length === 1
            ? route.fulfill({
                  status: 409,
                  json: {
                      ...errorBody("capacity_entry_changed", refusal),
                      current: snapshot(preceding(90), 5),
                  },
              })
            : route.fulfill({
                  json: snapshot(
                      [{ ...past, export_limit_mw: 90, state: "current" }],
                      6,
                  ),
              });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    const continues = (limit: number) =>
        `From 8 March 2026: export limit ${limit} MW · Panel power (DC) 121.08 MWp.`;
    await expect(confirmation).toContainText(continues(90));
    listing = snapshot(preceding(95), 4);
    await page.clock.fastForward(120_000);
    await expect(confirmation).toContainText(continues(95));
    await expect(confirmation).toContainText(nearbyDelete);
    listing = snapshot(preceding(90), 5);
    await confirmation.getByRole("button", { name: "Delete" }).click();
    await expect(confirmation).toContainText(continues(90));
    await confirmation.getByRole("button", { name: "Delete" }).click();
    await expect(form.capacity.getByRole("status")).toHaveText("Deleted.");
    expect(writes).toEqual([
        { operation: "delete", revision: 4, entry: 2 },
        { operation: "delete", revision: 5, entry: 2 },
    ]);
});

test("a delete conflict on a changed row clears an unanswered save and saves the server's values", async ({
    page,
}) => {
    await mockCapacity(page);
    const changed = [{ ...current, export_limit_mw: 98 }, past];
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        const body: Operation = route.request().postDataJSON();
        writes.push(body);
        if (writes.length === 1) return route.abort("failed");
        return body.operation === "delete"
            ? route.fulfill({ status: 409, json: stale(changed) })
            : route.fulfill({
                  json: snapshot(
                      [
                          {
                              ...current,
                              export_limit_mw: 98,
                              dc_capacity_mw: 136,
                          },
                          past,
                      ],
                      5,
                  ),
              });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.panels.fill("135");
    await form.save.click();
    await expect(
        form.capacity.getByText("Outcome unknown", { exact: false }),
    ).toBeVisible();
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    await confirmation.getByRole("button", { name: "Delete" }).click();
    await expect(confirmation).toContainText(
        "This change was edited meanwhile. Check the result and delete again.",
    );
    await confirmation.getByRole("button", { name: "Cancel" }).click();
    await expect(form.limit).toHaveValue("98");
    await expect(form.panels).toHaveValue("130.48");
    await form.panels.fill("136");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes.at(-1)).toEqual({
        operation: "correct",
        revision: 4,
        entry: 2,
        first_day: "2026-03-08",
        export_limit_mw: 98,
        dc_capacity_mw: 136,
        inverter_station_count: null,
    });
});

test("a delete conflict compares the server's row with the polled delete target too", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        const body: Operation = route.request().postDataJSON();
        writes.push(body);
        return body.operation === "delete"
            ? route.fulfill({
                  status: 409,
                  json: {
                      ...errorBody("capacity_entry_changed", refusal),
                      current: snapshot([current, past], 5),
                  },
              })
            : route.fulfill({
                  json: snapshot(
                      [{ ...current, dc_capacity_mw: 131 }, past],
                      6,
                  ),
              });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.limit.fill("95");
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    const rowChanged =
        "This change was edited meanwhile. Check the result and delete again.";
    listing = snapshot([{ ...current, export_limit_mw: 98 }, past], 4);
    await page.clock.fastForward(120_000);
    await expect(confirmation).toContainText(rowChanged);
    listing = snapshot([current, past], 5);
    await confirmation.getByRole("button", { name: "Delete" }).click();
    await expect.poll(() => writes.length).toBe(1);
    await expect(
        confirmation.getByRole("button", { name: "Delete", exact: true }),
    ).toBeEnabled();
    await expect(confirmation).toContainText(rowChanged);
    await expect(confirmation).not.toContainText(nearbyDelete);
    await confirmation.getByRole("button", { name: "Cancel" }).click();
    await expect(form.limit).toHaveValue("100");
    await form.panels.fill("131");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes).toEqual([
        { operation: "delete", revision: 4, entry: 2 },
        {
            operation: "correct",
            revision: 5,
            entry: 2,
            first_day: "2026-03-08",
            export_limit_mw: 100,
            dc_capacity_mw: 131,
            inverter_station_count: null,
        },
    ]);
});

test("an open delete confirmation gives way to the refusal when a poll leaves no row to continue", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.abort("failed");
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    await expect(confirmation).toBeVisible();
    listing = snapshot([current], 4);
    await page.clock.fastForward(120_000);
    await expect(
        form.capacity.getByText(
            "This change cannot be deleted because no current values would remain.",
        ),
    ).toBeFocused();
    await expect(confirmation).toHaveCount(0);
    await expect(form.remove).toHaveCount(0);
    await expect(form.limit).toHaveValue("100");
    expect(writes).toEqual([]);
});

test("a moved correction refused for a nearby change keeps the typed day and values", async ({
    page,
}) => {
    await mockCapacity(page, { rows: [planned, current, past] });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({
            status: 409,
            json: stale([
                { ...planned, export_limit_mw: 100, dc_capacity_mw: 130.48 },
                current,
                past,
            ]),
        });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.date.fill("2027-02-01");
    await form.limit.fill("105");
    await form.save.click();
    const notice = form.capacity.getByRole("status").filter({
        hasText:
            "A nearby change was edited meanwhile. Check the list and save again.",
    });
    await expect(notice).toBeVisible();
    await expect.soft(notice).toBeFocused();
    await expect(form.capacity.getByText(conflict)).toHaveCount(0);
    await expect(form.date).toHaveValue("2027-02-01");
    await expect(form.limit).toHaveValue("105");
    await expect(
        form.capacity.getByText(
            "Export limit 100 MW · Panel power (DC) 130.48 MWp",
            { exact: true },
        ),
    ).toHaveCount(1);
    expect(writes).toEqual([
        {
            operation: "correct",
            revision: 3,
            entry: 2,
            first_day: "2027-02-01",
            export_limit_mw: 105,
            dc_capacity_mw: 130.48,
            inverter_station_count: null,
        },
    ]);
});

test("a moved correction already invalid as shown keeps its field error", async ({
    page,
}) => {
    await mockCapacity(page, { rows: [planned, current, past] });
    const message =
        "The values are the same as the period before. Change a value.";
    await page.route("**/plants/21/capacity/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody("invalid_request", refusal, {
                fields: { export_limit_mw: message },
            }),
        }),
    );
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.date.fill("2027-02-01");
    await form.save.click();
    await expect(form.limit).toHaveAccessibleDescription(
        new RegExp(message.replace(".", "\\.")),
    );
    await expect(form.capacity.getByText(/A nearby change/)).toHaveCount(0);
    await expect(form.capacity.getByText(conflict)).toHaveCount(0);
});

test("a delete that would leave no current capacity is refused and the operation is removed", async ({
    page,
}) => {
    const rows = [current, past];
    await mockCapacity(page, { rows });
    const message =
        "This change cannot be deleted because no current values would remain.";
    await page.route("**/plants/21/capacity/", (route) => {
        rows.pop();
        return route.fulfill({
            status: 400,
            json: errorBody("invalid_request", refusal, {
                fields: { entry: message },
            }),
        });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.remove.click();
    await form.capacity
        .getByRole("region", { name: "Delete this change?" })
        .getByRole("button", { name: "Delete" })
        .click();
    await expect(form.capacity.getByText(message)).toBeVisible();
    await expect(form.remove).toHaveCount(0);
    await expect(form.row(/23 October 2025/)).toHaveCount(0);
});

test("a correction refused because the row itself changed takes every value from the server", async ({
    page,
}) => {
    await mockCapacity(page);
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return writes.length === 1
            ? route.fulfill({
                  status: 409,
                  json: stale([{ ...current, dc_capacity_mw: 140 }, past]),
              })
            : route.fulfill({
                  json: snapshot(
                      [
                          {
                              ...current,
                              export_limit_mw: 96,
                              dc_capacity_mw: 140,
                          },
                          past,
                      ],
                      5,
                  ),
              });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.date.fill("2026-03-09");
    await form.limit.fill("95");
    await form.save.click();
    const notice = form.capacity
        .getByRole("status")
        .filter({ hasText: conflict });
    await expect(notice).toBeVisible();
    await expect.soft(notice).toBeFocused();
    await expect(form.capacity.getByText(/130\.48.*140/)).toBeVisible();
    await expect(form.date).toHaveValue("2026-03-08");
    await expect(form.limit).toHaveValue("100");
    await expect(form.panels).toHaveValue("140");
    await form.limit.fill("96");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes[1]).toEqual({
        operation: "correct",
        revision: 4,
        entry: 2,
        first_day: "2026-03-08",
        export_limit_mw: 96,
        dc_capacity_mw: 140,
        inverter_station_count: null,
    });
});

for (const scenario of [
    "deleted then corrected",
    "deleted then cancelled",
] as const) {
    test(`a correction keeps typed values when the row was ${scenario}`, async ({
        page,
    }) => {
        const remaining = { ...past, state: "current" } as const;
        await mockCapacity(page);
        const writes: Operation[] = [];
        await page.route("**/plants/21/capacity/", (route) => {
            writes.push(route.request().postDataJSON());
            return writes.length === 1
                ? route.fulfill({ status: 409, json: stale([remaining]) })
                : route.fulfill({
                      json: snapshot(
                          [{ ...remaining, export_limit_mw: 95 }],
                          5,
                      ),
                  });
        });

        const form = await openCapacity(page);
        await form.row(/Since 8 March 2026/).click();
        await form.limit.fill("95");
        await form.save.click();
        const notice = form.capacity
            .getByRole("status")
            .filter({ hasText: deleted });
        await expect(notice).toBeVisible();
        await expect.soft(notice).toBeFocused();
        await expect(form.limit).toHaveValue("95");
        await expect(
            form.capacity.getByRole("heading", { name: "Capacity change" }),
        ).toBeVisible();
        await expect(form.remove).toHaveCount(0);
        if (scenario === "deleted then cancelled") {
            await form.cancel.click();
            await expect(form.add).toBeFocused();
            return;
        }

        await form.date.fill("2025-11-01");
        await expect.soft(form.panels).toHaveValue("121.08");
        await form.date.fill("2025-10-23");
        await form.capacity
            .getByRole("button", { name: "Correct this day's change" })
            .click();
        await expect(form.limit).toHaveValue("95");
        await form.save.click();
        await expect(form.capacity.getByRole("status")).toHaveText("Saved.");
        expect(writes[1]).toEqual({
            operation: "correct",
            revision: 4,
            entry: 1,
            first_day: "2025-10-23",
            export_limit_mw: 95,
            dc_capacity_mw: 121.08,
            inverter_station_count: null,
        });
    });
}

test("an open Add uses polled capacity values and keeps the typed limit and focus", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({ json: snapshot([current, past], 5) });
    });
    const form = await openCapacity(page);
    await form.add.click();
    await expect(form.add).toHaveCount(0);
    await expect.soft(form.row(/Since 8 March 2026/)).toHaveCount(0);
    await form.limit.fill("96");
    listing = snapshot([{ ...current, dc_capacity_mw: 140 }, past], 4);
    await page.clock.fastForward(120_000);
    await expect(
        form.capacity.getByText(
            "Export limit 100 MW · Panel power (DC) 140 MWp",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(form.limit).toBeFocused();
    await expect(form.limit).toHaveValue("96");
    await form.save.click();
    await expect(form.capacity.getByRole("status")).toHaveText("Saved.");
    expect(writes).toEqual([
        {
            operation: "add",
            revision: 3,
            first_day: "2026-12-10",
            export_limit_mw: 96,
            dc_capacity_mw: 140,
            inverter_station_count: null,
        },
    ]);
});

test("an unanswered capacity change can be sent again with the same body and revision", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return writes.length === 1
            ? route.abort("failed")
            : route.fulfill({ json: snapshot([current, added, past], 4) });
    });
    const form = await openCapacity(page);
    await form.add.click();
    await form.date.fill("2025-11-01");
    await form.limit.fill("95");
    await form.save.click();
    await expect(
        form.capacity.getByText("Outcome unknown", { exact: false }),
    ).toBeVisible();
    listing = snapshot([current, { ...past, dc_capacity_mw: 128 }], 4);
    await page.clock.fastForward(120_000);
    await expect(
        form.capacity.getByText(
            "Export limit 93.01 MW · Panel power (DC) 128 MWp",
            { exact: true },
        ),
    ).toBeVisible();
    await form.capacity.getByRole("button", { name: "Send again" }).click();
    await expect(form.capacity.getByRole("status")).toHaveText("Saved.");
    expect(writes).toEqual([
        {
            operation: "add",
            revision: 3,
            first_day: "2025-11-01",
            export_limit_mw: 95,
            dc_capacity_mw: 121.08,
            inverter_station_count: null,
        },
        {
            operation: "add",
            revision: 3,
            first_day: "2025-11-01",
            export_limit_mw: 95,
            dc_capacity_mw: 121.08,
            inverter_station_count: null,
        },
    ]);
});

test("an unanswered capacity delete can be sent again with the confirmed entry and revision", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
    let listing = snapshot();
    await mockCapacity(page, { read: () => listing });
    const writes: Operation[] = [];
    const changedPast = { ...past, dc_capacity_mw: 128 };
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return writes.length === 1
            ? route.abort("failed")
            : route.fulfill({
                  status: 200,
                  json: snapshot([{ ...changedPast, state: "current" }], 5),
              });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.remove.click();
    const confirmation = form.capacity.getByRole("region", {
        name: "Delete this change?",
    });
    await confirmation
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(confirmation.getByText(/Outcome unknown/)).toBeVisible();
    const sendAgain = confirmation.getByRole("button", {
        name: "Send again",
        exact: true,
    });
    await expect(sendAgain).toBeVisible();
    listing = snapshot([current, changedPast], 4);
    await page.clock.fastForward(120_000);
    await expect(
        form.capacity.getByText(
            "Export limit 93.01 MW · Panel power (DC) 128 MWp",
            { exact: true },
        ),
    ).toBeVisible();
    await sendAgain.click();
    await expect(form.capacity.getByRole("status")).toHaveText("Deleted.");
    await expect(form.capacity.getByText("Since 8 March 2026")).toHaveCount(0);
    expect(writes).toEqual([
        { operation: "delete", revision: 3, entry: 2 },
        { operation: "delete", revision: 3, entry: 2 },
    ]);
});

for (const role of ["viewer", "admin"] as const) {
    test(`capacity and technical details are plain text for a ${role === "viewer" ? "viewer" : "blocked administrator"}`, async ({
        page,
    }) => {
        await mockCapacity(page, { role, blocked: role === "admin" });
        const form = await openCapacity(page);
        await expect(form.capacity).toContainText("Since 8 March 2026");
        await expect(form.capacity.getByRole("button")).toHaveCount(0);
        await expect(
            page.getByText("48W0000000001234", { exact: true }),
        ).toBeVisible();
        await expect(page.getByLabel("Plant name")).toHaveCount(0);
        await expect(
            page.getByText("1 October 2025", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Save technical details" }),
        ).toHaveCount(0);
    });
}

test("technical details revise the declaration and keep typed dates and mounting on a conflict", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-10T21:30:00Z"));
    await mockCapacity(page);
    const writes: unknown[] = [];
    await page.route("**/plants/21/", (route) => {
        const body = route.request().postDataJSON();
        writes.push(body);
        const saved = snapshot();
        if (writes.length === 3)
            return route.fulfill({
                json: {
                    ...saved,
                    parameters_revision: 3,
                    parameters: {
                        ...saved.parameters,
                        inverter_capacity_mw: null,
                    },
                },
            });
        return writes.length === 1
            ? route.fulfill({
                  status: 400,
                  json: errorBody("invalid_request", refusal, {
                      fields: {
                          production_start:
                              "Choose 23 October 2025 or an earlier day.",
                      },
                  }),
              })
            : route.fulfill({
                  status: 409,
                  json: {
                      ...errorBody("plant_parameters_changed", refusal),
                      current: {
                          ...saved,
                          parameters_revision: 2,
                          parameters: {
                              ...saved.parameters,
                              production_start: "2025-10-03",
                              inverter_capacity_mw: 5,
                          },
                      },
                  },
              });
    });
    await page.goto(settings);
    const details = page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Technical details",
            exact: true,
        }),
    });
    const date = details.getByLabel("Production start date");
    const fixed = details.getByLabel("On the ground, fixed", { exact: true });
    await expect(date).toHaveAttribute("max", "2026-12-11");
    await expect(details.getByLabel("Panel power (DC, MWp)")).toHaveCount(0);
    await expect(details.getByLabel(/^Grid export limit/)).toHaveCount(0);
    await date.fill("2025-10-24");
    await fixed.check();
    const save = details.getByRole("button", {
        name: "Save technical details",
    });
    await save.click();
    await expect(
        details.getByText("Choose 23 October 2025 or an earlier day.", {
            exact: true,
        }),
    ).toBeVisible();
    await date.fill("2025-10-02");
    await save.click();
    await expect(details.getByText(/Someone else changed these/)).toBeVisible();
    await expect(date).toHaveValue("2025-10-02");
    await expect(fixed).toBeChecked();
    expect(writes[1]).toEqual({
        name: "East array",
        inverter_capacity_mw: 4,
        measurement_basis: "net_export",
        mounting_type: "fixed",
        production_start: "2025-10-02",
        expected_revision: 1,
    });
    const inverter = details.getByLabel("Inverter capacity (MW AC, optional)");
    await inverter.fill("4,2.5");
    await save.click();
    await expect(inverter.and(page.locator(":invalid"))).toHaveCount(1);
    expect(writes).toHaveLength(2);
    await inverter.fill("");
    await save.click();
    await expect(details.getByText("Saved.", { exact: true })).toBeVisible();
    expect(writes[2]).toMatchObject({
        inverter_capacity_mw: null,
        expected_revision: 2,
    });
});

test("a location change sends coordinates and shows the server's latitude refusal", async ({
    page,
}) => {
    await mockCapacity(page);
    const bodies: unknown[] = [];
    const message =
        "Forecasts are not yet available for plants at this location.";
    await page.route("**/location-change-requests/", (route) => {
        if (route.request().method() === "GET")
            return route.fulfill({ json: paged([]) });
        bodies.push(route.request().postDataJSON());
        return route.fulfill({
            status: 400,
            json: errorBody("invalid_request", refusal, {
                fields: { latitude: message },
            }),
        });
    });
    await page.goto(settings);
    await page.getByRole("button", { name: "Change", exact: true }).click();
    const latitude = page.getByLabel(/^Latitude/);
    await expect(latitude).toBeVisible();
    await expect
        .soft(
            page.getByText(
                "Forecasts continue here while the request waits; once the move is approved, the plant returns to review at the new location.",
            ),
        )
        .toBeVisible();
    await expect(page.getByLabel("Time zone")).toHaveCount(0);
    await latitude.fill("37");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.locator(".field-error").getByText(message)).toBeVisible();
    expect(bodies).toEqual([
        { latitude: 37, longitude: 30.7, expected_revision: 1, reason: "" },
    ]);
});

for (const role of [
    "viewer",
    "suspended administrator",
    "editing administrator",
] as const) {
    test(`the ${role} sees a pending request with the available actions`, async ({
        page,
    }) => {
        await mockCapacity(page, {
            role: role === "viewer" ? "viewer" : "admin",
            blocked: role === "suspended administrator",
        });
        await page.route("**/location-change-requests/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        id: 1,
                        status: "pending",
                        latitude: 37,
                        longitude: 31,
                        reason: "Move",
                    },
                ]),
            }),
        );
        await page.goto(settings);
        await expect(page.getByText(/Location 36\.9°, 30\.7°/)).toBeVisible();
        await expect
            .soft(page.getByRole("button", { name: "Change", exact: true }))
            .toHaveCount(0);
        await expect
            .soft(page.getByText("Requested location: 37°, 31°"))
            .toBeVisible();
        await expect
            .soft(page.getByText("In review", { exact: true }))
            .toBeVisible();
        const withdraw = page.getByRole("button", {
            name: "Withdraw",
            exact: true,
        });
        if (role === "editing administrator")
            await expect(withdraw).toBeVisible();
        else await expect(withdraw).toHaveCount(0);
        await expect(page.getByLabel(/^Latitude/)).toHaveCount(0);
    });
}

test("a suspended administrator with no pending request reads Location without a form", async ({
    page,
}) => {
    await mockCapacity(page, { blocked: true });
    await page.goto(settings);
    await expect(page.getByText("Location 36.9°, 30.7°")).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Change", exact: true }),
    ).toHaveCount(0);
    await expect(page.getByLabel(/^Latitude/)).toHaveCount(0);
});

test("Turkish capacity and Location inputs prefill editable decimal commas", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-10T12:00:00Z"));
    await mockCapacity(page, { language: "tr" });
    await page.goto(settings);
    await page.getByRole("button", { name: "Değişiklik ekle" }).click();
    await expect
        .soft(page.getByLabel("Panel gücü (DC, MWp)"))
        .toHaveValue("130,48");
    await expect(page.getByLabel("Şebekeye veriş sınırı (AC, MW)")).toHaveValue(
        "100",
    );
    await page.getByRole("button", { name: "Değiştir", exact: true }).click();
    await expect.soft(page.getByLabel(/^Enlem/)).toHaveValue("36,9000");
    await expect.soft(page.getByLabel(/^Boylam/)).toHaveValue("30,7000");
});

test("the portfolio takes panel capacity from the current row", async ({
    page,
}) => {
    await mockCapacity(page, {
        language: "tr",
        rows: [planned, current, past],
    });
    await page.goto("/app/");
    await expect(page.getByRole("link", { name: /East array/ })).toContainText(
        "130,48 MWp",
    );
});

test("the technical details download contains the current capacities and the declared facts", async ({
    page,
}) => {
    await mockCapacity(page);
    await page.goto(settings);
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download technical details (Excel)" })
        .click();
    const record = await downloadedPairs(await download);
    expect(Object.keys(record).join(" ")).not.toMatch(/tilt|azimuth/i);
    expect(record).toMatchObject({
        "Panel power (DC, MWp)": 130.48,
        "Inverter capacity (MW AC)": 4,
        "Grid export limit (MW)": 100,
        "Production start date": "2025-10-01",
        "EIC code": "48W0000000001234",
    });
});

test("the outage panel ceiling follows the capacity in force on the plant-local first day", async ({
    page,
}) => {
    await mockCapacity(page);
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.route("**/api/**/outage-candidates/", (route) =>
        route.fulfill({
            json: answer("OutageCandidatePage", {
                ...paged([]),
            }),
        }),
    );
    await page.goto("/app/w/1/plants/11/outages/");
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "reduced_capacity").check();
    const start = page.getByLabel("Start", { exact: true });
    const panels = page.getByLabel("Panel capacity still in service (MWp)");
    await start.fill("2025-11-01T00:00");
    await expect(panels).toHaveAttribute("max", "121.08");
    await start.fill("2026-12-10T00:00");
    await expect(panels).toHaveAttribute("max", "130.48");
});

test("editing a resolved outage from an older configuration keeps its dated panel ceiling", async ({
    page,
}) => {
    await mockCapacity(page);
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({
            json: paged([
                answer("IncidentOutput", {
                    id: 51,
                    revision: 1,
                    kind: "inverter",
                    status: "resolved",
                    title: "Past inverter outage",
                    starts_at: "2025-11-01T09:00:00Z",
                    ends_at: "2025-11-01T10:00:00Z",
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 100,
                    declared_configuration_id: 30,
                }),
            ]),
        }),
    );
    await page.route("**/api/**/outage-candidates/", (route) =>
        route.fulfill({
            json: answer("OutageCandidatePage", {
                ...paged([]),
            }),
        }),
    );
    await page.goto("/app/w/1/plants/11/outages/");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    const panels = editor.getByLabel("Panel capacity still in service (MWp)");
    await expect(panels).toHaveAttribute("max", "121.08");
    await expect(editor.getByLabel(/Inverter capacity|exported/)).toHaveCount(
        0,
    );
});

test("the capacity editor spaces its actions and shows programmatic row focus on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockCapacity(page);
    await page.route("**/plants/21/capacity/", (route) =>
        route.fulfill({ json: snapshot([current, added, past], 4) }),
    );
    const form = await openCapacity(page);
    await form.add.click();
    await form.date.fill("2026-03-08");
    const duplicate = form.capacity.getByRole("button", {
        name: "Correct this day's change",
    });
    const limitLabel = form.capacity.getByText("Grid export limit (AC, MW)", {
        exact: true,
    });
    const bottom = await duplicate.evaluate(
        (button) => button.getBoundingClientRect().bottom,
    );
    const top = await limitLabel.evaluate(
        (label) => label.getBoundingClientRect().top,
    );
    expect.soft(top - bottom).toBeGreaterThanOrEqual(12);
    await form.date.fill("2025-11-01");
    await form.limit.fill("95");
    await form.save.click();
    const receipt = form.capacity.getByRole("status");
    await expect(receipt).toHaveText("Saved.");
    expect
        .soft(
            await receipt.evaluate((node) =>
                parseFloat(getComputedStyle(node).marginBottom),
            ),
        )
        .toBeGreaterThan(0);
    const saved = form.row(/1 November 2025/);
    await expect(saved).toBeFocused();
    expect(
        await saved.evaluate((node) => getComputedStyle(node).outlineWidth),
    ).toBe("3px");
});

const counted: Row = { ...current, inverter_station_count: 28 };

for (const { language, heading, line } of [
    {
        language: "en",
        heading: "Capacity (DC / AC)",
        line: "Export limit 100 MW · Panel power (DC) 130.48 MWp · 28 inverter stations",
    },
    {
        language: "tr",
        heading: "Kurulu güç (DC / AC)",
        line: "Şebekeye veriş sınırı 100 MW · Panel gücü (DC) 130,48 MWp · 28 inverter istasyonu",
    },
] as const) {
    test(`a row shows its station count on a phone in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 360, height: 800 });
        await mockCapacity(page, { language, rows: [counted, past] });
        await page.goto(settings);
        const capacity = page.locator("section").filter({
            has: page.getByRole("heading", { name: heading, exact: true }),
        });
        await expect(capacity.getByText(line, { exact: true })).toBeVisible();
        await expect(
            capacity.getByText(/inverter (stations?|istasyonu)/),
        ).toHaveCount(1);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(360);
    });
}

test("correcting the export limit of a row sends its station count back unchanged", async ({
    page,
}) => {
    await mockCapacity(page, { rows: [counted, past] });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({
            json: snapshot([{ ...counted, export_limit_mw: 96 }, past], 4),
        });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await expect(form.stations).toHaveValue("28");
    await form.limit.fill("96");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes).toEqual([
        {
            operation: "correct",
            revision: 3,
            entry: 2,
            first_day: "2026-03-08",
            export_limit_mw: 96,
            dc_capacity_mw: 130.48,
            inverter_station_count: 28,
        },
    ]);
});

test("clearing the station count of a row sends it as not declared", async ({
    page,
}) => {
    await mockCapacity(page, { rows: [counted, past] });
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({ json: snapshot([current, past], 4) });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await form.stations.fill("");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes).toEqual([
        {
            operation: "correct",
            revision: 3,
            entry: 2,
            first_day: "2026-03-08",
            export_limit_mw: 100,
            dc_capacity_mw: 130.48,
            inverter_station_count: null,
        },
    ]);
});

for (const { before, result } of [
    {
        before: 20,
        result: "From 8 March 2026: export limit 100 MW · Panel power (DC) 130.48 MWp · 20 inverter stations.",
    },
    {
        before: null,
        result: "From 8 March 2026: export limit 100 MW · Panel power (DC) 130.48 MWp.",
    },
]) {
    test(`deleting a row that changed only the station count shows the count that continues (${before ?? "none"})`, async ({
        page,
    }) => {
        const earlier: Row = {
            ...past,
            export_limit_mw: 100,
            dc_capacity_mw: 130.48,
            inverter_station_count: before,
        };
        await mockCapacity(page, { rows: [counted, earlier] });
        const form = await openCapacity(page);
        await form.row(/Since 8 March 2026/).click();
        await form.remove.click();
        await expect(
            form.capacity.getByRole("region", { name: "Delete this change?" }),
        ).toContainText(result);
    });
}

test("a station count must be a whole number from 1 to 100 before it is sent", async ({
    page,
}) => {
    await mockCapacity(page);
    const writes: Operation[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({ json: snapshot([counted, past], 4) });
    });
    const form = await openCapacity(page);
    await form.row(/Since 8 March 2026/).click();
    await expect(form.stations).toHaveValue("");
    for (const text of ["2.5", "0", "101", "text"]) {
        await form.stations.fill(text);
        await form.save.click();
        await expect(form.stations).toHaveJSProperty(
            "validationMessage",
            "Enter a whole number from 1 to 100.",
        );
        await expect(form.stations).toHaveAttribute("aria-invalid", "true");
        await expect(form.stations).toHaveAccessibleDescription(
            "Enter a whole number from 1 to 100.",
        );
    }
    expect(writes).toEqual([]);
    await form.stations.fill("28");
    await expect(form.stations).not.toHaveAttribute("aria-invalid");
    await expect(form.stations).toHaveAccessibleDescription("");
    await form.save.click();
    await expect(savedReceipt(form)).toBeVisible();
    expect(writes).toEqual([
        {
            operation: "correct",
            revision: 3,
            entry: 2,
            first_day: "2026-03-08",
            export_limit_mw: 100,
            dc_capacity_mw: 130.48,
            inverter_station_count: 28,
        },
    ]);
});

test("read-only technical details use the Turkish inverter wording", async ({
    page,
}) => {
    await mockCapacity(page, { role: "viewer", language: "tr" });
    await page.goto(settings);
    await expect(
        page.getByText("İnverter gücü", { exact: true }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`unknown export limit is editable in CapacityEditor, pending page shows positive-below-AC and role-gated missing-AC notices (${language})`, async ({
        page,
    }) => {
        const unknownRow: Row = {
            ...current,
            export_limit_mw: null,
            inverter_capacity_mw: null,
        };
        let currentRows: Row[] = [unknownRow];
        let currentReason: Parameters<typeof reasonFor>[0] | null =
            "export_limit_not_known";
        let currentBasis: Schemas["PlantParametersOutput"]["measurement_basis"] =
            "net_export";
        let role: "admin" | "viewer" = "admin";
        let supportVisitEditing: boolean | undefined;

        const account = await mockApi(page);
        account.current = accountWith({ language_preference: language });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    ...sessionIdentity(account.current),
                    language,
                    ...(supportVisitEditing !== undefined
                        ? {
                              support: {
                                  visit_id: 5,
                                  tenant_id: 1,
                                  workspace: "Sunfield Energy",
                                  editing: supportVisitEditing,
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
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status: "pending",
                        plant: {
                            ...snapshot(currentRows),
                            current_configuration: null,
                            parameters: {
                                inverter_capacity_mw:
                                    currentRows[0]?.inverter_capacity_mw ??
                                    null,
                                measurement_basis: currentBasis,
                                mounting_type: "tracking",
                                forecast_reasons: currentReason
                                    ? [
                                          reasonFor(
                                              currentReason,
                                              currentRows.find(
                                                  (r) => r.state === "current",
                                              )?.first_day ?? "2025-10-01",
                                              {
                                                  actor: "workspace_admin",
                                                  missing_field:
                                                      currentReason ===
                                                      "export_limit_not_known"
                                                          ? "export_limit"
                                                          : "inverter_capacity",
                                              },
                                          ),
                                      ]
                                    : [],
                                production_start: "2025-10-01",
                            },
                        },
                        reminder: null,
                    },
                ]),
            }),
        );

        const capWrites: Operation[] = [];
        await page.route("**/plants/21/capacity/", (route) => {
            const body = route.request().postDataJSON() as Operation;
            capWrites.push(body);
            currentRows = [
                {
                    ...unknownRow,
                    export_limit_mw: body.export_limit_mw ?? null,
                },
            ];
            currentReason = null;
            return route.fulfill({
                json: {
                    ...snapshot(currentRows, 4),
                    current_configuration: null,
                    parameters: {
                        inverter_capacity_mw: null,
                        measurement_basis: currentBasis,
                        mounting_type: "tracking",
                        forecast_reasons: [],
                        production_start: "2025-10-01",
                    },
                },
            });
        });

        // (a) Pending page shows Settings guidance for unknown limit (no "tell support"),
        //     and Settings CapacityEditor allows replacing null with a positive value.
        await page.goto("/app/w/1/plants/11/");
        await expect(
            page.getByText(
                tr
                    ? "Şebekeye veriş sınırı girilene kadar tahmin yapılamaz."
                    : "No forecasts until you enter the grid export limit.",
            ),
        ).toBeVisible();

        await page.goto(settings);
        // Settings unknown export limit notice: asks writer to enter the limit, names workspace admin for read-only.
        await expect(
            page.getByText(
                tr
                    ? "Tahmin için Ayarlar → Teknik bilgiler bölümünden şebekeye veriş sınırını girin."
                    : "Enter the grid export limit in Settings → Technical details to get forecasts.",
                { exact: true },
            ),
        ).toBeVisible();
        role = "viewer";
        await page.goto(settings);
        await expect(
            page.getByText(
                tr
                    ? "Çalışma alanı yöneticisi şebekeye veriş sınırını girene kadar tahminler bekler."
                    : "Forecasts wait until the workspace administrator enters the grid export limit.",
                { exact: true },
            ),
        ).toBeVisible();
        role = "admin";
        await page.goto(settings);
        // (c) Settings tracker labels and mailto link.
        const details = page.locator("main details").first();
        await details.locator("summary").click();
        await expect(details).toContainText(
            tr ? "Zemin kaplama oranı" : "Ground coverage ratio",
        );
        await expect(details).toContainText(tr ? "kuzey-güney" : "north-south");
        await expect(
            page.locator('a[href="mailto:info@pyracast.app"]'),
        ).toBeVisible();

        const capacity = page.locator("section").filter({
            has: page.getByRole("heading", {
                name: tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
                exact: true,
            }),
        });
        await capacity.getByRole("button", { name: /MWp/ }).click();
        const limitInput = capacity.locator('input[name="export_limit_mw"]');
        await expect(limitInput).toBeVisible();
        await expect(limitInput).toHaveValue("");
        await limitInput.fill("2.5");
        await capacity
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        await expect(capacity.locator(".capacity-receipt")).toHaveText(
            tr ? "Kaydedildi." : "Saved.",
        );
        await expect(
            capacity.getByRole("button", {
                name: tr
                    ? /Şebekeye veriş sınırı 2,5\s*MW/
                    : /Export limit 2\.5\s*MW/,
            }),
        ).toBeVisible();
        expect(capWrites).toHaveLength(1);
        expect(capWrites[0]?.export_limit_mw).toBe(2.5);

        // (b) Positive export limit below inverter capacity shows main's export_limit_below_inverter_capacity notice.
        currentBasis = "ac_generation";
        currentRows = [
            { ...current, export_limit_mw: 1.0, inverter_capacity_mw: 1.2 },
        ];
        currentReason = "export_limit_below_inverter_capacity";
        await page.goto("/app/w/1/plants/11/");
        await expect(
            page.getByText(
                tr
                    ? "8 Mart 2026 tarihinden itibaren: Şebekeye veriş sınırı inverter gücünün altında olan santraller için tahmin yapılmıyor. Bu sınırı uygulayan bir cihaz yoksa sınırı Ayarlar → Teknik bilgiler bölümünden silin."
                    : "From 8 March 2026: No forecast is made for plants whose grid export limit is below the inverter capacity. If no device applies this limit, clear it in Settings → Technical details.",
                { exact: true },
            ),
        ).toBeVisible();

        // (d) Missing inverter capacity on pending page selects via useWorkspaceCapabilities().write.
        currentRows = [
            { ...current, export_limit_mw: null, inverter_capacity_mw: null },
        ];
        currentReason = "missing_inverter_capacity";
        const actionable = tr
            ? "Tahmin için Ayarlar → Teknik bilgiler bölümünden inverter gücünü girin."
            : "Enter the inverter capacity in Settings → Technical details to get forecasts.";
        const readonly = tr
            ? "Çalışma alanı yöneticisi inverter gücünü girene kadar tahminler bekler."
            : "Forecasts wait until the workspace administrator enters the inverter capacity.";

        for (const scenario of [
            {
                nextRole: "admin" as const,
                visitEdit: undefined,
                want: actionable,
            },
            {
                nextRole: "viewer" as const,
                visitEdit: undefined,
                want: readonly,
            },
            { nextRole: "admin" as const, visitEdit: false, want: readonly },
            { nextRole: "admin" as const, visitEdit: true, want: actionable },
        ]) {
            role = scenario.nextRole;
            supportVisitEditing = scenario.visitEdit;
            await page.goto("/app/w/1/plants/11/");
            await expect(
                page.getByText(
                    tr
                        ? `8 Mart 2026 tarihinden itibaren: ${scenario.want}`
                        : `From 8 March 2026: ${scenario.want}`,
                    { exact: true },
                ),
            ).toBeVisible();
        }
    });

    test(`settings capacity resolves null export limit to unknown-limit guidance only on net_export (${language})`, async ({
        page,
    }) => {
        const unknownRow: Row = {
            ...current,
            export_limit_mw: null,
            inverter_capacity_mw: 1.2,
        };
        let currentBasis: Schemas["PlantParametersOutput"]["measurement_basis"] =
            "ac_generation";
        let role: "admin" | "viewer" = "admin";
        let supportVisitEditing: boolean | undefined;

        const account = await mockApi(page);
        await page.route("**/api/session/", (route) => {
            const support = supportVisitEditing !== undefined;
            account.current = accountWith({
                language_preference: language,
                is_platform_account: support,
                can_admin: support,
            });
            return route.fulfill({
                json: {
                    ...sessionIdentity(account.current),
                    language,
                    ...(support
                        ? {
                              support: {
                                  visit_id: 5,
                                  tenant_id: 1,
                                  workspace: "Sunfield Energy",
                                  editing: supportVisitEditing,
                                  ends_at: "2099-01-01T00:00:00Z",
                              },
                          }
                        : {}),
                },
            });
        });
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status: "pending",
                        plant: {
                            ...snapshot([unknownRow]),
                            current_configuration: null,
                            parameters: {
                                inverter_capacity_mw: 1.2,
                                measurement_basis: currentBasis,
                                mounting_type: "tracking",
                                forecast_reasons: [
                                    reasonFor(
                                        currentBasis === "net_export"
                                            ? "export_limit_not_known"
                                            : "export_limit_below_inverter_capacity",
                                        unknownRow.first_day,
                                        { actor: "workspace_admin" },
                                    ),
                                ],
                                production_start: "2025-10-01",
                            },
                        },
                        reminder: null,
                    },
                ]),
            }),
        );

        const genericUnsupported = tr
            ? "Şebekeye veriş sınırı inverter gücünün altında olan santraller için tahmin yapılmıyor."
            : "No forecast is made for plants whose grid export limit is below the inverter capacity.";
        const clearLimit = tr
            ? "Bu sınırı uygulayan bir cihaz yoksa sınırı Ayarlar → Teknik bilgiler bölümünden silin."
            : "If no device applies this limit, clear it in Settings → Technical details.";
        const actionableUnknown = tr
            ? "Tahmin için Ayarlar → Teknik bilgiler bölümünden şebekeye veriş sınırını girin."
            : "Enter the grid export limit in Settings → Technical details to get forecasts.";
        const readonlyUnknown = tr
            ? "Çalışma alanı yöneticisi şebekeye veriş sınırını girene kadar tahminler bekler."
            : "Forecasts wait until the workspace administrator enters the grid export limit.";

        const scenarios = [
            { nextRole: "admin" as const, visitEdit: undefined },
            { nextRole: "viewer" as const, visitEdit: undefined },
            { nextRole: "admin" as const, visitEdit: false },
            { nextRole: "admin" as const, visitEdit: true },
        ];

        currentBasis = "ac_generation";
        for (const scenario of scenarios) {
            role = scenario.nextRole;
            supportVisitEditing = scenario.visitEdit;
            await page.goto(settings);
            const canWrite =
                scenario.nextRole === "admin" && scenario.visitEdit !== false;
            await expect(
                page.getByText(
                    canWrite
                        ? `${genericUnsupported} ${clearLimit}`
                        : genericUnsupported,
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(page.getByText(actionableUnknown)).toHaveCount(0);
            await expect(page.getByText(readonlyUnknown)).toHaveCount(0);
        }

        currentBasis = "net_export";
        for (const scenario of scenarios) {
            role = scenario.nextRole;
            supportVisitEditing = scenario.visitEdit;
            const canWrite =
                scenario.nextRole === "admin" && scenario.visitEdit !== false;
            await page.goto(settings);
            await expect(
                page.getByText(canWrite ? actionableUnknown : readonlyUnknown, {
                    exact: true,
                }),
            ).toBeVisible();
            await expect(page.getByText(genericUnsupported)).toHaveCount(0);
        }
    });
}

for (const { language, role, words } of [
    {
        language: "en",
        role: "admin",
        words: "Production is higher than the plant's details allow. Check the panel power (DC), panel direction, meter point and the unit of the production values.",
    },
    {
        language: "tr",
        role: "viewer",
        words: "Üretim, santral bilgilerine göre fazla yüksek. Çalışma alanı yöneticisinin panel gücünü (DC), panel yönünü, ölçüm noktasını ve üretim değerlerinin birimini kontrol etmesi gerekiyor.",
    },
] as const)
    test(`technical details say what to check when production is too high (${role}, ${language})`, async ({
        page,
    }) => {
        const site = snapshot();
        let reasons = [reasonFor("production_above_power", null)];
        await mockCapacity(page, {
            role,
            language,
            read: () => ({
                ...site,
                parameters: { ...site.parameters, forecast_reasons: reasons },
            }),
        });
        await page.goto(settings);
        const notice = page.getByText(words, { exact: true });
        await expect(notice).toBeVisible();
        reasons = [];
        await page.reload();
        await expect(page.locator(".capacity-panel")).toBeVisible();
        await expect(notice).toHaveCount(0);
    });

test("capacity warnings stay with their dated row", async ({ page }) => {
    const site = snapshot([current, { ...past, export_limit_mw: null }]);
    await mockCapacity(page, {
        read: () => ({
            ...site,
            parameters: {
                ...site.parameters,
                forecast_reasons: [
                    reasonFor("export_limit_not_known", past.first_day),
                    reasonFor("undeclared_array_direction", past.first_day),
                ],
            },
        }),
    });
    await openCapacity(page);
    const warnings = page.locator(
        ".capacity-rows .capacity-layout-forecast-notice",
    );
    await expect(warnings).toHaveText([
        "Enter the grid export limit in Settings → Technical details to get forecasts.",
        "Forecasts wait until Pyracast records the direction your fixed panels face.",
    ]);
    await expect(
        page
            .locator(".capacity-row + .capacity-layout-forecast-notice")
            .first()
            .locator("xpath=preceding-sibling::*[1]"),
    ).toContainText("2025");
});

test("capacity keeps past and current blockers under the corresponding dates", async ({
    page,
}) => {
    const site = snapshot([
        { ...current, export_limit_mw: 0 },
        { ...past, export_limit_mw: null },
    ]);
    await mockCapacity(page, {
        read: () => ({
            ...site,
            parameters: {
                ...site.parameters,
                forecast_reasons: [
                    reasonFor("export_limit_not_known", past.first_day),
                    reasonFor("export_limit_zero", current.first_day),
                ],
            },
        }),
    });
    await openCapacity(page);
    const warnings = page.locator(
        ".capacity-rows .capacity-layout-forecast-notice",
    );
    await expect(warnings).toHaveCount(2);
    await expect(
        page.locator(".capacity-row + .capacity-layout-forecast-notice"),
    ).toHaveText(
        "Enter the grid export limit in Settings → Technical details to get forecasts.",
    );
    await expect(
        warnings.filter({
            hasText:
                "No forecast is made for plants with a grid export limit of zero.",
        }),
    ).toHaveCount(1);
});

for (const language of ["en", "tr"] as const) {
    test(`licensed plant names export limit in MWe (AC) with licence hint and panel power in MWp (DC) (${language})`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const licensedSite = snapshot([
            {
                ...current,
                export_limit_mw: 50,
                dc_capacity_mw: 60,
                inverter_station_count: 20,
            },
        ]);
        await mockCapacity(page, {
            language,
            read: () => ({
                ...licensedSite,
                display_units: {
                    ...licensedSite.display_units,
                    regime: "licensed",
                },
            }),
        });
        await page.goto(settings);
        const heading = tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)";
        const capacity = page.locator("section").filter({
            has: page.getByRole("heading", { name: heading, exact: true }),
        });
        const rowText = tr
            ? /Şebekeye veriş sınırı 50 MWe · Panel gücü \(DC\) 60 MWp · 20 inverter istasyonu/
            : /Export limit 50 MWe · Panel power \(DC\) 60 MWp · 20 inverter stations/;
        const rowButton = capacity.getByRole("button", { name: rowText });
        await expect(rowButton).toBeVisible();
        await rowButton.click();
        await expect(
            capacity.getByLabel(
                tr
                    ? "Şebekeye veriş sınırı (AC, MWe)"
                    : "Grid export limit (AC, MWe)",
                { exact: true },
            ),
        ).toHaveValue("50");
        await expect(capacity).toContainText(
            tr
                ? "Genellikle lisanstaki elektriksel güçtür."
                : "Usually the electrical power on the licence.",
        );
        await expect(
            capacity.getByLabel(
                tr ? "Panel gücü (DC, MWp)" : "Panel power (DC, MWp)",
                { exact: true },
            ),
        ).toHaveValue("60");
    });
}
