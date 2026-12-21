import {
    now,
    openPlant,
    serveImport,
    serveProduction,
    signIn,
} from "./support/plant-screens";
import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readFile } from "node:fs/promises";
import Papa from "papaparse";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
    licensed100MwUnits,
} from "./support/workspace";
import { errorBody } from "./support/errors";

type Saved = { id: number; energy: number; quality: string; source: string };
async function productionApi(page: Page, viewer = false) {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    if (viewer)
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Tenant", role: "viewer" }),
                ]),
            }),
        );
    const provider: (number | null)[] = Array.from({ length: 24 }, (_, hour) =>
        hour >= 7 && hour < 19 ? 1 : 0,
    );
    const saved = new Map<number, Saved>();
    const heads = new Map<number, number>();
    const writes: Record<string, unknown>[] = [];
    let id = 0;
    const state = {
        account,
        provider,
        saved,
        heads,
        writes,
        conflict: false,
        implausible: false,
        earlier: new Map<number, Record<string, unknown>[]>(),
        preMeter: new Map<number, number>(),
        connected: true,
        updateFailed: false,
        total: undefined as number | null | undefined,
    };
    await page.route("**/production-source/", (route) =>
        route.fulfill({
            json: {
                update_failed: state.updateFailed,
            },
        }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const url = new URL(route.request().url());
        const date = url.searchParams.get("start_date")!;
        const intervals = provider.map((energy, hour) => {
            const starts_at = `${date}T${String(hour).padStart(2, "0")}:00:00+03:00`;
            const ends_at = new Date(
                Date.parse(starts_at) + 3600000,
            ).toISOString();
            const observation = saved.get(hour);
            const preMeter = state.preMeter.get(hour);
            const fallback =
                preMeter !== undefined
                    ? {
                          energy_mwh: preMeter,
                          quality: "valid",
                          source: "operator",
                          source_kind: "manual",
                          provisional: false,
                          aggregated: false,
                      }
                    : energy === null
                      ? null
                      : {
                            energy_mwh: energy,
                            quality: "valid",
                            source: "epias",
                            source_kind: "settlement_injection",
                            provisional: false,
                            aggregated: false,
                        };
            return {
                starts_at,
                ends_at,
                revision_id: heads.get(hour) ?? null,
                observation: observation
                    ? {
                          id: observation.id,
                          energy_mwh: observation.energy,
                          quality: observation.quality,
                          source: observation.source,
                      }
                    : null,
                effective: observation
                    ? {
                          energy_mwh: observation.energy,
                          quality: observation.quality,
                          source: observation.source,
                          source_kind: "manual",
                          provisional: false,
                          aggregated: false,
                      }
                    : fallback,
                revert_effective: observation
                    ? {
                          intervals:
                              preMeter !== undefined
                                  ? [
                                        {
                                            starts_at,
                                            ends_at,
                                            energy_mwh: preMeter,
                                            quality: "valid",
                                            source_kind: "earlier_entered",
                                            provisional: false,
                                        },
                                    ]
                                  : energy === null
                                    ? []
                                    : [
                                          {
                                              starts_at,
                                              ends_at,
                                              energy_mwh: energy,
                                              quality: "valid",
                                              source_kind: "meter",
                                              provisional: false,
                                          },
                                      ],
                          token: `v1:hour-${hour}-${preMeter ?? energy ?? "none"}`,
                      }
                    : null,
                provider_originals:
                    energy === null
                        ? []
                        : [
                              {
                                  starts_at,
                                  ends_at,
                                  energy_mwh: energy,
                                  quality: "valid",
                                  source_kind: "settlement_injection",
                                  provisional: false,
                              },
                          ],
                other_basis_observations: state.earlier.get(hour) ?? [],
                can_edit: true,
                can_revert: Boolean(observation),
                edit_unavailable_reason: null,
            };
        });
        const complete = intervals.every((row) => row.effective != null);
        return route.fulfill({
            json: {
                timezone: region.timezone,
                plant_id: 21,
                configuration_id: 31,
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                available_start_date: "2026-01-01",
                available_end_date: date,
                days: [
                    {
                        date,
                        complete,
                        total_mwh:
                            state.total !== undefined
                                ? state.total
                                : complete
                                  ? intervals.reduce(
                                        (sum, row) =>
                                            sum +
                                            (row.effective?.energy_mwh ?? 0),
                                        0,
                                    )
                                  : null,
                        missing_count: intervals.filter(
                            (row) => row.effective == null,
                        ).length,
                    },
                ],
                intervals,
            },
        });
    });
    await page.route("**/production/changes/", async (route) => {
        const body = route.request().postDataJSON();
        writes.push(body);
        if (state.implausible && body.confirm_implausible !== true) {
            await route.fulfill({
                status: 400,
                json: errorBody(
                    "production_implausible",
                    "Production exceeds what the plant can produce.",
                ),
            });
            return;
        }
        if (state.conflict) {
            state.conflict = false;
            heads.set(8, 99);
            saved.set(8, {
                id: 99,
                energy: 4,
                quality: "valid",
                source: "meter",
            });
            await route.fulfill({
                status: 409,
                json: errorBody(
                    "production_revision_changed",
                    "Production changed. Reload the current values before saving.",
                ),
            });
            return;
        }
        for (const change of body.changes) {
            const hour = (new Date(change.starts_at).getUTCHours() + 3) % 24;
            expect(change.expected_revision_id).toBe(heads.get(hour) ?? null);
            heads.set(hour, ++id);
            if (change.action === "revert") saved.delete(hour);
            else
                saved.set(hour, {
                    id,
                    energy: change.energy / (body.unit === "kWh" ? 1000 : 1),
                    quality: change.quality,
                    source: change.source,
                });
        }
        await route.fulfill({
            json: {
                created: body.changes.length,
                existing: 0,
                count: body.changes.length,
                ids: [id],
            },
        });
    });
    return state;
}
async function openProduction(page: Page) {
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Actual production" }),
    ).toBeVisible();
}
const table = (page: Page) =>
    page.getByRole("table", { name: /Actual production values/ });
const row = (page: Page, interval: string) =>
    table(page)
        .getByRole("row")
        .filter({
            has: page.getByRole("rowheader", { name: interval, exact: true }),
        });

function oneInterval(energy: number) {
    return {
        configuration_id: 31,
        timezone: region.timezone,
        start_date: "2026-11-09",
        end_date: "2026-11-09",
        native_intervals: true,
        days: [{ date: "2026-11-09", total_mwh: null }],
        intervals: [
            {
                starts_at: "2026-11-09T08:00:00+03:00",
                ends_at: "2026-11-09T09:00:00+03:00",
                revision_id: null,
                observation: null,
                effective: {
                    energy_mwh: energy,
                    quality: "valid",
                    source: "epias",
                    source_kind: "settlement_injection",
                    aggregated: false,
                },
                provider_originals: [],
                other_basis_observations: [],
                can_edit: true,
                can_revert: false,
            },
        ],
    };
}

test("actual production defaults to generation hours and full day restores every zero and missing hour", async ({
    page,
}) => {
    const state = await productionApi(page, true);
    state.provider[8] = null;
    state.provider[10] = 0;
    state.connected = false;
    await openProduction(page);
    await expect(
        page.getByRole("button", { name: "Actual production", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    await expect(
        page.getByRole("button", { name: "Comparison", exact: true }),
    ).toBeVisible();
    const fullDay = page.getByRole("checkbox", { name: "Show full day" });
    await expect(fullDay).not.toBeChecked();
    await expect(table(page).getByRole("row")).toHaveCount(13);
    await expect(row(page, "00:00–01:00")).toHaveCount(0);
    await expect(row(page, "07:00–08:00")).toBeVisible();
    await expect(row(page, "18:00–19:00")).toBeVisible();
    await expect(row(page, "10:00–11:00").getByRole("cell").first()).toHaveText(
        "0.000",
    );
    await expect(
        row(page, "08:00–09:00").getByText("—", { exact: true }),
    ).toBeVisible();
    await fullDay.check();
    await expect(table(page).getByRole("row")).toHaveCount(25);
    await expect(row(page, "00:00–01:00").getByRole("cell").first()).toHaveText(
        "0.000",
    );
    await expect(
        row(page, "08:00–09:00").getByText("—", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Daily total: —")).toBeVisible();
    await expect(page.getByRole("button", { name: /^Edit / })).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Upload production file" }),
    ).toHaveCount(0);
    await expect(page.getByText(/^Meter:/)).toHaveCount(0);
    await fullDay.uncheck();
    await expect(table(page).getByRole("row")).toHaveCount(13);
    await expect(page.locator(".production-source")).toHaveCount(0);
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    expect((await download).suggestedFilename()).toMatch(
        /^pyracast-[a-z0-9-]+-2026-11-09-actual-production\.csv$/,
    );
    const records = Papa.parse<Record<string, string>>(
        await readFile(await (await download).path(), "utf8"),
        { header: true, skipEmptyLines: true },
    ).data;
    expect(records).toHaveLength(23);
    expect(records.map((record) => record.Start)).not.toContain(
        "2026-11-09T08:00:00+03:00",
    );
    expect(records[0]).toEqual({
        Start: "2026-11-09T00:00:00+03:00",
        End: "2026-11-09T01:00:00+03:00",
        "Actual (MWh)": "0",
        Status: "Normal",
        Source: "UEVM",
    });
});

test("full day exposes night corrections and keeps the filter fixed until the draft closes", async ({
    page,
}) => {
    const state = await productionApi(page);
    await openProduction(page);
    const fullDay = page.getByRole("checkbox", { name: "Show full day" });
    await fullDay.check();
    await page
        .getByRole("button", { name: "Edit 00:00–01:00", exact: true })
        .click();
    await expect(fullDay).toBeDisabled();
    await page
        .getByLabel("Actual production for 00:00–01:00 (MWh)")
        .fill("0.5");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(row(page, "00:00–01:00")).toContainText("0.5");
    await expect(fullDay).toBeEnabled();
    expect(state.writes[0]).toMatchObject({
        changes: [{ energy: 0.5 }],
    });
    await fullDay.uncheck();
    await expect(row(page, "00:00–01:00")).toContainText("Corrected");
    await expect(row(page, "19:00–20:00")).toHaveCount(0);
});

test("edits survive provider refresh and revert explicitly restores the latest provider value", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const state = await productionApi(page);
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    const input = page.getByLabel("Actual production for 08:00–09:00 (MWh)");
    await input.fill("2,5");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        row(page, "08:00–09:00").getByRole("cell").first(),
    ).toContainText("2.500 Corrected");
    await expect(row(page, "08:00–09:00")).not.toContainText("Entered");
    await expect(row(page, "08:00–09:00")).toContainText("Meter: 1.000");
    await expect(
        page.getByRole("button", { name: "Edit 08:00–09:00", exact: true }),
    ).toBeFocused();
    await expect(page.getByText(/^Meter:/)).toHaveCount(1);
    state.provider[8] = 3;
    await page.clock.fastForward(30_000);
    await expect(row(page, "08:00–09:00")).toContainText("Meter: 3.000");
    expect(state.saved.get(8)?.energy).toBe(2.5);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    const restore = page.getByRole("button", {
        name: "Remove entered value for 08:00–09:00",
        exact: true,
    });
    await expect(restore).toHaveText("Remove entered value");
    await expect(restore).toHaveAccessibleDescription(
        "When removed, the meter reading applies: 3.000\u00a0MWh.",
    );
    await expect(
        page.getByText(
            "When removed, the meter reading applies: 3.000\u00a0MWh.",
            {
                exact: true,
            },
        ),
    ).toBeVisible();
    await expect(
        page.getByText("When removed, no value remains for this interval.", {
            exact: true,
        }),
    ).toHaveCount(0);
    await restore.click();
    await expect(row(page, "08:00–09:00").getByRole("cell").first()).toHaveText(
        "3.000",
    );
    await expect(page.getByText(/^Meter:/)).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Edit 08:00–09:00", exact: true }),
    ).toBeFocused();
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await input.fill("0");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect
        .poll(() => state.writes[2])
        .toMatchObject({
            changes: [{ expected_revision_id: 2, energy: 0 }],
        });
    await expect(row(page, "08:00–09:00")).toContainText("Corrected");
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "Edit 08:00–09:00", exact: true }),
    ).toBeFocused();
});

test("generation filtering preserves native intervals and repeated local hours across daylight saving", async ({
    page,
}) => {
    await productionApi(page, true);
    const [template] = oneInterval(1).intervals;
    if (!template) throw new Error("The production fixture has no interval.");
    const intervals = [
        ["00:00:00+02:00", "01:30:00+02:00", 0],
        ["01:30:00+02:00", "02:00:00+02:00", 1],
        ["02:00:00+02:00", "02:00:00+01:00", 0],
        ["02:00:00+01:00", "02:30:00+01:00", null],
        ["02:30:00+01:00", "03:00:00+01:00", 1],
        ["03:00:00+01:00", "23:00:00+01:00", 0],
    ].map(([start, end, energy]) => ({
        ...template,
        starts_at: `2026-10-25T${start}`,
        ends_at: `2026-10-25T${end}`,
        effective:
            energy === null
                ? null
                : { ...template.effective, energy_mwh: energy },
    }));
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                ...oneInterval(1),
                timezone: "Europe/Berlin",
                start_date: "2026-10-25",
                end_date: "2026-10-25",
                intervals,
            },
        }),
    );
    await openProduction(page);
    await expect(table(page).getByRole("row")).toHaveCount(5);
    await expect(row(page, "02:00 (UTC+2)–02:00 (UTC+1)")).toContainText(
        "0.000",
    );
    await expect(row(page, "02:00 (UTC+1)–02:30 (UTC+1)")).toContainText("—");
    await page.getByRole("checkbox", { name: "Show full day" }).check();
    await expect(table(page).getByRole("row")).toHaveCount(7);
});

test("conflicting edits preserve attempted energy and require current values to be reviewed", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.conflict = true;
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    const input = page.getByLabel("Actual production for 08:00–09:00 (MWh)");
    await input.fill("2.5");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("alert").filter({ hasText: "Production changed." }),
    ).toBeVisible();
    await expect(input).toHaveValue("2.5");
    await expect(
        page.getByRole("button", { name: "Save", exact: true }),
    ).toBeDisabled();
    await page.getByRole("button", { name: "Reload current values" }).click();
    await expect(input).toHaveValue("2.5");
    await expect(row(page, "08:00–09:00")).toContainText("4");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    expect(state.writes[1]).toMatchObject({
        changes: [{ expected_revision_id: 99, energy: 2.5 }],
    });
});

test("an implausible value is saved only after the administrator confirms it", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.implausible = true;
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2500");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Production exceeds what the plant" }),
    ).toBeVisible();
    expect(state.writes[0]).toMatchObject({
        confirm_implausible: false,
        changes: [{ energy: 2500 }],
    });
    await page
        .getByRole("button", { name: "Save anyway", exact: true })
        .click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    expect(state.writes[1]).toMatchObject({
        confirm_implausible: true,
        changes: [{ energy: 2500 }],
    });
    await expect(row(page, "08:00–09:00")).toContainText("2,500");
});

test("corrections recorded under another measurement basis stay beside the intervals they overlap", async ({
    page,
}) => {
    const state = await productionApi(page, true);
    const otherBasis = (
        id: number,
        start: string,
        end: string,
        energy: number,
    ) => ({
        id,
        configuration_id: 30,
        measurement_basis: "ac_generation",
        starts_at: `2026-11-09T${start}:00+03:00`,
        ends_at: `2026-11-09T${end}:00+03:00`,
        energy_mwh: energy,
        quality: "valid",
        source: "meter",
    });
    state.earlier.set(8, [otherBasis(5, "08:00", "08:30", 0.25)]);
    state.earlier.set(9, [otherBasis(6, "09:00", "10:00", 0.5)]);
    await openProduction(page);
    await expect(row(page, "08:00–09:00")).toContainText(
        "Inverter output, 08:00–08:30: 0.250 MWh",
    );
    await expect(row(page, "09:00–10:00")).toContainText(
        "Inverter output: 0.500 MWh",
    );
    await expect(row(page, "10:00–11:00")).not.toContainText("Inverter output");
});

test("manual-only days distinguish absent production from a measured all-zero day", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const state = await productionApi(page);
    state.provider.fill(null);
    state.connected = false;
    await openProduction(page);
    await expect(
        page.getByText("No production values for this day.", { exact: true }),
    ).toBeVisible();
    await expect(table(page).getByRole("row")).toHaveCount(25);
    await expect(
        page.getByText("Daily total: 0.00 MWh", { exact: true }),
    ).toHaveCount(0);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page.getByLabel("Actual production for 08:00–09:00 (MWh)").fill("0");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(row(page, "08:00–09:00").getByRole("cell").first()).toHaveText(
        "0.000 Entered",
    );
    await expect(row(page, "08:00–09:00")).not.toContainText("Corrected");
    await expect(row(page, "08:00–09:00")).not.toContainText("Meter:");
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    const remove = page.getByRole("button", {
        name: "Remove entered value for 08:00–09:00",
        exact: true,
    });
    await expect(remove).toHaveText("Remove entered value");
    await expect(remove).toHaveAccessibleDescription(
        "When removed, no value remains for this interval.",
    );
    await expect(
        page.getByText("When removed, no value remains for this interval.", {
            exact: true,
        }),
    ).toBeVisible();
    await remove.click();
    await expect(
        page.getByText("Entered value removed.", { exact: true }),
    ).toBeVisible();
    await expect(
        row(page, "08:00–09:00").getByText("—", { exact: true }),
    ).toBeVisible();
    state.provider.fill(0);
    await page.clock.fastForward(30_000);
    await expect(
        page.getByText("Daily total: 0.00 MWh", { exact: true }),
    ).toBeVisible();
    await expect(table(page).getByRole("row")).toHaveCount(25);
});

test("reloading a conflict preserves the draft when the native interval disappeared", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.conflict = true;
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("alert").filter({ hasText: "Production changed." }),
    ).toBeVisible();
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                configuration_id: 31,
                timezone: region.timezone,
                start_date: "2026-11-09",
                end_date: "2026-11-09",
                native_intervals: true,
                days: [{ date: "2026-11-09", total_mwh: null }],
                intervals: [
                    {
                        starts_at: "2026-11-09T09:00:00+03:00",
                        ends_at: "2026-11-09T10:00:00+03:00",
                        revision_id: null,
                        observation: null,
                        effective: {
                            energy_mwh: 1,
                            quality: "valid",
                            source: "epias",
                            source_kind: "settlement_injection",
                        },
                        provider_originals: [],
                        other_basis_observations: [],
                        can_edit: true,
                        can_revert: false,
                    },
                ],
            },
        }),
    );
    await page.getByRole("button", { name: "Reload current values" }).click();
    await expect(
        page.getByLabel("Your value for 9 Nov 2026, 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    await expect(
        page.getByRole("alert").filter({
            hasText: "This interval changed and can no longer be edited.",
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Save", exact: true }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(
        page.getByRole("group", { name: "Actual production values" }),
    ).toBeFocused();
    await page
        .getByRole("button", { name: "Edit 09:00–10:00", exact: true })
        .click();
    await expect(
        page.getByLabel("Actual production for 09:00–10:00 (MWh)"),
    ).toHaveValue("1.000");
});

test("importing a different native interval preserves an open draft for recovery", async ({
    page,
}) => {
    const state = await productionApi(page);
    let imported = false;
    await page.route("**/api/**/production/?*", (route) => {
        if (!imported) return route.fallback();
        const history = oneInterval(0.25);
        const [interval] = history.intervals;
        if (!interval)
            throw new Error("The production fixture has no interval.");
        interval.ends_at = "2026-11-09T08:30:00+03:00";
        return route.fulfill({ json: history });
    });
    await serveImport(page, undefined, {
        confirmed(body) {
            state.writes.push(body);
            imported = true;
        },
    });
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");
    await page
        .getByRole("button", { name: "Upload production file", exact: true })
        .click();
    await page.locator("#production-import input").setInputFiles({
        name: "half-hour.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(
            "starts_at,ends_at,energy_kwh,quality,source\n2026-11-09T08:00:00+03:00,2026-11-09T08:30:00+03:00,250,valid,meter",
        ),
    });
    await page
        .getByRole("button", { name: "Confirm upload", exact: true })
        .click();
    await expect(
        page.getByLabel("Your value for 9 Nov 2026, 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    await expect(
        page.getByRole("button", { name: "Save", exact: true }),
    ).toHaveCount(0);
    expect(state.writes).toHaveLength(1);
    expect(state.writes[0]).toEqual({ review_version: 1 });
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit 08:00–08:30", exact: true })
        .click();
    await expect(
        page.getByLabel("Actual production for 08:00–08:30 (MWh)"),
    ).toHaveValue("0.250");
});

test("a failed import refresh preserves the draft and releases an invalidated pending reload", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.conflict = true;
    let failRefresh = false;
    let holdReload = false;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let reloadRequested!: () => void;
    const pendingReload = new Promise<void>((resolve) => {
        reloadRequested = resolve;
    });
    await page.route("**/api/**/production/?*", async (route) => {
        if (failRefresh)
            return route.fulfill({
                status: 503,
                json: errorBody(
                    "busy",
                    "Import refresh temporarily unavailable.",
                ),
            });
        if (!holdReload) return route.fallback();
        holdReload = false;
        reloadRequested();
        await gate;
        return route.fulfill({ json: oneInterval(9) });
    });
    await serveImport(page, undefined, {
        confirmed() {
            failRefresh = true;
        },
    });
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("alert").filter({ hasText: "Production changed." }),
    ).toBeVisible();
    holdReload = true;
    await page.getByRole("button", { name: "Reload current values" }).click();
    await pendingReload;
    await page
        .getByRole("button", { name: "Upload production file", exact: true })
        .click();
    await page.locator("#production-import input").setInputFiles({
        name: "half-hour.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(
            "starts_at,ends_at,energy_kwh,quality,source\n2026-11-09T08:00:00+03:00,2026-11-09T08:30:00+03:00,250,valid,meter",
        ),
    });
    await page
        .getByRole("button", { name: "Confirm upload", exact: true })
        .click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Actual production could not be refreshed." }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Actual production for 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    await expect(page.getByLabel("Day", { exact: true })).toBeEnabled();
    await expect(
        page.getByRole("button", { name: "Reload current values" }),
    ).toBeEnabled();
    await expect(
        page.getByRole("button", { name: "Cancel", exact: true }),
    ).toBeEnabled();
    const lateResponse = page.waitForResponse(
        async (response) =>
            response.url().includes("/production/?") &&
            response.status() === 200 &&
            (await response.json()).intervals[0].effective.energy_mwh === 9,
    );
    release();
    await (await lateResponse).finished();
    await expect(
        page.getByLabel("Actual production for 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    failRefresh = false;
    await page.getByRole("button", { name: "Reload current values" }).click();
    await expect(row(page, "08:00–09:00")).toContainText("4");
    await expect(
        page.getByLabel("Actual production for 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "Edit 08:00–09:00", exact: true }),
    ).toBeFocused();
});

test("production polling pauses during editing and hidden documents and retains saved values on refresh failure", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const state = await productionApi(page);
    let requests = 0;
    let fail = false;
    await page.route("**/api/**/production/?*", (route) => {
        requests++;
        return fail
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Temporary production read failure."),
              })
            : route.fallback();
    });
    await openProduction(page);
    await expect(table(page)).toBeVisible();
    let previous = requests;
    state.provider[8] = 4;
    await page.clock.fastForward(30_000);
    await expect(row(page, "08:00–09:00")).toContainText("4.000");
    expect(requests).toBeGreaterThan(previous);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");
    previous = requests;
    state.provider[8] = 7;
    await page.clock.fastForward(90_000);
    expect(requests).toBe(previous);
    await expect(
        page.getByLabel("Actual production for 08:00–09:00 (MWh)"),
    ).toHaveValue("2.5");
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page.clock.fastForward(30_000);
    await expect(row(page, "08:00–09:00")).toContainText("7.000");
    fail = true;
    await page.clock.fastForward(30_000);
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Actual production could not be refreshed." }),
    ).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("7.000");
    fail = false;
    previous = requests;
    await page.evaluate(() =>
        Object.defineProperty(document, "visibilityState", {
            configurable: true,
            value: "hidden",
        }),
    );
    await page.clock.fastForward(60_000);
    expect(requests).toBe(previous);
    await page.evaluate(() =>
        Object.defineProperty(document, "visibilityState", {
            configurable: true,
            value: "visible",
        }),
    );
    state.provider[8] = 8;
    await page.clock.fastForward(30_000);
    await expect(row(page, "08:00–09:00")).toContainText("8.000");
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Actual production could not be refreshed." }),
    ).toHaveCount(0);
});

test("a held production poll is not overlapped by the next one", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await productionApi(page);
    let polls = 0;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    await openProduction(page);
    await expect(table(page)).toBeVisible();
    await page.route("**/api/**/production/?*", async (route) => {
        const current = ++polls;
        if (current === 1) await gate;
        return route.fulfill({ json: oneInterval(current === 1 ? 4 : 5) });
    });
    await page.clock.fastForward(30_000);
    await expect.poll(() => polls).toBe(1);
    await expect(row(page, "08:00–09:00")).toContainText("1.000");
    await page.clock.fastForward(30_000);
    await page.clock.runFor(20);
    expect(polls).toBe(1);
    await expect(row(page, "08:00–09:00")).toContainText("1.000");
    release();
    await expect(row(page, "08:00–09:00")).toContainText("4.000");
    await page.clock.fastForward(30_000);
    await expect.poll(() => polls).toBe(2);
    await expect(row(page, "08:00–09:00")).toContainText("5.000");
});

test("production uses the server total and exposes invalid saved quality", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.total = null;
    state.saved.set(8, {
        id: 1,
        energy: 9,
        quality: "invalid",
        source: "meter",
    });
    state.heads.set(8, 1);
    await openProduction(page);
    await expect(page.getByText("Daily total: —")).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("Invalid value");
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await expect(
        page.getByRole("combobox", { name: "Status", exact: true }),
    ).toHaveValue("invalid");
    await page
        .getByRole("combobox", { name: "Status", exact: true })
        .selectOption("valid");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect
        .poll(() => state.writes[0])
        .toMatchObject({
            changes: [{ quality: "valid", energy: 9 }],
        });
});

test("native timeline preserves half-hour and offset-hour corrections with their provider bounds", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.heads.set(9, 2);
    state.saved.set(9, {
        id: 2,
        energy: 0.75,
        quality: "valid",
        source: "meter",
    });
    await page.route("**/api/**/production/?*", (route) => {
        expect(
            new URL(route.request().url()).searchParams.get("native_intervals"),
        ).toBe("true");
        const date = "2026-11-09";
        const at = (time: string) => `${date}T${time}:00+03:00`;
        const provider = (start: string, end: string, energy: number) => ({
            starts_at: at(start),
            ends_at: at(end),
            energy_mwh: energy,
            quality: "valid",
            source_kind: "settlement_injection",
            provisional: false,
        });
        const value = (energy_mwh: number, source_kind = "manual") => ({
            energy_mwh,
            quality: "valid",
            source: "meter",
            source_kind,
            aggregated: false,
        });
        const manual = (
            start: string,
            end: string,
            energy: number,
            id: number,
            provider_originals: ReturnType<typeof provider>[],
            revert_effective: {
                intervals: {
                    starts_at: string;
                    ends_at: string;
                    energy_mwh: number;
                    quality: string;
                    source_kind: "earlier_entered" | "meter";
                    provisional: boolean;
                }[];
                token: string;
            } = { intervals: [], token: `v1:empty-${id}` },
        ) => ({
            starts_at: at(start),
            ends_at: at(end),
            revision_id: id,
            observation: {
                id,
                energy_mwh: energy,
                quality: "valid",
                source: "meter",
            },
            effective: value(energy),
            revert_effective,
            provider_originals,
            other_basis_observations: [],
            can_edit: true,
            can_revert: true,
        });
        const gap = (start: string, end: string) => ({
            starts_at: at(start),
            ends_at: at(end),
            revision_id: null,
            observation: null,
            effective: null,
            revert_effective: null,
            provider_originals: [],
            other_basis_observations: [],
            can_edit: true,
            can_revert: false,
        });
        return route.fulfill({
            json: {
                configuration_id: 31,
                timezone: region.timezone,
                start_date: date,
                end_date: date,
                native_intervals: true,
                days: [{ date, total_mwh: null }],
                intervals: [
                    {
                        starts_at: at("07:00"),
                        ends_at: at("08:00"),
                        revision_id: null,
                        observation: null,
                        effective: value(1, "settlement_injection"),
                        revert_effective: null,
                        provider_originals: [provider("07:00", "08:00", 1)],
                        other_basis_observations: [],
                        can_edit: true,
                        can_revert: false,
                    },
                    manual("08:00", "08:30", 0.5, 1, [
                        provider("08:00", "09:00", 2),
                    ]),
                    manual("08:30", "09:00", 0.25, 3, [
                        provider("08:00", "09:00", 2),
                    ]),
                    gap("09:00", "09:30"),
                    manual(
                        "09:30",
                        "10:30",
                        0.75,
                        2,
                        [
                            provider("09:00", "10:00", 3),
                            provider("10:00", "11:00", 4),
                        ],
                        {
                            intervals: [
                                {
                                    starts_at: at("09:00"),
                                    ends_at: at("10:00"),
                                    energy_mwh: 3,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                                {
                                    starts_at: at("10:00"),
                                    ends_at: at("11:00"),
                                    energy_mwh: 4,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                            ],
                            token: "v1:offset-0930-1030",
                        },
                    ),
                ],
            },
        });
    });
    await openProduction(page);
    await expect(
        page.getByRole("combobox", { name: "Interval", exact: true }),
    ).toHaveCount(0);
    await expect(table(page).getByRole("row")).toHaveCount(6);
    await expect(row(page, "07:00\u201308:00")).toContainText("1.000");
    await expect(row(page, "07:00\u201308:00")).not.toContainText("UEVM");
    await expect(row(page, "08:00\u201308:30")).toContainText(
        "Meter, 08:00\u201309:00: 2.000",
    );
    await expect(row(page, "08:30\u201309:00")).toContainText(
        "Meter, 08:00\u201309:00: 2.000",
    );
    await expect(row(page, "09:30\u201310:30")).toContainText(
        "Meter, 09:00\u201310:00: 3.000",
    );
    await expect(row(page, "09:30\u201310:30")).toContainText(
        "Meter, 10:00\u201311:00: 4.000",
    );
    await page
        .getByRole("button", { name: "Edit 08:00\u201308:30", exact: true })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Remove both entered values for 08:00\u201309:00",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("When removed, no value remains for this interval.", {
            exact: true,
        }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit 09:30\u201310:30", exact: true })
        .click();
    const offsetRemove = page.getByRole("button", {
        name: "Remove entered value for 09:30\u201310:30",
        exact: true,
    });
    const offsetOutcome =
        "When removed, these values apply: 09:00\u201310:00 (meter reading: 3.000\u00a0MWh); 10:00\u201311:00 (meter reading: 4.000\u00a0MWh).";
    await expect(offsetRemove).toHaveText("Remove entered value");
    await expect(offsetRemove).toHaveAccessibleDescription(offsetOutcome);
    await expect(page.getByText(offsetOutcome, { exact: true })).toBeVisible();
    await expect(
        page.getByText("When removed, no value remains for this interval.", {
            exact: true,
        }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit 09:30\u201310:30", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 09:30\u201310:30 (MWh)")
        .fill("1");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    expect(state.writes[0]).toMatchObject({
        changes: [
            {
                starts_at: "2026-11-09T09:30:00+03:00",
                ends_at: "2026-11-09T10:30:00+03:00",
                expected_revision_id: 2,
                energy: 1,
            },
        ],
    });
});

test("changing dates hides the old production export and ignores late responses", async ({
    page,
}) => {
    await productionApi(page);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let requested!: () => void;
    const pending = new Promise<void>((resolve) => {
        requested = resolve;
    });
    await page.route("**/api/**/production/?*", async (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        );
        if (date !== "2026-11-08") return route.fallback();
        requested();
        await gate;
        await route.fulfill({
            status: 503,
            json: errorBody("busy", "Late old date failure."),
        });
    });
    await openProduction(page);
    await expect(table(page)).toBeVisible();
    await page.getByLabel("Day", { exact: true }).fill("2026-11-08");
    await pending;
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toHaveCount(0);
    await page.getByLabel("Day", { exact: true }).fill("2026-11-07");
    await expect(table(page)).toBeVisible();
    release();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-07",
    );
    await expect(page.getByText("Late old date failure.")).toHaveCount(0);
});

test("a saved correction cannot be exported before the day it changed is reloaded", async ({
    page,
}) => {
    await productionApi(page);
    await openProduction(page);
    await expect(table(page)).toBeVisible();
    let holding = false;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let reloading!: () => void;
    const reload = new Promise<void>((resolve) => {
        reloading = resolve;
    });
    await page.route("**/api/**/production/?*", async (route) => {
        if (holding) {
            reloading();
            await gate;
        }
        return route.fallback();
    });
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");
    holding = true;
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await reload;
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("1.000");
    const csv = page
        .locator(".production-workspace")
        .getByRole("button", { name: /^(Download CSV|Working…)$/ });
    await expect(csv).toBeDisabled();
    holding = false;
    release();
    await expect(row(page, "08:00–09:00")).toContainText("2.500");
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const records = Papa.parse<Record<string, string>>(
        await readFile(await (await download).path(), "utf8"),
        { header: true, skipEmptyLines: true },
    ).data;
    expect(
        records.find(
            (record) => record.Start === "2026-11-09T08:00:00+03:00",
        )?.["Actual (MWh)"],
    ).toBe("2.5");
});

test("failed production requests stop loading without exposing stale values", async ({
    page,
}) => {
    await productionApi(page);
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody("busy", "Production is temporarily unavailable."),
        }),
    );
    await openProduction(page);
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Production is temporarily unavailable." }),
    ).toBeVisible();
    await expect(page.getByText("Loading production…")).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toHaveCount(0);
});

test("source details keep the cached source with a retry when its refresh fails", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.updateFailed = true;
    let sourceFails = false;
    await page.route("**/production-source/", (route) =>
        sourceFails
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Source details are busy."),
              })
            : route.fallback(),
    );
    await openProduction(page);
    const details = page.locator(".production-source");
    const updateFailure = details.getByText(
        "The latest meter readings could not be fetched.",
        {
            exact: true,
        },
    );
    await expect(updateFailure).toBeVisible();
    sourceFails = true;
    const reload = page.waitForResponse(
        (response) =>
            response.url().endsWith("/production-source/") &&
            response.status() === 503,
    );
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page.getByLabel("Actual production for 08:00–09:00 (MWh)").fill("2");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await reload;
    const failure = details
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(failure).toContainText("Source details are busy.");
    await expect(updateFailure).toBeVisible();
    expect(await accessibilityViolations(page, ".production-source")).toEqual(
        [],
    );
    sourceFails = false;
    state.updateFailed = false;
    await failure
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(failure).toHaveCount(0);
    await expect(updateFailure).toHaveCount(0);
    await expect(details).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    for (const viewer of [false, true]) {
        const role = viewer ? "viewer" : "administrator";
        test(`production source clears a failed update after recovery for the ${role} in ${language}`, async ({
            page,
        }) => {
            const turkish = language === "tr";
            await page.clock.setFixedTime(now);
            await signIn(page, { language, role: viewer ? "viewer" : "admin" });
            await serveProduction(page, [
                {
                    can_edit: !viewer,
                    edit_unavailable_reason: viewer
                        ? "workspace_readonly"
                        : null,
                    can_propose: viewer,
                },
            ]);
            const details = page.locator(".production-source");
            const failure = details.getByText(
                turkish
                    ? "Son sayaç değerleri alınamadı."
                    : "The latest meter readings could not be fetched.",
                { exact: true },
            );
            const openHistory = () =>
                openPlant(page, turkish ? "Üretim" : "Production");
            const { promise: pending, resolve: release } =
                Promise.withResolvers<void>();
            const source = answer("ProductionSourceOutput", {
                update_failed: false,
            });
            await page.route("**/production-source/", async (route) => {
                await pending;
                await route.fulfill({ json: source });
            });
            await openHistory();
            const history = page.getByRole("table", {
                name: turkish
                    ? "Gerçekleşen üretim değerleri"
                    : "Actual production values",
            });
            async function expectFits() {
                for (const width of [390, 1280]) {
                    await page.setViewportSize({ width, height: 844 });
                    await expect(history).toContainText(
                        turkish ? "1,000 Girilen" : "1.000 Entered",
                    );
                    expect(
                        await page.evaluate(
                            () => document.documentElement.scrollWidth,
                        ),
                    ).toBeLessThanOrEqual(width);
                }
            }
            await expect(details).toHaveCount(0);
            await expectFits();
            release();
            await expect(details).toHaveCount(0);
            await expect(failure).toHaveCount(0);
            await expect(history).toBeVisible();
            await expect(
                page.getByText(
                    turkish ? /Bu gündeki hiçbir değer/ : /Nothing on this day/,
                ),
            ).toHaveCount(0);
            await history
                .getByRole("button", {
                    name: turkish
                        ? /^08:00.+aralığını düzenle$/
                        : /^Edit 08:00/,
                })
                .click();
            const save = turkish ? "Kaydet" : "Save";
            const propose = turkish
                ? "Değişiklik talebine ekle"
                : "Add to change request";
            await expect(
                history.getByRole("button", {
                    name: viewer ? propose : save,
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                history.getByRole("button", {
                    name: viewer ? save : propose,
                    exact: true,
                }),
            ).toHaveCount(0);
            for (const failed of [false, true, false]) {
                source.update_failed = failed;
                await openHistory();
                if (failed) {
                    await expect(failure).toBeVisible();
                    await expect(details).not.toContainText(
                        /EPİAŞ|epias|edition|publication/i,
                    );
                } else {
                    await expect(details).toHaveCount(0);
                }
                await expectFits();
            }
        });
    }
}

test("Turkish source details distinguish a failed daily update from a disconnected meter", async ({
    page,
}) => {
    const state = await productionApi(page);
    state.account.current = accountWith({ language_preference: "tr" });
    state.updateFailed = true;
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(state.account.current), language: "tr" },
        }),
    );

    const details = page.locator(".production-source");
    const openTurkishProduction = async () => {
        await page.goto("/app/");
        await page
            .getByRole("button", { name: /East array|Antalya solar park/ })
            .click();
        await page.getByRole("button", { name: "Üretim", exact: true }).click();
    };
    const failure = details.getByText("Son sayaç değerleri alınamadı.", {
        exact: true,
    });
    await openTurkishProduction();
    await expect(failure).toBeVisible();

    state.connected = false;
    state.updateFailed = false;
    await openTurkishProduction();
    await expect(details).toHaveCount(0);
    await expect(failure).toHaveCount(0);
});

test("Turkish production at 320px keeps native corrections, decimal commas and import review usable", async ({
    page,
}, testInfo) => {
    const state = await productionApi(page);
    await page.setViewportSize({ width: 320, height: 780 });
    state.heads.set(13, 1);
    state.saved.set(13, {
        id: 1,
        energy: 0.5,
        quality: "valid",
        source: "meter",
    });
    state.account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(state.account.current), language: "tr" },
        }),
    );
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                configuration_id: 31,
                timezone: region.timezone,
                start_date: "2026-11-09",
                end_date: "2026-11-09",
                native_intervals: true,
                days: [{ date: "2026-11-09", total_mwh: null }],
                intervals: [
                    {
                        starts_at: "2026-11-09T13:30:00+03:00",
                        ends_at: "2026-11-09T14:30:00+03:00",
                        revision_id: 1,
                        observation: {
                            id: 1,
                            quality: "valid",
                            source: "meter",
                            energy_mwh: 0.5,
                        },
                        effective: {
                            quality: "valid",
                            source: "meter",
                            source_kind: "manual",
                            energy_mwh: 0.5,
                            aggregated: false,
                        },
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: "2026-11-09T13:00:00+03:00",
                                    ends_at: "2026-11-09T14:00:00+03:00",
                                    energy_mwh: 1,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                                {
                                    starts_at: "2026-11-09T14:00:00+03:00",
                                    ends_at: "2026-11-09T15:00:00+03:00",
                                    energy_mwh: 2,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                            ],
                            token: "v1:tr-offset-1330-1430",
                        },
                        can_edit: true,
                        can_revert: true,
                        other_basis_observations: [],
                        provider_originals: [
                            {
                                starts_at: "2026-11-09T13:00:00+03:00",
                                ends_at: "2026-11-09T14:00:00+03:00",
                                source_kind: "settlement_injection",
                                quality: "valid",
                                provisional: false,
                                energy_mwh: 1,
                            },
                            {
                                starts_at: "2026-11-09T14:00:00+03:00",
                                ends_at: "2026-11-09T15:00:00+03:00",
                                source_kind: "settlement_injection",
                                quality: "valid",
                                provisional: false,
                                energy_mwh: 2,
                            },
                        ],
                    },
                ],
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Gerçekleşen üretim" }),
    ).toBeVisible();
    const fullDay = page.getByRole("checkbox", { name: "Tüm günü göster" });
    await expect(fullDay).not.toBeChecked();
    await fullDay.check();
    await fullDay.uncheck();
    await expect(
        page.getByText("Sayaç, 13:00–14:00: 1,000", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Sayaç, 14:00–15:00: 2,000", { exact: true }),
    ).toBeVisible();
    const noOverflow = async () =>
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
    await noOverflow();
    await page.screenshot({
        path: testInfo.outputPath("production-tr320-normal.png"),
        fullPage: true,
    });
    await page
        .getByRole("button", { name: "13:30–14:30 aralığını düzenle" })
        .click();
    await page
        .getByLabel("13:30–14:30 aralığında gerçekleşen üretim (MWh)")
        .fill("0,75");
    await expect(
        page.getByRole("combobox", { name: "Durum", exact: true }),
    ).toHaveValue("valid");
    await expect(
        page.getByText(
            "Kaldırılınca şu değerler geçerli olur: 13:00–14:00 (sayaç değeri: 1,000\u00a0MWh); 14:00–15:00 (sayaç değeri: 2,000\u00a0MWh).",
            { exact: true },
        ),
    ).toBeVisible();
    await noOverflow();
    await page.screenshot({
        path: testInfo.outputPath("production-tr320-editor.png"),
        fullPage: true,
    });
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(page.getByText("Kaydedildi.", { exact: true })).toBeVisible();
    expect(state.writes[0]).toMatchObject({
        changes: [{ energy: 0.75, expected_revision_id: 1 }],
    });
    await serveImport(page);
    await page
        .getByRole("button", { name: "Üretim dosyası yükle", exact: true })
        .click();
    await page.locator("#production-import input").setInputFiles({
        name: "production.csv",
        mimeType: "text/csv",
        buffer: Buffer.from(
            "starts_at,ends_at,energy_kwh,quality,source\n2026-11-09T08:00:00+03:00,2026-11-09T09:00:00+03:00,250,valid,meter",
        ),
    });
    await expect(
        page.getByRole("button", { name: "Yüklemeyi onayla", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Kaydedildi", { exact: true })).toHaveCount(0);
    await noOverflow();
    await page.screenshot({
        path: testInfo.outputPath("production-tr320-import.png"),
        fullPage: true,
    });
});

for (const language of ["en", "tr"] as const)
    test(`direct undo shows earlier entered, meter reading, or empty outcome in ${language} and applies it`, async ({
        page,
    }) => {
        const state = await productionApi(page);
        state.preMeter.set(8, 2);
        state.provider[8] = 3;
        state.provider[9] = 3;
        state.provider[10] = null;
        for (const [index, [hour, energy]] of (
            [
                [8, 4],
                [9, 4.5],
                [10, 5],
            ] as const
        ).entries()) {
            const id = index + 1;
            state.heads.set(hour, id);
            state.saved.set(hour, {
                id,
                energy,
                quality: "valid",
                source: "operator",
            });
        }
        if (language === "tr") {
            state.account.current = accountWith({ language_preference: "tr" });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        ...sessionIdentity(state.account.current),
                        language: "tr",
                    },
                }),
            );
            await page.goto("/app/");
            await page
                .getByRole("button", {
                    name: /East array|Antalya solar park/,
                })
                .click();
            await page
                .getByRole("button", { name: "Üretim", exact: true })
                .click();
            await expect(
                page.getByRole("heading", { name: "Gerçekleşen üretim" }),
            ).toBeVisible();
        } else {
            await openProduction(page);
        }
        const cases =
            language === "tr"
                ? ([
                      [
                          "08:00–09:00",
                          "Kaldırılınca daha önce girilen değer geçerli olur: 2,000\u00a0MWh.",
                          "2,000 Girilen",
                      ],
                      [
                          "09:00–10:00",
                          "Kaldırılınca sayaç değeri geçerli olur: 3,000\u00a0MWh.",
                          "3,000",
                      ],
                      [
                          "10:00–11:00",
                          "Kaldırılınca bu aralık için değer kalmaz.",
                          "—",
                      ],
                  ] as const)
                : ([
                      [
                          "08:00–09:00",
                          "When removed, the value entered earlier applies: 2.000\u00a0MWh.",
                          "2.000 Entered",
                      ],
                      [
                          "09:00–10:00",
                          "When removed, the meter reading applies: 3.000\u00a0MWh.",
                          "3.000",
                      ],
                      [
                          "10:00–11:00",
                          "When removed, no value remains for this interval.",
                          "—",
                      ],
                  ] as const);
        for (const [interval, consequence, afterCell] of cases) {
            const editName =
                language === "tr"
                    ? `${interval} aralığını düzenle`
                    : `Edit ${interval}`;
            const removeName =
                language === "tr"
                    ? `${interval} aralığında girilen değeri kaldır`
                    : `Remove entered value for ${interval}`;
            const removeLabel =
                language === "tr"
                    ? "Girilen değeri kaldır"
                    : "Remove entered value";
            await page
                .getByRole("button", { name: editName, exact: true })
                .click();
            const button = page.getByRole("button", {
                name: removeName,
                exact: true,
            });
            await expect(button).toHaveText(removeLabel);
            await expect(button).toHaveAccessibleDescription(consequence);
            await expect(
                page.getByText(consequence, { exact: true }),
            ).toBeVisible();
            await button.click();
            const productionTable = page.getByRole("table", {
                name:
                    language === "tr"
                        ? /Gerçekleşen üretim değerleri/
                        : /Actual production values/,
            });
            await expect(
                productionTable
                    .getByRole("row")
                    .filter({
                        has: page.getByRole("rowheader", {
                            name: interval,
                            exact: true,
                        }),
                    })
                    .getByRole("cell")
                    .first(),
            ).toContainText(afterCell);
        }
    });

test("editor shows bounded post-undo intervals and requires reload when the post-undo token changes", async ({
    page,
}) => {
    const state = await productionApi(page);
    let settled = false;
    const writes: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const meterEnergy = settled ? 3 : 2;
        const meterToken = settled ? "v1:settled-3" : "v1:provisional-2";
        return route.fulfill({
            json: {
                configuration_id: 31,
                timezone: region.timezone,
                start_date: date,
                end_date: date,
                native_intervals: true,
                days: [{ date, total_mwh: null }],
                intervals: [
                    {
                        starts_at: at("10:00"),
                        ends_at: at("10:30"),
                        revision_id: 11,
                        observation: {
                            id: 11,
                            energy_mwh: 0.4,
                            quality: "valid",
                            source: "operator",
                        },
                        effective: {
                            energy_mwh: 0.4,
                            quality: "valid",
                            source: "operator",
                            source_kind: "manual",
                            provisional: false,
                            aggregated: false,
                        },
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: at("10:00"),
                                    ends_at: at("11:00"),
                                    energy_mwh: meterEnergy,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: !settled,
                                },
                            ],
                            token: meterToken,
                        },
                        provider_originals: [
                            {
                                starts_at: at("10:00"),
                                ends_at: at("11:00"),
                                energy_mwh: meterEnergy,
                                quality: "valid",
                                source_kind: settled
                                    ? "settlement_injection"
                                    : "realtime_generation",
                                provisional: !settled,
                            },
                        ],
                        other_basis_observations: [],
                        can_edit: true,
                        can_revert: true,
                        edit_unavailable_reason: null,
                    },
                    {
                        starts_at: at("11:00"),
                        ends_at: at("12:00"),
                        revision_id: 12,
                        observation: {
                            id: 12,
                            energy_mwh: 5,
                            quality: "valid",
                            source: "operator",
                        },
                        effective: {
                            energy_mwh: 5,
                            quality: "valid",
                            source: "operator",
                            source_kind: "manual",
                            provisional: false,
                            aggregated: false,
                        },
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: at("11:00"),
                                    ends_at: at("11:30"),
                                    energy_mwh: 1.5,
                                    quality: "valid",
                                    source_kind: "earlier_entered",
                                    provisional: false,
                                },
                            ],
                            token: "v1:partial-earlier",
                        },
                        provider_originals: [],
                        other_basis_observations: [],
                        can_edit: true,
                        can_revert: true,
                        edit_unavailable_reason: null,
                    },
                ],
            },
        });
    });
    await page.route("**/production/changes/", async (route) => {
        const body = route.request().postDataJSON();
        writes.push(body);
        const [change] = body.changes;
        if (change.expected_revert_token !== "v1:settled-3") {
            await route.fulfill({
                status: 409,
                json: errorBody(
                    "production_revision_changed",
                    "Production changed. Reload the current values before saving.",
                ),
            });
            return;
        }
        await route.fulfill({
            json: { created: 1, existing: 0, count: 1, ids: [13] },
        });
    });
    expect(state.writes).toEqual([]);
    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 11:00–12:00", exact: true })
        .click();
    await expect(
        page.getByText(
            "When removed, the value entered earlier for 11:00–11:30 applies: 1.500\u00a0MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit 10:00–10:30", exact: true })
        .click();
    await expect(
        page.getByText(
            "When removed, the meter reading for 10:00–11:00 applies: 2.000\u00a0MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    settled = true;
    await page
        .getByRole("button", {
            name: "Remove entered value for 10:00–10:30",
            exact: true,
        })
        .click();
    await expect(
        page.getByText(
            "Production changed. Reload the current values before saving.",
        ),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Reload current values", exact: true })
        .click();
    await expect(
        page.getByText(
            "When removed, the meter reading for 10:00–11:00 applies: 3.000\u00a0MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    await page
        .getByRole("button", {
            name: "Remove entered value for 10:00–10:30",
            exact: true,
        })
        .click();
    await expect(
        page.getByText("Entered value removed.", { exact: true }),
    ).toBeVisible();
    expect(writes).toHaveLength(2);
    expect(writes[0]).toMatchObject({
        changes: [
            {
                action: "revert",
                expected_revision_id: 11,
                expected_revert_token: "v1:provisional-2",
            },
        ],
    });
    expect(writes[1]).toMatchObject({
        changes: [
            {
                action: "revert",
                expected_revision_id: 11,
                expected_revert_token: "v1:settled-3",
            },
        ],
    });
});

test("production history shows other-basis observations under their basis name in English and Turkish", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    const acPlant = {
        ...plant,
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            created_at: "2026-11-01T00:00:00Z",
            measurement_basis: "ac_generation",
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: "ac_generation",
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    reminder: null,
                    plant: acPlant,
                    pending_location_change: null,
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({
            json: paged([acPlant]),
        }),
    );
    await page.route("**/production-source/", (route) =>
        route.fulfill({ json: { connected: false, update_failed: false } }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const rowOf = (
            start: string,
            end: string,
            energy: number | null,
            other: Record<string, unknown>[],
            obsId: number | null,
        ) => ({
            starts_at: at(start),
            ends_at: at(end),
            revision_id: obsId,
            observation:
                obsId !== null && energy !== null
                    ? {
                          id: obsId,
                          configuration_id: 31,
                          measurement_basis: "ac_generation",
                          starts_at: at(start),
                          ends_at: at(end),
                          energy_mwh: energy,
                          quality: "valid",
                          source: "operator",
                          created_at: "2026-11-09T12:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      }
                    : null,
            other_basis_observations: other,
            effective:
                energy !== null
                    ? {
                          energy_mwh: energy,
                          quality: "valid",
                          source: "operator",
                          source_kind: "manual",
                          provisional: false,
                          aggregated: false,
                      }
                    : null,
            revert_effective: null,
            provider_originals: [],
            can_edit: true,
            can_revert: obsId !== null,
            edit_unavailable_reason: null,
            can_propose: false,
            can_propose_revert: false,
            proposal_unavailable_reason: null,
            pending_request_id: null,
        });
        return route.fulfill({
            json: {
                plant_id: 21,
                configuration_id: 32,
                timezone: region.timezone,
                available_start_date: date,
                available_end_date: date,
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                native_intervals: true,
                slot_scope: "full_day",
                daylight_policy: "solar",
                days: [
                    {
                        date,
                        available_count: 3,
                        recorded_count: 2,
                        missing_count: 1,
                        sunrise: at("07:00"),
                        sunset: at("17:00"),
                        daylight_status: "normal",
                        daylight_windows: [
                            { starts_at: at("07:00"), ends_at: at("17:00") },
                        ],
                        total_mwh: null,
                        complete: false,
                    },
                ],
                intervals: [
                    rowOf(
                        "08:00",
                        "09:00",
                        1.2,
                        [
                            {
                                id: 51,
                                configuration_id: 30,
                                measurement_basis: "net_export",
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 1.1,
                                quality: "valid",
                                source: "meter",
                                created_at: "2026-11-09T11:00:00Z",
                                supersedes_id: null,
                                is_reverted: false,
                            },
                        ],
                        61,
                    ),
                    rowOf(
                        "09:00",
                        "10:00",
                        null,
                        [
                            {
                                id: 52,
                                configuration_id: 30,
                                measurement_basis: "net_export",
                                starts_at: at("09:00"),
                                ends_at: at("09:30"),
                                energy_mwh: 0.5,
                                quality: "valid",
                                source: "meter",
                                created_at: "2026-11-09T11:00:00Z",
                                supersedes_id: null,
                                is_reverted: false,
                            },
                        ],
                        null,
                    ),
                    rowOf("10:00", "11:00", 2.0, [], 62),
                ],
            },
        });
    });
    await openProduction(page);
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid: 1.100\u00a0MWh",
    );
    await expect(
        row(page, "08:00–09:00").getByRole("button", {
            name: "Edit 08:00–09:00",
        }),
    ).toBeEnabled();
    await expect(row(page, "09:00–10:00")).toContainText(
        "Energy delivered to the grid, 09:00–09:30: 0.500\u00a0MWh",
    );
    await expect(row(page, "09:00–10:00")).toContainText("Inverter output");
    await expect(row(page, "10:00–11:00")).not.toContainText("Inverter output");
    await expect(
        page.getByText(/Saved with earlier technical details/),
    ).toHaveCount(0);
    await expect(page.getByText("Daily total: —")).toBeVisible();

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const download = await downloadPromise;
    const exported = await readFile(await download.path(), "utf8");
    const parsedExport = Papa.parse<string[]>(exported.trim()).data;
    const flatExport = parsedExport.flat().join(" ");
    expect(flatExport).toContain("1.2");
    expect(flatExport).not.toContain("1.1");
    expect(flatExport).not.toContain("0.5");

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    const trTable = page.getByRole("table", {
        name: /Gerçekleşen üretim değerleri/,
    });
    const trRow = (interval: string) =>
        trTable.getByRole("row").filter({
            has: page.getByRole("rowheader", { name: interval, exact: true }),
        });
    await expect(trRow("08:00–09:00")).toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(trRow("08:00–09:00")).toContainText(
        "Şebekeye verilen enerji: 1,100\u00a0MWh",
    );
    await expect(trRow("09:00–10:00")).toContainText(
        "Şebekeye verilen enerji, 09:00–09:30: 0,500\u00a0MWh",
    );
    await expect(trRow("09:00–10:00")).toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(trRow("10:00–11:00")).not.toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(page.getByText("Günlük toplam: —")).toBeVisible();
    await expect(
        page.getByText(/Önceki teknik bilgilerle kaydedildi/),
    ).toHaveCount(0);
});

test("fully covered dual-basis daylight day shows and exports only the current-basis daily total", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    const switchedPlant = {
        ...plant,
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            measurement_basis: "ac_generation" as const,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: switchedPlant, reminder: null }]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: basisSwitchHistory(date, 32, { completeDaylight: true }),
        });
    });

    await openProduction(page);
    await expect(page.getByText("Daily total: 2.15\u00a0MWh")).toBeVisible();
    await expect(page.getByText(/intervals? without a value/)).toHaveCount(0);
    await expect(row(page, "00:00–01:00")).toHaveCount(0);
    await expect(row(page, "08:00–09:00")).toContainText("1.200 Entered");
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid: 1.100\u00a0MWh",
    );
    await expect(row(page, "09:00–10:00")).toContainText("0.950 Entered");
    await page.getByLabel("Show full day", { exact: true }).check();
    await expect(page.getByText("22 intervals without a value")).toBeVisible();
    await expect(row(page, "00:00–01:00")).toContainText("—");
    await expect(page.getByText("Daily total: 2.15\u00a0MWh")).toBeVisible();

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const exported = await readFile(
        await (await downloadPromise).path(),
        "utf8",
    );
    const flatExport = Papa.parse<string[]>(exported.trim())
        .data.flat()
        .join(" ");
    expect(flatExport).toContain("1.2");
    expect(flatExport).toContain("0.95");
    expect(flatExport).not.toContain("1.1");

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    await expect(page.getByText("Günlük toplam: 2,15\u00a0MWh")).toBeVisible();
    await expect(page.getByText(/aralıkta değer yok/)).toHaveCount(0);
    await page.getByLabel("Tüm günü göster", { exact: true }).check();
    await expect(page.getByText("22 aralıkta değer yok")).toBeVisible();
});

function basisSwitchHistory(
    date: string,
    configurationId: 31 | 32,
    { completeDaylight = false }: { completeDaylight?: boolean } = {},
) {
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const isGrid = configurationId === 31;
    const measured = isGrid
        ? [
              {
                  starts_at: at("08:00"),
                  ends_at: at("09:00"),
                  revision_id: 51,
                  observation: {
                      id: 51,
                      configuration_id: 31,
                      measurement_basis: "net_export",
                      starts_at: at("08:00"),
                      ends_at: at("09:00"),
                      energy_mwh: 1.1,
                      quality: "valid",
                      source: "meter",
                      created_at: "2026-11-09T11:00:00Z",
                      supersedes_id: null,
                      is_reverted: false,
                  },
                  other_basis_observations: [
                      {
                          id: 61,
                          configuration_id: 32,
                          measurement_basis: "ac_generation",
                          starts_at: at("08:00"),
                          ends_at: at("09:00"),
                          energy_mwh: 1.2,
                          quality: "valid",
                          source: "operator",
                          created_at: "2026-11-09T12:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      },
                  ],
                  effective: {
                      energy_mwh: 1.1,
                      quality: "valid",
                      source: "meter",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
                  revert_effective: null,
                  provider_originals: [],
                  can_edit: true,
                  can_revert: true,
                  edit_unavailable_reason: null,
                  can_propose: true,
                  can_propose_revert: false,
                  proposal_unavailable_reason: null,
                  pending_request_id: null,
              },
              {
                  starts_at: at("09:00"),
                  ends_at: at("10:00"),
                  revision_id: null,
                  observation: null,
                  other_basis_observations: [
                      {
                          id: 62,
                          configuration_id: 32,
                          measurement_basis: "ac_generation",
                          starts_at: at("09:00"),
                          ends_at: at("10:00"),
                          energy_mwh: 0.95,
                          quality: "valid",
                          source: "operator",
                          created_at: "2026-11-09T12:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      },
                  ],
                  effective: {
                      energy_mwh: 0.9,
                      quality: "valid",
                      source: "epias",
                      source_kind: "settlement_injection",
                      provisional: false,
                      aggregated: false,
                  },
                  revert_effective: null,
                  provider_originals: [
                      {
                          starts_at: at("09:00"),
                          ends_at: at("10:00"),
                          energy_mwh: 0.9,
                          quality: "valid",
                          source_kind: "settlement_injection",
                          provisional: false,
                      },
                  ],
                  can_edit: true,
                  can_revert: false,
                  edit_unavailable_reason: null,
                  can_propose: true,
                  can_propose_revert: false,
                  proposal_unavailable_reason: null,
                  pending_request_id: null,
              },
          ]
        : [
              {
                  starts_at: at("08:00"),
                  ends_at: at("09:00"),
                  revision_id: 61,
                  observation: {
                      id: 61,
                      configuration_id: 32,
                      measurement_basis: "ac_generation",
                      starts_at: at("08:00"),
                      ends_at: at("09:00"),
                      energy_mwh: 1.2,
                      quality: "valid",
                      source: "operator",
                      created_at: "2026-11-09T12:00:00Z",
                      supersedes_id: null,
                      is_reverted: false,
                  },
                  other_basis_observations: [
                      {
                          id: 51,
                          configuration_id: 31,
                          measurement_basis: "net_export",
                          starts_at: at("08:00"),
                          ends_at: at("09:00"),
                          energy_mwh: 1.1,
                          quality: "valid",
                          source: "meter",
                          created_at: "2026-11-09T11:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      },
                  ],
                  effective: {
                      energy_mwh: 1.2,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
                  revert_effective: null,
                  provider_originals: [],
                  can_edit: true,
                  can_revert: true,
                  edit_unavailable_reason: null,
                  can_propose: true,
                  can_propose_revert: false,
                  proposal_unavailable_reason: null,
                  pending_request_id: null,
              },
              {
                  starts_at: at("09:00"),
                  ends_at: at("10:00"),
                  revision_id: 62,
                  observation: {
                      id: 62,
                      configuration_id: 32,
                      measurement_basis: "ac_generation",
                      starts_at: at("09:00"),
                      ends_at: at("10:00"),
                      energy_mwh: 0.95,
                      quality: "valid",
                      source: "operator",
                      created_at: "2026-11-09T12:00:00Z",
                      supersedes_id: null,
                      is_reverted: false,
                  },
                  other_basis_observations: [],
                  effective: {
                      energy_mwh: 0.95,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
                  revert_effective: null,
                  provider_originals: [],
                  can_edit: true,
                  can_revert: true,
                  edit_unavailable_reason: null,
                  can_propose: true,
                  can_propose_revert: false,
                  proposal_unavailable_reason: null,
                  pending_request_id: null,
              },
          ];
    const measuredByStart = new Map(
        measured.map((row) => [row.starts_at, row]),
    );
    const midnight = Date.parse(`${date}T00:00:00+03:00`);
    const offsetIso = (ms: number) => {
        const local = new Date(ms + 3 * 3_600_000);
        return `${local.toISOString().slice(0, 19)}+03:00`;
    };
    const intervals = Array.from({ length: 24 }, (_, hour) => {
        const starts_at = offsetIso(midnight + hour * 3_600_000);
        const ends_at = offsetIso(midnight + (hour + 1) * 3_600_000);
        return (
            measuredByStart.get(starts_at) ?? {
                starts_at,
                ends_at,
                revision_id: null,
                observation: null,
                other_basis_observations: [],
                effective: null,
                revert_effective: null,
                provider_originals: [],
                can_edit: true,
                can_revert: false,
                edit_unavailable_reason: null,
                can_propose: true,
                can_propose_revert: false,
                proposal_unavailable_reason: null,
                pending_request_id: null,
            }
        );
    });
    const recorded = intervals.filter((r) => r.observation).length;
    return {
        plant_id: 21,
        configuration_id: configurationId,
        timezone: region.timezone,
        available_start_date: date,
        available_end_date: date,
        start_date: date,
        end_date: date,
        resolution_minutes: 60,
        native_intervals: true,
        slot_scope: "full_day",
        daylight_policy: "solar",
        days: [
            {
                date,
                available_count: intervals.length,
                recorded_count: recorded,
                missing_count: intervals.length - recorded,
                sunrise: at("08:00"),
                sunset: completeDaylight ? at("10:00") : at("17:00"),
                daylight_status: "normal",
                daylight_windows: [
                    {
                        starts_at: at("08:00"),
                        ends_at: completeDaylight ? at("10:00") : at("17:00"),
                    },
                ],
                total_mwh: completeDaylight ? (isGrid ? 2.0 : 2.15) : null,
                complete: false,
            },
        ],
        intervals,
    };
}

test("workspace basis switch hides cached old-basis rows on failed refresh and recovers on retry", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    let siteConfig: Omit<
        typeof plant.current_configuration,
        "measurement_basis"
    > & {
        measurement_basis: "net_export" | "ac_generation";
    } = {
        ...plant.current_configuration,
        id: 31,
        revision: 1,
        measurement_basis: "net_export",
    };
    let historyConfig: 31 | 32 = 31;
    let failHistory = false;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: paged([
                      {
                          ...region,
                          plant: {
                              ...plant,
                              current_configuration: siteConfig,
                          },
                          reminder: null,
                      },
                  ]),
              })
            : route.fallback(),
    );
    await page.route("**/api/**/production/?*", (route) => {
        if (failHistory)
            return route.fulfill({
                status: 503,
                json: errorBody(
                    "busy",
                    "Production is temporarily unavailable.",
                ),
            });
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: basisSwitchHistory(date, historyConfig) });
    });

    await openProduction(page);
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid",
    );
    await expect(row(page, "08:00–09:00")).toContainText(
        "Inverter output: 1.200\u00a0MWh",
    );
    await expect(row(page, "09:00–10:00")).toContainText("0.900");
    await expect(row(page, "09:00–10:00")).not.toContainText("UEVM");
    await expect(row(page, "09:00–10:00")).toContainText(
        "Energy delivered to the grid",
    );
    await expect(row(page, "09:00–10:00")).toContainText(
        "Inverter output: 0.950\u00a0MWh",
    );

    // Workspace switches to configuration 32 (ac_generation) first while history refresh fails.
    siteConfig = {
        ...siteConfig,
        id: 32,
        revision: 2,
        measurement_basis: "ac_generation" as const,
    };
    failHistory = true;
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );

    // Cached configuration-31 rows (both manual and provider-only) must never render under Inverter output.
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Production is temporarily unavailable." }),
    ).toBeVisible();
    await expect(table(page)).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toHaveCount(0);
    await expect(page.getByText("0.900")).toHaveCount(0);

    // Once history catches up to configuration 32, Try again shows the consistent ac_generation rows.
    failHistory = false;
    historyConfig = 32;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(row(page, "08:00–09:00")).toContainText("1.200 Entered");
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid: 1.100\u00a0MWh",
    );
    await expect(row(page, "09:00–10:00")).toContainText("0.950 Entered");
    await expect(row(page, "09:00–10:00")).not.toContainText("UEVM");
});

test("switching to another cached old-basis day after a failed resync shows loading instead of a stale error", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    let siteConfig: Omit<
        typeof plant.current_configuration,
        "measurement_basis"
    > & {
        measurement_basis: "net_export" | "ac_generation";
    } = {
        ...plant.current_configuration,
        id: 31,
        revision: 1,
        measurement_basis: "net_export",
    };
    let historyConfig: 31 | 32 = 31;
    let failHistory = false;
    const heldReleases: Array<() => void> = [];
    let holdDate: string | null = null;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: paged([
                      {
                          ...region,
                          plant: {
                              ...plant,
                              current_configuration: siteConfig,
                          },
                          reminder: null,
                      },
                  ]),
              })
            : route.fallback(),
    );
    await page.route("**/api/**/production/?*", async (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        if (date === holdDate) {
            await new Promise<void>((resolve) => {
                heldReleases.push(resolve);
            });
        }
        if (failHistory)
            return route.fulfill({
                status: 503,
                json: errorBody(
                    "busy",
                    "Production is temporarily unavailable.",
                ),
            });
        return route.fulfill({ json: basisSwitchHistory(date, historyConfig) });
    });

    await openProduction(page);
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid",
    );
    // Warm the cache for 2026-11-08 under configuration 31, then return to 2026-11-09.
    await page.getByRole("button", { name: "Previous day" }).click();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-08",
    );
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid",
    );
    await page.getByRole("button", { name: "Next day" }).click();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-09",
    );

    // Switch to configuration 32 while 2026-11-09 refresh fails.
    siteConfig = {
        ...siteConfig,
        id: 32,
        revision: 2,
        measurement_basis: "ac_generation" as const,
    };
    failHistory = true;
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Production is temporarily unavailable." }),
    ).toBeVisible();

    // Navigating to another cached old-basis day while its refresh is in flight must show loading, not an error.
    failHistory = false;
    historyConfig = 32;
    holdDate = "2026-11-08";
    await page.getByRole("button", { name: "Previous day" }).click();
    await expect(page.getByText("Loading production…")).toBeVisible();
    await expect(
        page.locator(".production-workspace").getByRole("alert"),
    ).toHaveCount(0);
    await expect(table(page)).toHaveCount(0);

    holdDate = null;
    while (heldReleases.length) heldReleases.pop()?.();
    await expect(row(page, "08:00–09:00")).toContainText("1.200 Entered");
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
});

test("history basis switch arriving before workspace hides mismatched rows, preserves unsent input and recovers", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    let siteConfig: Omit<
        typeof plant.current_configuration,
        "measurement_basis"
    > & {
        measurement_basis: "net_export" | "ac_generation";
    } = {
        ...plant.current_configuration,
        id: 31,
        revision: 1,
        measurement_basis: "net_export",
    };
    let historyConfig: 31 | 32 = 31;
    let failSites = false;
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() !== "GET") return route.fallback();
        if (failSites)
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Sites are temporarily unavailable."),
            });
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: { ...plant, current_configuration: siteConfig },
                    reminder: null,
                },
            ]),
        });
    });
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: basisSwitchHistory(date, historyConfig) });
    });

    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    await page
        .getByLabel("Actual production for 08:00–09:00 (MWh)")
        .fill("2.5");

    // History refreshes first to configuration 32 while /sites/ refresh fails (still holding 31 net_export).
    historyConfig = 32;
    failSites = true;
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );

    // Must never display configuration-32 rows under net_export, never spin forever, and keep unsent editor guard.
    await expect(table(page)).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Download CSV" }),
    ).toHaveCount(0);
    await expect(page.getByText("Loading production…")).toHaveCount(0);
    const workspaceAlert = page
        .locator(".production-workspace")
        .getByRole("alert");
    await expect(workspaceAlert).toBeVisible();
    await expect(
        workspaceAlert.getByRole("button", { name: "Try again" }),
    ).toBeVisible();
    const asksLeave = await page.evaluate(() => {
        const leaving = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(leaving);
        return leaving.defaultPrevented;
    });
    expect(asksLeave).toBe(true);

    // If workspace recovers with configuration 32, unsent entries are reported discarded and consistent rows load.
    failSites = false;
    siteConfig = {
        ...siteConfig,
        id: 32,
        revision: 2,
        measurement_basis: "ac_generation" as const,
    };
    await workspaceAlert.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByText(
            "The plant details changed; your unsent entries were discarded.",
        ),
    ).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("1.200 Entered");
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
    await expect(row(page, "08:00–09:00")).toContainText(
        "Energy delivered to the grid: 1.100\u00a0MWh",
    );
});

test("staged proposal draft stays preserved when history switches basis before workspace refreshes", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    let siteConfig: Omit<
        typeof plant.current_configuration,
        "measurement_basis"
    > & {
        measurement_basis: "net_export" | "ac_generation";
    } = {
        ...plant.current_configuration,
        id: 31,
        revision: 1,
        measurement_basis: "net_export",
    };
    let historyConfig: 31 | 32 = 31;
    let failSites = false;
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() !== "GET") return route.fallback();
        if (failSites)
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Sites are temporarily unavailable."),
            });
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: { ...plant, current_configuration: siteConfig },
                    reminder: null,
                },
            ]),
        });
    });
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: basisSwitchHistory(date, historyConfig) });
    });

    await openProduction(page);
    await page
        .getByRole("button", { name: "Edit 08:00–09:00", exact: true })
        .click();
    const editor = page.locator(".production-row-editor");
    await editor.getByRole("textbox").first().fill("2.5");
    await editor
        .getByRole("button", { name: "Add to change request", exact: true })
        .click();
    const draftRegion = page.getByRole("region", { name: "Change request" });
    await expect(draftRegion).toBeVisible();

    // Polling brings configuration 32 while /sites/ fails: rows hide, draft stays preserved, send is disabled.
    historyConfig = 32;
    failSites = true;
    await page.clock.fastForward(30_000);

    await expect(table(page)).toHaveCount(0);
    await expect(draftRegion).toBeVisible();
    await expect(
        draftRegion.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toBeDisabled();

    // Workspace catches up on retry: draft is discarded with notice and configuration 32 rows display.
    failSites = false;
    siteConfig = {
        ...siteConfig,
        id: 32,
        revision: 2,
        measurement_basis: "ac_generation" as const,
    };
    await page
        .locator(".production-workspace")
        .getByRole("alert")
        .getByRole("button", { name: "Try again" })
        .click();
    await expect(draftRegion).toHaveCount(0);
    await expect(
        page.getByText(
            "The plant details changed; your unsent entries were discarded.",
        ),
    ).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("Inverter output");
});

test("plant with megawatt display units shows a 15-minute import in megawatt figures in English and Turkish", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    const megawattPlant = {
        ...plant,
        display_units: {
            regime: "licensed" as const,
            energy: "MWh" as const,
            power: "MW" as const,
            dc_power: "MWp" as const,
            ac_power: "MW AC" as const,
            scale: 1 as const,
            summary_step: 0.001,
            hourly_step: 0.001,
            summary_decimals: 3,
            hourly_decimals: 3,
        },
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            measurement_basis: "ac_generation" as const,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: "ac_generation" as const,
        },
        capacity: {
            revision: 1,
            rows: [
                {
                    ...plant.capacity.rows[0]!,
                    dc_capacity_mw: 1,
                    export_limit_mw: 1,
                },
            ],
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: megawattPlant, reminder: null }]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const quarterSpecs = [
            {
                id: 71,
                start: "08:00",
                end: "08:15",
                energy: 0.125,
                otherBasis: [
                    {
                        id: 51,
                        configuration_id: 31,
                        measurement_basis: "net_export" as const,
                        starts_at: at("08:00"),
                        ends_at: at("08:15"),
                        energy_mwh: 0.118,
                        quality: "valid" as const,
                        source: "meter",
                        created_at: "2026-11-09T11:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                ],
            },
            {
                id: 72,
                start: "08:15",
                end: "08:30",
                energy: 0.15,
                otherBasis: [],
            },
            {
                id: 73,
                start: "08:30",
                end: "08:45",
                energy: 0.16,
                otherBasis: [],
            },
            {
                id: 74,
                start: "08:45",
                end: "09:00",
                energy: 0.13,
                otherBasis: [],
            },
        ];
        const quarterRows = quarterSpecs.map((spec) => ({
            starts_at: at(spec.start),
            ends_at: at(spec.end),
            revision_id: spec.id,
            observation: {
                id: spec.id,
                configuration_id: 32,
                measurement_basis: "ac_generation" as const,
                starts_at: at(spec.start),
                ends_at: at(spec.end),
                energy_mwh: spec.energy,
                quality: "valid" as const,
                source: "meter",
                created_at: "2026-11-09T12:00:00Z",
                supersedes_id: null,
                is_reverted: false,
            },
            other_basis_observations: spec.otherBasis,
            effective: {
                energy_mwh: spec.energy,
                quality: "valid" as const,
                source: "meter",
                source_kind: "manual" as const,
                provisional: false,
                aggregated: false,
            },
            revert_effective: null,
            provider_originals: [],
            can_edit: false,
            can_revert: false,
            edit_unavailable_reason: "unsupported_interval",
            can_propose: false,
            can_propose_revert: false,
            proposal_unavailable_reason: "unsupported_interval",
            pending_request_id: null,
        }));
        const midnight = Date.parse(`${date}T00:00:00+03:00`);
        const offsetIso = (ms: number) => {
            const local = new Date(ms + 3 * 3_600_000);
            return `${local.toISOString().slice(0, 19)}+03:00`;
        };
        const intervals = Array.from({ length: 24 }, (_, hour) => {
            if (hour === 8) return quarterRows;
            return [
                {
                    starts_at: offsetIso(midnight + hour * 3_600_000),
                    ends_at: offsetIso(midnight + (hour + 1) * 3_600_000),
                    revision_id: null,
                    observation: null,
                    other_basis_observations: [],
                    effective: null,
                    revert_effective: null,
                    provider_originals: [],
                    can_edit: true,
                    can_revert: false,
                    edit_unavailable_reason: null,
                    can_propose: true,
                    can_propose_revert: false,
                    proposal_unavailable_reason: null,
                    pending_request_id: null,
                },
            ];
        }).flat();
        return route.fulfill({
            json: {
                plant_id: 21,
                configuration_id: 32,
                timezone: region.timezone,
                available_start_date: date,
                available_end_date: date,
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                native_intervals: true,
                slot_scope: "full_day",
                daylight_policy: "solar",
                days: [
                    {
                        date,
                        available_count: intervals.length,
                        recorded_count: 4,
                        missing_count: intervals.length - 4,
                        sunrise: at("08:00"),
                        sunset: at("09:00"),
                        daylight_status: "normal",
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("09:00") },
                        ],
                        total_mwh: 0.565,
                        complete: false,
                    },
                ],
                intervals,
            },
        });
    });

    await openProduction(page);
    await expect(
        page.getByRole("columnheader", { name: "Actual (MWh)" }),
    ).toBeVisible();
    await expect(page.getByText("Daily total: 0.565\u00a0MWh")).toBeVisible();
    const fullDay = page.getByRole("checkbox", { name: "Show full day" });
    await expect(page.getByText(/intervals without a value/)).toHaveCount(0);
    await fullDay.check();
    await expect(page.getByText("23 intervals without a value")).toBeVisible();
    await fullDay.uncheck();
    await expect(row(page, "08:00–09:00")).toContainText("0.565");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await expect(row(page, "08:00–08:15")).toContainText("0.125 Entered");
    await expect(row(page, "08:00–08:15")).toContainText("Inverter output");
    await expect(row(page, "08:00–08:15")).toContainText(
        "Energy delivered to the grid: 0.118\u00a0MWh",
    );
    await expect(row(page, "08:15–08:30")).toContainText("0.150 Entered");
    await expect(row(page, "08:30–08:45")).toContainText("0.160 Entered");
    await expect(row(page, "08:45–09:00")).toContainText("0.130 Entered");
    await expect(
        row(page, "08:00–08:15").getByRole("button", { name: /^Edit/ }),
    ).toHaveCount(0);

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const exported = await readFile(
        await (await downloadPromise).path(),
        "utf8",
    );
    const csv = Papa.parse<string[]>(exported.trim(), {
        skipEmptyLines: true,
    }).data;
    expect(csv[0]).toContain("Actual (MWh)");
    const flatExport = csv.flat().join(" ");
    expect(flatExport).toContain("0.125");
    expect(flatExport).toContain("0.15");
    expect(flatExport).toContain("0.16");
    expect(flatExport).toContain("0.13");
    expect(flatExport).not.toContain("0.118");

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    await expect(
        page.getByRole("columnheader", { name: "Gerçekleşen (MWh)" }),
    ).toBeVisible();
    await expect(page.getByText("Günlük toplam: 0,565\u00a0MWh")).toBeVisible();
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    const trRow = (interval: string) =>
        page
            .getByRole("table", { name: "Gerçekleşen üretim değerleri" })
            .getByRole("row")
            .filter({
                has: page.getByRole("rowheader", {
                    name: interval,
                    exact: true,
                }),
            });
    await expect(trRow("08:00–08:15")).toContainText("0,125 Girilen");
    await expect(trRow("08:00–08:15")).toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(trRow("08:00–08:15")).toContainText(
        "Şebekeye verilen enerji: 0,118\u00a0MWh",
    );
    await expect(trRow("08:15–08:30")).toContainText("0,150 Girilen");
});

function quarterHourFixture(
    date: string,
    {
        extraHourly = [],
        daylightEnd = "09:00",
        totalMwh = 0.565,
    }: {
        extraHourly?: Array<{
            hour: number;
            energy?: number | null;
            otherBasis?: Record<string, unknown>[];
            canEdit?: boolean;
            editReason?: string | null;
            canPropose?: boolean;
            proposeReason?: string | null;
        }>;
        daylightEnd?: string;
        totalMwh?: number | null;
    } = {},
) {
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const quarterSpecs = [
        {
            id: 71,
            start: "08:00",
            end: "08:15",
            energy: 0.125,
            otherBasis: [
                {
                    id: 51,
                    configuration_id: 31,
                    measurement_basis: "net_export" as const,
                    starts_at: at("08:00"),
                    ends_at: at("08:15"),
                    energy_mwh: 0.118,
                    quality: "valid" as const,
                    source: "meter",
                    created_at: "2026-11-09T11:00:00Z",
                    supersedes_id: null,
                    is_reverted: false,
                },
            ],
        },
        { id: 72, start: "08:15", end: "08:30", energy: 0.15, otherBasis: [] },
        { id: 73, start: "08:30", end: "08:45", energy: 0.16, otherBasis: [] },
        { id: 74, start: "08:45", end: "09:00", energy: 0.13, otherBasis: [] },
    ];
    const quarterRows = quarterSpecs.map((spec) => ({
        starts_at: at(spec.start),
        ends_at: at(spec.end),
        revision_id: spec.id,
        observation: {
            id: spec.id,
            configuration_id: 32,
            measurement_basis: "ac_generation" as const,
            starts_at: at(spec.start),
            ends_at: at(spec.end),
            energy_mwh: spec.energy,
            quality: "valid" as const,
            source: "meter",
            created_at: "2026-11-09T12:00:00Z",
            supersedes_id: null,
            is_reverted: false,
        },
        other_basis_observations: spec.otherBasis,
        effective: {
            energy_mwh: spec.energy,
            quality: "valid" as const,
            source: "meter",
            source_kind: "manual" as const,
            provisional: false,
            aggregated: false,
        },
        revert_effective: null,
        provider_originals: [],
        can_edit: false,
        can_revert: false,
        edit_unavailable_reason: "unsupported_interval",
        can_propose: false,
        can_propose_revert: false,
        proposal_unavailable_reason: "unsupported_interval",
        pending_request_id: null,
    }));
    const extraByHour = new Map(extraHourly.map((item) => [item.hour, item]));
    const midnight = Date.parse(`${date}T00:00:00+03:00`);
    const offsetIso = (ms: number) => {
        const local = new Date(ms + 3 * 3_600_000);
        return `${local.toISOString().slice(0, 19)}+03:00`;
    };
    const intervals = Array.from({ length: 24 }, (_, hour) => {
        if (hour === 8) return quarterRows;
        const extra = extraByHour.get(hour);
        const starts_at = offsetIso(midnight + hour * 3_600_000);
        const ends_at = offsetIso(midnight + (hour + 1) * 3_600_000);
        const hasValue = extra?.energy != null;
        return [
            {
                starts_at,
                ends_at,
                revision_id: hasValue ? 80 + hour : null,
                observation: hasValue
                    ? {
                          id: 80 + hour,
                          configuration_id: 32,
                          measurement_basis: "ac_generation" as const,
                          starts_at,
                          ends_at,
                          energy_mwh: extra.energy!,
                          quality: "valid" as const,
                          source: "operator",
                          created_at: "2026-11-09T12:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      }
                    : null,
                other_basis_observations: extra?.otherBasis ?? [],
                effective: hasValue
                    ? {
                          energy_mwh: extra.energy!,
                          quality: "valid" as const,
                          source: "operator",
                          source_kind: "manual" as const,
                          provisional: false,
                          aggregated: false,
                      }
                    : null,
                revert_effective: null,
                provider_originals: [],
                can_edit: extra?.canEdit ?? true,
                can_revert: hasValue && (extra?.canEdit ?? true),
                edit_unavailable_reason: extra?.editReason ?? null,
                can_propose: extra?.canPropose ?? true,
                can_propose_revert: false,
                proposal_unavailable_reason: extra?.proposeReason ?? null,
                pending_request_id: null,
            },
        ];
    }).flat();
    const recorded = intervals.filter((item) => item.observation).length;
    return {
        plant_id: 21,
        configuration_id: 32,
        timezone: region.timezone,
        available_start_date: date,
        available_end_date: date,
        start_date: date,
        end_date: date,
        resolution_minutes: 60,
        native_intervals: true,
        slot_scope: "full_day",
        daylight_policy: "solar",
        days: [
            {
                date,
                available_count: intervals.length,
                recorded_count: recorded,
                missing_count: intervals.length - recorded,
                sunrise: at("08:00"),
                sunset: at(daylightEnd),
                daylight_status: "normal",
                daylight_windows: [
                    { starts_at: at("08:00"), ends_at: at(daylightEnd) },
                ],
                total_mwh: totalMwh,
                complete: false,
            },
        ],
        intervals,
    };
}

test("plant with kilowatt display units scales a 15-minute import and other-basis values to kWh in English and Turkish", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    const kilowattPlant = {
        ...plant,
        display_units: {
            regime: "unlicensed" as const,
            energy: "kWh" as const,
            power: "kW" as const,
            dc_power: "kWp" as const,
            ac_power: "kW AC" as const,
            scale: 1000 as const,
            summary_step: 1,
            hourly_step: 1,
            summary_decimals: 0,
            hourly_decimals: 0,
        },
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            measurement_basis: "ac_generation" as const,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: "ac_generation" as const,
        },
        capacity: {
            revision: 1,
            rows: [
                {
                    ...plant.capacity.rows[0]!,
                    dc_capacity_mw: 0.8,
                    export_limit_mw: 0.8,
                },
            ],
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: kilowattPlant, reminder: null }]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: quarterHourFixture(date) });
    });

    await openProduction(page);
    await expect(
        page.getByRole("columnheader", { name: "Actual (kWh)" }),
    ).toBeVisible();
    await expect(page.getByText("Daily total: 565\u00a0kWh")).toBeVisible();
    await expect(row(page, "08:00–09:00")).toContainText("565");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await expect(row(page, "08:00–08:15")).toContainText("125 Entered");
    await expect(row(page, "08:00–08:15")).toContainText("Inverter output");
    await expect(row(page, "08:00–08:15")).toContainText(
        "Energy delivered to the grid: 118\u00a0kWh",
    );
    await expect(row(page, "08:00–08:15")).not.toContainText("0.125");
    await expect(row(page, "08:00–08:15")).not.toContainText("0.118");
    await expect(row(page, "08:15–08:30")).toContainText("150 Entered");
    await expect(row(page, "08:30–08:45")).toContainText("160 Entered");
    await expect(row(page, "08:45–09:00")).toContainText("130 Entered");

    const downloadPromise = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download CSV" }).click();
    const exported = await readFile(
        await (await downloadPromise).path(),
        "utf8",
    );
    const csv = Papa.parse<string[]>(exported.trim(), {
        skipEmptyLines: true,
    }).data;
    expect(csv[0]).toContain("Actual (kWh)");
    const flatExport = csv.flat().join(" ");
    expect(flatExport).toContain("125");
    expect(flatExport).toContain("150");
    expect(flatExport).toContain("160");
    expect(flatExport).toContain("130");
    expect(flatExport).not.toContain("118");
    expect(flatExport).not.toContain("0.125");

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    await expect(
        page.getByRole("columnheader", { name: "Gerçekleşen (kWh)" }),
    ).toBeVisible();
    await expect(page.getByText("Günlük toplam: 565\u00a0kWh")).toBeVisible();
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    const trRow = (interval: string) =>
        page
            .getByRole("table", { name: "Gerçekleşen üretim değerleri" })
            .getByRole("row")
            .filter({
                has: page.getByRole("rowheader", {
                    name: interval,
                    exact: true,
                }),
            });
    await expect(trRow("08:00–08:15")).toContainText("125 Girilen");
    await expect(trRow("08:00–08:15")).toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(trRow("08:00–08:15")).toContainText(
        "Şebekeye verilen enerji: 118\u00a0kWh",
    );
    await expect(trRow("08:15–08:30")).toContainText("150 Girilen");
});

test("15-minute rows open under their read-only hour without any re-import banner", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const account = await mockApi(page);
    const acPlant = {
        ...plant,
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            measurement_basis: "ac_generation" as const,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: "ac_generation" as const,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: acPlant, reminder: null }]),
        }),
    );
    function groupedDay(date: string, member = false, allBlocked = false) {
        const day = quarterHourFixture(date, {
            daylightEnd: allBlocked ? "09:00" : member ? "10:00" : "11:00",
            totalMwh: null,
            extraHourly: member
                ? [{ hour: 9, energy: 0.5 }]
                : [
                      {
                          hour: 9,
                          energy: 0.4,
                          canEdit: false,
                          editReason: "observation_overlap",
                          canPropose: false,
                          proposeReason: "observation_overlap",
                      },
                      { hour: 10, energy: 0.5 },
                  ],
        });
        const intervals = day.intervals.map((item) => {
            const isQuarter =
                Date.parse(item.ends_at) - Date.parse(item.starts_at) ===
                15 * 60_000;
            const reason = allBlocked
                ? "configuration_not_current"
                : isQuarter
                  ? null
                  : item.edit_unavailable_reason;
            return {
                ...item,
                can_edit: !member && !reason,
                can_revert: !member && !reason && item.can_revert,
                edit_unavailable_reason: member ? "workspace_readonly" : reason,
                can_propose: member && !reason,
                can_propose_revert: member && !reason && item.can_revert,
                proposal_unavailable_reason: reason,
            };
        });
        return {
            ...day,
            intervals,
            days: day.days.map((d) => ({
                ...d,
                available_count: intervals.length,
                recorded_count: intervals.length,
                missing_count: 0,
                complete: false,
                total_mwh: null,
            })),
        };
    }
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: groupedDay(date) });
    });
    await openProduction(page);
    await expect(
        page.getByText("To correct 15-minute values, import the file again."),
    ).toHaveCount(0);
    await expect(row(page, "08:00–09:00").getByRole("cell").nth(1)).toHaveText(
        "",
    );
    await expect(row(page, "08:00–09:00")).toContainText("0.565");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await expect(
        row(page, "08:00–08:15").getByRole("button", {
            name: "Edit 08:00–08:15",
            exact: true,
        }),
    ).toBeEnabled();
    await expect(row(page, "09:00–10:00").getByRole("cell").nth(1)).toHaveText(
        "A saved value overlaps this interval.",
    );
    await expect(
        row(page, "10:00–11:00").getByRole("button", {
            name: "Edit 10:00–11:00",
            exact: true,
        }),
    ).toBeEnabled();

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    await expect(
        page.getByText(
            "15 dakikalık değerleri düzeltmek için dosyayı yeniden içe aktarın.",
        ),
    ).toHaveCount(0);
    const trRow = (interval: string) =>
        page
            .getByRole("table", { name: "Gerçekleşen üretim değerleri" })
            .getByRole("row")
            .filter({
                has: page.getByRole("rowheader", {
                    name: interval,
                    exact: true,
                }),
            });
    await expect(trRow("08:00–09:00").getByRole("cell").nth(1)).toHaveText("");
    await expect(trRow("09:00–10:00").getByRole("cell").nth(1)).toHaveText(
        "Kayıtlı bir değer bu aralıkla çakışıyor.",
    );

    account.current = accountWith({ language_preference: "en" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    let allBlocked = false;
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: groupedDay(date, true, allBlocked) });
    });
    await openProduction(page);
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await expect(
        row(page, "08:00–08:15").getByRole("button", {
            name: "Edit 08:00–08:15",
            exact: true,
        }),
    ).toBeEnabled();

    allBlocked = true;
    await page.clock.fastForward(30_000);
    await expect(
        page.getByRole("columnheader", { name: "Actions" }),
    ).toHaveCount(0);
    await expect(page.getByText(/Nothing on this day/)).toHaveCount(1);
});

test("row holding another basis labels missing current values and the editor field with the current basis", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    const acPlant = {
        ...plant,
        current_configuration: {
            ...plant.current_configuration,
            id: 32,
            revision: 2,
            measurement_basis: "ac_generation" as const,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: "ac_generation" as const,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: acPlant, reminder: null }]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const midnight = Date.parse(`${date}T00:00:00+03:00`);
        const offsetIso = (ms: number) => {
            const local = new Date(ms + 3 * 3_600_000);
            return `${local.toISOString().slice(0, 19)}+03:00`;
        };
        const intervals = Array.from({ length: 24 }, (_, hour) => {
            const starts_at = offsetIso(midnight + hour * 3_600_000);
            const ends_at = offsetIso(midnight + (hour + 1) * 3_600_000);
            const hasOther = hour === 9;
            const hasCurrent = hour === 10;
            return {
                starts_at,
                ends_at,
                revision_id: hasCurrent ? 90 : null,
                observation: hasCurrent
                    ? {
                          id: 90,
                          configuration_id: 32,
                          measurement_basis: "ac_generation" as const,
                          starts_at,
                          ends_at,
                          energy_mwh: 0.95,
                          quality: "valid" as const,
                          source: "operator",
                          created_at: "2026-11-09T12:00:00Z",
                          supersedes_id: null,
                          is_reverted: false,
                      }
                    : null,
                other_basis_observations: hasOther
                    ? [
                          {
                              id: 55,
                              configuration_id: 31,
                              measurement_basis: "net_export" as const,
                              starts_at,
                              ends_at,
                              energy_mwh: 2.05,
                              quality: "valid" as const,
                              source: "meter",
                              created_at: "2026-11-09T11:00:00Z",
                              supersedes_id: null,
                              is_reverted: false,
                          },
                      ]
                    : [],
                effective: hasCurrent
                    ? {
                          energy_mwh: 0.95,
                          quality: "valid" as const,
                          source: "operator",
                          source_kind: "manual" as const,
                          provisional: false,
                          aggregated: false,
                      }
                    : null,
                revert_effective: null,
                provider_originals: [],
                can_edit: true,
                can_revert: hasCurrent,
                edit_unavailable_reason: null,
                can_propose: true,
                can_propose_revert: false,
                proposal_unavailable_reason: null,
                pending_request_id: null,
            };
        });
        return route.fulfill({
            json: {
                plant_id: 21,
                configuration_id: 32,
                timezone: region.timezone,
                available_start_date: date,
                available_end_date: date,
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                native_intervals: true,
                slot_scope: "full_day",
                daylight_policy: "solar",
                days: [
                    {
                        date,
                        available_count: 24,
                        recorded_count: 1,
                        missing_count: 23,
                        sunrise: at("09:00"),
                        sunset: at("11:00"),
                        daylight_status: "normal",
                        daylight_windows: [
                            { starts_at: at("09:00"), ends_at: at("11:00") },
                        ],
                        total_mwh: null,
                        complete: false,
                    },
                ],
                intervals,
            },
        });
    });

    await openProduction(page);
    await expect(row(page, "09:00–10:00")).toContainText("—");
    await expect(row(page, "09:00–10:00")).toContainText("Inverter output");
    await expect(row(page, "09:00–10:00")).toContainText(
        "Energy delivered to the grid: 2.050\u00a0MWh",
    );
    await expect(row(page, "10:00–11:00")).not.toContainText("Inverter output");

    await row(page, "09:00–10:00")
        .getByRole("button", { name: "Edit 09:00–10:00", exact: true })
        .click();
    await expect(
        page.getByLabel(
            "Actual production for 09:00–10:00 (MWh) — Inverter output",
            { exact: true },
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    await row(page, "10:00–11:00")
        .getByRole("button", { name: "Edit 10:00–11:00", exact: true })
        .click();
    await expect(
        page.getByLabel("Actual production for 10:00–11:00 (MWh)", {
            exact: true,
        }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Üretim", exact: true }).click();
    const trRow = (interval: string) =>
        page
            .getByRole("table", { name: "Gerçekleşen üretim değerleri" })
            .getByRole("row")
            .filter({
                has: page.getByRole("rowheader", {
                    name: interval,
                    exact: true,
                }),
            });
    await expect(trRow("09:00–10:00")).toContainText(
        "İnverter çıkışındaki üretim",
    );
    await expect(trRow("09:00–10:00")).toContainText(
        "Şebekeye verilen enerji: 2,050\u00a0MWh",
    );
    await expect(trRow("10:00–11:00")).not.toContainText(
        "İnverter çıkışındaki üretim",
    );
    await trRow("09:00–10:00")
        .getByRole("button", { name: "09:00–10:00 aralığını düzenle" })
        .click();
    await expect(
        page.getByLabel(
            "09:00–10:00 aralığında gerçekleşen üretim (MWh) — İnverter çıkışındaki üretim",
            { exact: true },
        ),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const)
    for (const width of [390, 1280])
        for (const units of [unlicensed800KwUnits, licensed100MwUnits])
            test(`corrected meter readings keep distinct intervals and export only visible data in ${language} at ${width} in ${units.energy}`, async ({
                page,
            }) => {
                const errors: string[] = [];
                page.on("console", (message) => {
                    if (message.type() === "error") errors.push(message.text());
                });
                await page.setViewportSize({ width, height: 844 });
                await page.addInitScript((lang) => {
                    document.cookie = `pyracast_lang=${lang}; path=/`;
                }, language);
                const state = await productionApi(page);
                await page.route("**/api/session/", (route) =>
                    route.fulfill({
                        json: {
                            ...sessionIdentity(state.account.current),
                            language,
                        },
                    }),
                );
                const sitePlant = { ...plant, display_units: units };
                await page.route("**/api/tenants/1/sites/", (route) =>
                    route.fulfill({
                        json: paged([
                            { ...region, plant: sitePlant, reminder: null },
                        ]),
                    }),
                );
                await page.route(
                    "**/api/tenants/1/regions/11/plants/",
                    (route) => route.fulfill({ json: paged([sitePlant]) }),
                );
                const history = oneInterval(0.25);
                const at = (time: string) => `2026-11-09T${time}:00+03:00`;
                const settled = {
                    starts_at: at("10:00"),
                    ends_at: at("11:00"),
                    energy_mwh: 0.1,
                    quality: "valid",
                    source_kind: "settlement_injection",
                    provisional: false,
                };
                const next = {
                    ...settled,
                    starts_at: at("11:00"),
                    ends_at: at("12:00"),
                    energy_mwh: 0.2,
                };
                const observation = {
                    id: 1,
                    energy_mwh: 0.25,
                    quality: "valid",
                    source: "operator",
                };
                const corrected = {
                    ...history.intervals[0],
                    starts_at: at("10:30"),
                    ends_at: at("11:30"),
                    revision_id: 1,
                    observation,
                    effective: {
                        ...observation,
                        source_kind: "manual",
                        aggregated: false,
                        provisional: false,
                    },
                    provider_originals: [settled, next],
                };
                const alternative = {
                    ...next,
                    source_kind: "realtime_generation",
                    provisional: true,
                    energy_mwh: 0.3,
                };
                await page.route("**/api/**/production/?*", (route) =>
                    route.fulfill({
                        json: {
                            ...history,
                            intervals: [
                                corrected,
                                {
                                    ...corrected,
                                    starts_at: at("11:30"),
                                    ends_at: at("12:00"),
                                    revision_id: 2,
                                    observation: { ...observation, id: 2 },
                                    provider_originals: [next, alternative],
                                },
                            ],
                        },
                    }),
                );
                await page.goto(
                    "/app/w/1/plants/11/production/?date=2026-11-09",
                );
                const originals = page.locator(".production-original");
                await expect(originals).toHaveCount(4);
                await expect(originals.first()).toContainText("10:00–11:00");
                const realtime = language === "tr" ? "Geçici" : "Provisional";
                const [settledValue, provisionalValue] =
                    units.energy === "kWh"
                        ? ["200", "300"]
                        : language === "tr"
                          ? ["0,200", "0,300"]
                          : ["0.200", "0.300"];
                await expect(originals.nth(2)).toContainText(
                    `11:00–12:00: ${settledValue} · UEVM`,
                );
                await expect(originals.last()).toContainText(
                    `11:00–12:00: ${provisionalValue} · ${realtime}`,
                );
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
                const download = page.waitForEvent("download");
                await page
                    .getByRole("button", {
                        name: language === "tr" ? "CSV indir" : "Download CSV",
                    })
                    .click();
                const file = await download;
                const csv = await readFile(await file.path(), "utf8");
                const [head, first] = Papa.parse<string[]>(csv, {
                    skipEmptyLines: true,
                }).data;
                expect(head).toHaveLength(5);
                expect(head?.[2]).toContain(`(${units.energy})`);
                expect(first?.[2]?.replace(",", ".")).toBe(
                    String(0.25 * units.scale),
                );
                expect(csv + file.suggestedFilename()).not.toMatch(
                    /snapshot|collected|available_at|sha256|retrieved/i,
                );
                expect(errors).toEqual([]);
            });

test("expands quarter-hour rows under read-only hours, prefills stored precision, and runs admin grouped hour removal", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    const account = await mockApi(page);
    const kwhPlant = {
        ...plant,
        display_units: unlicensed800KwUnits,
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([{ ...region, plant: kwhPlant }]) }),
    );
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const makeQuarter = (
        id: number,
        start: string,
        end: string,
        energy: number | null,
        extra: Record<string, unknown> = {},
    ) => ({
        starts_at: at(start),
        ends_at: at(end),
        effective:
            energy == null
                ? null
                : {
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
        observation:
            energy == null
                ? null
                : {
                      id,
                      configuration_id: 31,
                      measurement_basis: "net_export",
                      starts_at: at(start),
                      ends_at: at(end),
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      created_at: `${date}T12:00:00Z`,
                      supersedes_id: null,
                      is_reverted: false,
                  },
        provider_originals: [],
        other_basis_observations: [],
        revision_id: energy == null ? null : id,
        can_edit: true,
        can_revert: energy != null,
        can_propose: false,
        can_propose_revert: false,
        edit_unavailable_reason: null,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective:
            energy == null ? null : { intervals: [], token: `v1:single-${id}` },
        ...extra,
    });

    const providerH08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 1.5,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const quarters = [
        // Hour 08:00-09:00 — 4 manual quarters over a 60m provider reading (direct grouped removal).
        makeQuarter(101, "08:00", "08:15", 0.031793, {
            provider_originals: [providerH08],
        }),
        makeQuarter(102, "08:15", "08:30", 0.25, {
            provider_originals: [providerH08],
        }),
        makeQuarter(103, "08:30", "08:45", 0.25, {
            provider_originals: [providerH08],
        }),
        makeQuarter(104, "08:45", "09:00", 0.25, {
            provider_originals: [providerH08],
        }),
        // Hour 09:00-10:00 — 4 manual quarters over hidden run-0 hour (no longer provider -> fallback).
        makeQuarter(201, "09:00", "09:15", 0.25),
        makeQuarter(202, "09:15", "09:30", 0.25),
        makeQuarter(203, "09:30", "09:45", 0.25),
        makeQuarter(204, "09:45", "10:00", 0.25),
        // Hour 10:00-11:00 — incomplete (1 missing quarter).
        makeQuarter(301, "10:00", "10:15", 0.2),
        makeQuarter(302, "10:15", "10:30", null),
        makeQuarter(303, "10:30", "10:45", 0.2),
        makeQuarter(304, "10:45", "11:00", 0.2),
        // Legacy off-grid shifted 60m row (11:30-12:30): revert-only.
        {
            ...makeQuarter(401, "11:30", "12:30", 1.0),
            can_edit: false,
            can_revert: true,
            edit_unavailable_reason: "unsupported_interval",
        },
    ];

    const previews: Record<string, unknown>[] = [];
    const changes: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: quarters.length,
                        recorded_count: quarters.length - 1,
                        missing_count: 1,
                        complete: false,
                        total_mwh: null,
                        daylight_windows: [
                            { starts_at: at("07:00"), ends_at: at("17:00") },
                        ],
                    },
                ],
                intervals: quarters,
            },
        }),
    );
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        previews.push(body);
        const hStart = body.changes[0]!.starts_at;
        const isH08 = hStart === at("08:00");
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: isH08 ? at("08:00") : at("09:00"),
                                ends_at: isH08 ? at("09:00") : at("10:00"),
                                energy_mwh: isH08 ? 1.5 : 2.0,
                                quality: "valid",
                                source_kind: isH08
                                    ? "meter"
                                    : "earlier_entered",
                                provisional: false,
                            },
                        ],
                        token: `v1:preview-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });
    await page.route("**/production/changes/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: { action: string; starts_at: string }[];
        };
        changes.push(body);
        if (
            body.changes.length === 1 &&
            body.changes[0]?.action === "revert" &&
            body.changes[0]?.starts_at === at("09:00")
        ) {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "production_partial_hour_coverage",
                    "Change all four quarters of this hour together.",
                    {
                        fields: {
                            changes:
                                "Change all four quarters of this hour together.",
                        },
                    },
                ),
            });
        }
        return route.fulfill({ status: 200, json: { ids: [999] } });
    });

    await openProduction(page);
    // Re-import notice is gone; panel Q4 verbatim unsupported_interval text appears for legacy row.
    await expect(
        page.getByText("To correct 15-minute values, import the file again."),
    ).toHaveCount(0);
    await expect(
        page.getByText(
            "Only whole 15-minute, half-hour or hourly intervals can be changed.",
        ),
    ).toBeVisible();

    // Closed-by-default hour rows (zero <details> inside <table>, zero sideways scroll at 390px).
    const h08Toggle = page.getByRole("button", { name: /^08:00.09:00$/ });
    await expect(h08Toggle).toHaveAttribute("aria-expanded", "false");
    await expect(page.locator("table details")).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
    // Incomplete hour shows "—" and "Incomplete".
    await expect(
        page.locator(".production-hour-row", { hasText: /10:00.11:00/ }),
    ).toContainText("Incomplete");

    // Expand 08:00-09:00 and open 08:00-08:15: stored precision prefill is "31.793" (EN).
    await h08Toggle.click();
    await expect(h08Toggle).toHaveAttribute("aria-expanded", "true");
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
    await page.getByRole("button", { name: /Edit 08:00.08:15/ }).click();
    await expect(page.locator(".production-row-editor input")).toHaveValue(
        "31.793",
    );

    // Direct grouped removal over 60m provider hour (replaces single remove button).
    await expect(
        page.getByRole("button", { name: /^Remove entered value for 08:00/ }),
    ).toHaveCount(0);
    await page
        .getByRole("button", {
            name: /^Remove all 4 entered values for 08:00.09:00$/,
        })
        .click();
    await expect.poll(() => previews.length).toBe(1);
    await expect(page.locator(".production-row-editor")).toContainText("1,500");
    await page
        .getByRole("button", {
            name: "Remove 4 values for 08:00–09:00",
            exact: true,
        })
        .click();
    await expect.poll(() => changes.length).toBe(1);
    expect(changes[0]).toMatchObject({
        unit: "MWh",
        changes: [
            expect.objectContaining({
                expected_revision_id: 101,
                expected_revert_token: "v1:preview-101",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 102,
                expected_revert_token: "v1:preview-102",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 103,
                expected_revert_token: "v1:preview-103",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 104,
                expected_revert_token: "v1:preview-104",
                action: "revert",
            }),
        ],
    });

    // Fallback grouped removal over hidden run-0 hour: single remove refused -> offers grouped removal.
    await page.getByRole("button", { name: /^09:00.10:00$/ }).click();
    await page.getByRole("button", { name: /Edit 09:00.09:15/ }).click();
    await page
        .getByRole("button", { name: /^Remove entered value for 09:00/ })
        .click();
    await expect(
        page.getByText("Change all four quarters of this hour together."),
    ).toBeVisible();
    await page
        .getByRole("button", {
            name: /^Remove all 4 entered values for 09:00.10:00$/,
        })
        .click();
    await expect.poll(() => previews.length).toBe(2);
    await page
        .getByRole("button", {
            name: "Remove 4 values for 09:00–10:00",
            exact: true,
        })
        .click();
    await expect.poll(() => changes.length).toBe(3);

    // Legacy off-grid row shows revert-only button and opens editor without energy input.
    const legacyRow = page.locator("tr", { hasText: "11:30" });
    await legacyRow
        .getByRole("button", { name: /Remove entered value/ })
        .click();
    await expect(page.locator(".production-row-editor input")).toHaveCount(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // Turkish locale check: prefill "31,793", panel Q4 TR unsupported_interval, zero overflow at 390px.
    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await expect(
        page.getByText(
            "Yalnızca tam 15 dakikalık, yarım saatlik veya saatlik aralıklar değiştirilebilir.",
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /08:00.08:15.*düzenle/ }).click();
    await expect(page.locator(".production-row-editor input")).toHaveValue(
        "31,793",
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
});

test("admin grouped removal handles gaps, mixed lengths, real counts, and server refusals", async ({
    page,
}) => {
    const account = await mockApi(page);
    const kwhPlant = {
        ...plant,
        display_units: unlicensed800KwUnits,
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([{ ...region, plant: kwhPlant }]) }),
    );
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const meterAt = (start: string, end: string, energy: number) => ({
        starts_at: at(start),
        ends_at: at(end),
        energy_mwh: energy,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    });
    const makeRow = (
        id: number,
        start: string,
        end: string,
        energy: number | null,
        originals: ReturnType<typeof meterAt>[] = [],
    ) => ({
        starts_at: at(start),
        ends_at: at(end),
        effective:
            energy == null
                ? null
                : {
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
        observation:
            energy == null
                ? null
                : {
                      id,
                      configuration_id: 31,
                      measurement_basis: "net_export",
                      starts_at: at(start),
                      ends_at: at(end),
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      created_at: `${date}T12:00:00Z`,
                      supersedes_id: null,
                      is_reverted: false,
                  },
        provider_originals: originals,
        other_basis_observations: [],
        revision_id: energy == null ? null : id,
        can_edit: true,
        can_revert: energy != null,
        can_propose: false,
        can_propose_revert: false,
        edit_unavailable_reason: null,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective:
            energy == null ? null : { intervals: [], token: `v1:single-${id}` },
    });

    const meter08 = meterAt("08:00", "09:00", 1.8);
    const meter09 = meterAt("09:00", "10:00", 2.0);
    const meter10 = meterAt("10:00", "11:00", 2.2);
    const meter11 = meterAt("11:00", "12:00", 2.4);
    let h08Restored = false;
    const commits: Record<string, unknown>[] = [];
    const previews: Record<string, unknown>[] = [];

    await page.route("**/api/**/production/?*", (route) => {
        const h08Rows = h08Restored
            ? [
                  {
                      starts_at: at("08:00"),
                      ends_at: at("09:00"),
                      effective: {
                          energy_mwh: 1.8,
                          quality: "valid",
                          source: "settlement_injection",
                          source_kind: "settlement_injection",
                          provisional: false,
                          aggregated: false,
                      },
                      observation: null,
                      provider_originals: [meter08],
                      other_basis_observations: [],
                      revision_id: null,
                      can_edit: true,
                      can_revert: false,
                      can_propose: false,
                      can_propose_revert: false,
                      edit_unavailable_reason: null,
                      proposal_unavailable_reason: null,
                      pending_request_id: null,
                      revert_effective: null,
                  },
              ]
            : [
                  makeRow(301, "08:00", "08:15", 0.3, [meter08]),
                  makeRow(302, "08:15", "08:30", 0.4, [meter08]),
                  makeRow(303, "08:30", "08:45", 0.5, [meter08]),
                  makeRow(304, "08:45", "09:00", null, [meter08]),
              ];
        return route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 10,
                        recorded_count: 9,
                        missing_count: h08Restored ? 0 : 1,
                        complete: h08Restored,
                        total_mwh: h08Restored ? 8.4 : null,
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("12:00") },
                        ],
                    },
                ],
                intervals: [
                    ...h08Rows,
                    // Hour 09:00-10:00: 1 half-hour + 2 quarters (3 entered values).
                    makeRow(401, "09:00", "09:30", 1.0, [meter09]),
                    makeRow(402, "09:30", "09:45", 0.5, [meter09]),
                    makeRow(403, "09:45", "10:00", 0.5, [meter09]),
                    // Hour 10:00-11:00: 2 halves ("Remove both entered values").
                    makeRow(501, "10:00", "10:30", 1.1, [meter10]),
                    makeRow(502, "10:30", "11:00", 1.1, [meter10]),
                    // Hour 11:00-12:00: 3 quarters whose grouped removal the server refuses.
                    makeRow(601, "11:00", "11:15", 0.6, [meter11]),
                    makeRow(602, "11:15", "11:30", 0.6, [meter11]),
                    makeRow(603, "11:30", "11:45", 0.6, [meter11]),
                    makeRow(604, "11:45", "12:00", null, [meter11]),
                ],
            },
        });
    });

    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        previews.push(body);
        if (body.changes.some((c) => c.expected_revision_id === 601)) {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "production_partial_hour_coverage",
                    "Change all four quarters of this hour together.",
                ),
            });
        }
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 1.8,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: `v1:grp-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });

    await page.route("**/production/changes/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        commits.push(body);
        h08Restored = true;
        return route.fulfill({
            json: { created: 3, existing: 0, ids: [901, 902, 903] },
        });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");

    // 1. Half-hour + two quarters -> label says 3.
    await page.getByRole("button", { name: /^09:00.10:00$/ }).click();
    await page.getByRole("button", { name: /Edit 09:00.09:30/ }).click();
    await expect(
        page.getByRole("button", {
            name: /^Remove all 3 entered values for 09:00.10:00$/,
        }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // 2. Two halves -> label says "Remove both entered values".
    await page.getByRole("button", { name: /Edit 10:00.10:30/ }).click();
    await expect(
        page.getByRole("button", {
            name: /^Remove both entered values for 10:00.11:00$/,
        }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // 3. Server-refused group shows server's reason and commits nothing.
    await page.getByRole("button", { name: /^11:00.12:00$/ }).click();
    await page.getByRole("button", { name: /Edit 11:00.11:15/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 3 entered values for 11:00.12:00$/,
        })
        .click();
    await expect(
        page.getByText("Change all four quarters of this hour together."),
    ).toBeVisible();
    expect(commits).toHaveLength(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();

    // 4. Three entered quarters + gap over provider hour -> offered, previewed, removed, meter effective again.
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /Edit 08:00.08:15/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 3 entered values for 08:00.09:00$/,
        })
        .click();
    await expect(page.locator(".production-row-editor")).toContainText("1,800");
    await page
        .getByRole("button", {
            name: "Remove 3 values for 08:00–09:00",
            exact: true,
        })
        .click();
    await expect.poll(() => commits.length).toBe(1);
    expect(commits[0]).toMatchObject({
        unit: "MWh",
        changes: [
            expect.objectContaining({
                expected_revision_id: 301,
                expected_revert_token: "v1:grp-301",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 302,
                expected_revert_token: "v1:grp-302",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 303,
                expected_revert_token: "v1:grp-303",
                action: "revert",
            }),
        ],
    });
    await expect(
        page.locator("tr", { hasText: /08:00.09:00/ }).first(),
    ).toContainText("1,800");

    // 5. Turkish label says real count (3) for mixed half + two quarters.
    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^09:00.10:00$/ }).click();
    await page.getByRole("button", { name: /09:00.09:30.*düzenle/ }).click();
    await expect(
        page.getByRole("button", {
            name: /^09:00.10:00 için girilen 3 değerin tamamını kaldır$/,
        }),
    ).toBeVisible();
});

test("admin grouped removal confirmation hides quarter fields and names count, hour, and restored meter reading at 390px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const kwhThree = {
        ...unlicensed800KwUnits,
        hourly_decimals: 3,
    };
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const meter08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 0.19,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const slots = [
        ["08:00", "08:15", 101],
        ["08:15", "08:30", 102],
        ["08:30", "08:45", 103],
        ["08:45", "09:00", 104],
    ] as const;

    const account = await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...region, plant: { ...plant, display_units: kwhThree } },
            ]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 4,
                        recorded_count: 4,
                        missing_count: 0,
                        complete: true,
                        total_mwh: 0.18,
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("09:00") },
                        ],
                    },
                ],
                intervals: slots.map(([start, end, id]) => ({
                    starts_at: at(start),
                    ends_at: at(end),
                    effective: {
                        energy_mwh: 0.045,
                        quality: "valid",
                        source: "operator",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id,
                        configuration_id: 31,
                        measurement_basis: "net_export",
                        starts_at: at(start),
                        ends_at: at(end),
                        energy_mwh: 0.045,
                        quality: "valid",
                        source: "operator",
                        created_at: `${date}T12:00:00Z`,
                        supersedes_id: null,
                        is_reverted: false,
                    },
                    provider_originals: [meter08],
                    other_basis_observations: [],
                    revision_id: id,
                    can_edit: true,
                    can_revert: true,
                    can_propose: false,
                    can_propose_revert: false,
                    edit_unavailable_reason: null,
                    proposal_unavailable_reason: null,
                    pending_request_id: null,
                    revert_effective: { intervals: [], token: `v1:s-${id}` },
                })),
            },
        }),
    );
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 0.19,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: `v1:grp-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });

    for (const language of ["en", "tr"] as const) {
        account.current = accountWith({ language_preference: language });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
        await page
            .getByRole("button", {
                name:
                    language === "tr"
                        ? /08:00.08:15.*düzenle/
                        : /Edit 08:00.08:15/,
            })
            .click();
        await page
            .getByRole("button", {
                name:
                    language === "tr"
                        ? /^08:00.09:00 için girilen 4 değerin tamamını kaldır$/
                        : /^Remove all 4 entered values for 08:00.09:00$/,
            })
            .click();
        const editor = page.locator(".production-row-editor");
        await expect(editor.locator("input")).toHaveCount(0);
        await expect(editor.locator("select")).toHaveCount(0);
        await expect(
            editor.getByRole("button", {
                name:
                    language === "tr"
                        ? "08:00–09:00 için 4 değeri kaldır"
                        : "Remove 4 values for 08:00–09:00",
                exact: true,
            }),
        ).toBeVisible();
        await expect(editor).toContainText(
            language === "tr"
                ? "08:00–09:00 için sayaç değeri geçerli olur: 190,000\u00a0kWh."
                : "The meter reading for 08:00–09:00 applies: 190.000\u00a0kWh.",
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
    }
});

test("coverage refusal on single quarter removal omits Reload current values at 390px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const slots = [
        ["09:00", "09:15", 201],
        ["09:15", "09:30", 202],
        ["09:30", "09:45", 203],
        ["09:45", "10:00", 204],
    ] as const;
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 4,
                        recorded_count: 4,
                        missing_count: 0,
                        complete: true,
                        total_mwh: 1.0,
                        daylight_windows: [
                            { starts_at: at("09:00"), ends_at: at("10:00") },
                        ],
                    },
                ],
                intervals: slots.map(([start, end, id]) => ({
                    starts_at: at(start),
                    ends_at: at(end),
                    effective: {
                        energy_mwh: 0.25,
                        quality: "valid",
                        source: "operator",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id,
                        configuration_id: 31,
                        measurement_basis: "net_export",
                        starts_at: at(start),
                        ends_at: at(end),
                        energy_mwh: 0.25,
                        quality: "valid",
                        source: "operator",
                        created_at: `${date}T12:00:00Z`,
                        supersedes_id: null,
                        is_reverted: false,
                    },
                    provider_originals: [],
                    other_basis_observations: [],
                    revision_id: id,
                    can_edit: true,
                    can_revert: true,
                    can_propose: false,
                    can_propose_revert: false,
                    edit_unavailable_reason: null,
                    proposal_unavailable_reason: null,
                    pending_request_id: null,
                    revert_effective: { intervals: [], token: `v1:s-${id}` },
                })),
            },
        }),
    );
    await page.route("**/production/changes/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody(
                "production_partial_hour_coverage",
                "Change all four quarters of this hour together.",
            ),
        }),
    );

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^09:00.10:00$/ }).click();
    await page.getByRole("button", { name: /Edit 09:00.09:15/ }).click();
    await page
        .getByRole("button", { name: /^Remove entered value for 09:00/ })
        .click();
    const editor = page.locator(".production-row-editor");
    await expect(
        editor.getByText("Change all four quarters of this hour together."),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", {
            name: /^Remove all 4 entered values for 09:00.10:00$/,
        }),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", { name: "Reload current values" }),
    ).toHaveCount(0);
});

test("hour meter reading appears once on the hour row and closed hour cells align at 390px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const kwhThree = {
        ...unlicensed800KwUnits,
        hourly_decimals: 3,
    };
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const meter08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 0.19,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const makeQuarter = (
        id: number,
        start: string,
        end: string,
        originals: (typeof meter08)[],
    ) => ({
        starts_at: at(start),
        ends_at: at(end),
        effective: {
            energy_mwh: 0.045,
            quality: "valid",
            source: "operator",
            source_kind: "manual",
            provisional: false,
            aggregated: false,
        },
        observation: {
            id,
            configuration_id: 31,
            measurement_basis: "net_export",
            starts_at: at(start),
            ends_at: at(end),
            energy_mwh: 0.045,
            quality: "valid",
            source: "operator",
            created_at: `${date}T12:00:00Z`,
            supersedes_id: null,
            is_reverted: false,
        },
        provider_originals: originals,
        other_basis_observations: [],
        revision_id: id,
        can_edit: true,
        can_revert: true,
        can_propose: false,
        can_propose_revert: false,
        edit_unavailable_reason: null,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective: { intervals: [], token: `v1:s-${id}` },
    });

    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...region, plant: { ...plant, display_units: kwhThree } },
            ]),
        }),
    );
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 8,
                        recorded_count: 8,
                        missing_count: 0,
                        complete: true,
                        total_mwh: 0.36,
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("10:00") },
                        ],
                    },
                ],
                intervals: [
                    makeQuarter(101, "08:00", "08:15", [meter08]),
                    makeQuarter(102, "08:15", "08:30", [meter08]),
                    makeQuarter(103, "08:30", "08:45", [meter08]),
                    makeQuarter(104, "08:45", "09:00", [meter08]),
                    makeQuarter(201, "09:00", "09:15", []),
                    makeQuarter(202, "09:15", "09:30", []),
                    makeQuarter(203, "09:30", "09:45", []),
                    makeQuarter(204, "09:45", "10:00", []),
                ],
            },
        }),
    );

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    const h08Row = page.locator(".production-hour-row", {
        hasText: /08:00.09:00/,
    });
    const h09Row = page.locator(".production-hour-row", {
        hasText: /09:00.10:00/,
    });
    await expect(h08Row).toContainText("Meter: 190.000");
    // V8: In closed hour rows, time label and hour total align vertically.
    const alignDelta = await h09Row.evaluate((tr) => {
        const label = tr.querySelector(
            ".production-hour-toggle span:last-child",
        );
        const value = tr.querySelector(".production-value");
        if (!label || !value) return 999;
        const lr = label.getBoundingClientRect();
        const vr = value.getBoundingClientRect();
        const lMid = lr.top + lr.height / 2;
        const vMid = vr.top + vr.height / 2;
        return Math.abs(lMid - vMid);
    });
    expect(alignDelta).toBeLessThanOrEqual(3);

    // Expanding 08:00-09:00 must NOT repeat the meter reading under any quarter row.
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await expect(page.getByText(/Meter: 190\.000/)).toHaveCount(1);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    test(`an empty day of null slots hides empty controls, puts upload above the fold and keeps manual entry while an all-zero day stays populated in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
        await signIn(page, { language, role: "admin" });
        await page.route("**/production-source/", (route) =>
            route.fulfill({ json: { update_failed: false } }),
        );
        let measuredZero = false;
        await page.route("**/api/**/production/?*", (route) => {
            const url = new URL(route.request().url());
            const day = url.searchParams.get("start_date") ?? "2026-11-09";
            const dayStartMs =
                day === "2026-11-08"
                    ? Date.parse("2026-11-07T21:00:00Z")
                    : Date.parse("2026-11-08T21:00:00Z");
            const intervals = Array.from({ length: 24 }, (_, hour) => {
                const start = new Date(
                    dayStartMs + hour * 3_600_000,
                ).toISOString();
                const end = new Date(
                    Date.parse(start) + 3_600_000,
                ).toISOString();
                return {
                    starts_at: start,
                    ends_at: end,
                    revision_id: measuredZero ? hour + 1 : null,
                    effective: measuredZero
                        ? {
                              energy_mwh: 0,
                              quality: "valid",
                              source: "meter",
                              provisional: false,
                              aggregated: false,
                          }
                        : null,
                    observation: null,
                    provider_originals: [],
                    other_basis_observations: [],
                    can_edit: true,
                    can_revert: false,
                    can_propose: false,
                    can_propose_revert: false,
                    pending_request_id: null,
                };
            });
            return route.fulfill({
                json: {
                    plant_id: 11,
                    configuration_id: 31,
                    timezone: "Europe/Istanbul",
                    available_start_date: measuredZero ? day : null,
                    available_end_date: measuredZero ? day : null,
                    start_date: day,
                    end_date: day,
                    resolution_minutes: 60,
                    days: [
                        {
                            date: day,
                            total_mwh: measuredZero ? 0 : null,
                            daylight_windows: [
                                {
                                    starts_at: new Date(
                                        dayStartMs + 7 * 3_600_000,
                                    ).toISOString(),
                                    ends_at: new Date(
                                        dayStartMs + 17 * 3_600_000,
                                    ).toISOString(),
                                },
                            ],
                        },
                    ],
                    intervals,
                },
            });
        });
        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        await expect(
            page.getByText(
                tr
                    ? "Bu gün için üretim değeri yok."
                    : "No production values for this day.",
                { exact: true },
            ),
        ).toBeVisible();
        // No duplicate missing-intervals line on an empty day.
        await expect(
            page.getByText(tr ? /aralıkta değer yok/ : /without a value/),
        ).toHaveCount(0);
        await expect(
            page.getByRole("checkbox", {
                name: tr ? "Tüm günü göster" : "Show full day",
            }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("button", {
                name: tr ? "CSV indir" : "Download CSV",
            }),
        ).toHaveCount(0);
        const upload = page.getByRole("button", {
            name: tr ? "Üretim dosyası yükle" : "Upload production file",
            exact: true,
        });
        await expect(upload).toBeVisible();
        await expect(upload).toBeInViewport();
        await expect(upload).not.toHaveClass(/\bsecondary\b/);
        // Manual entry of the first reading stays possible in the slots below.
        await expect(
            page.getByRole("button", {
                name: tr ? "08:00–09:00 aralığını düzenle" : "Edit 08:00–09:00",
                exact: true,
            }),
        ).toBeVisible();
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        // A measured all-zero day is not empty: show total, full-day toggle, CSV and secondary footer upload.
        measuredZero = true;
        await page
            .getByLabel(tr ? "Gün" : "Day", { exact: true })
            .fill("2026-11-08");
        await expect(
            page.getByText(
                tr
                    ? "Günlük toplam: 0,00\u00a0MWh"
                    : "Daily total: 0.00\u00a0MWh",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("checkbox", {
                name: tr ? "Tüm günü göster" : "Show full day",
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: tr ? "CSV indir" : "Download CSV",
            }),
        ).toBeVisible();
        await expect(upload).toHaveClass(/\bsecondary\b/);
    });
}

test("quarter-hour production table renders outage, curtailed, provisional, incomplete, pending and staged hour tags", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await signIn(page, { language: "en", role: "viewer" });
    await page.route("**/production-source/", (route) =>
        route.fulfill({ json: { update_failed: false } }),
    );
    const wideMeter = {
        source_kind: "epias_settlement",
        starts_at: "2026-11-09T05:00:00Z",
        ends_at: "2026-11-09T07:00:00Z",
        energy_mwh: 380,
        provisional: true,
    };
    const q = (
        id: number,
        start: string,
        end: string,
        {
            energy = 10,
            quality = "valid",
            provisional = false,
            pending = null,
            originals = [],
            effectiveNull = false,
        }: {
            energy?: number;
            quality?: "valid" | "outage" | "curtailed" | "invalid";
            provisional?: boolean;
            pending?: number | null;
            originals?: (typeof wideMeter)[];
            effectiveNull?: boolean;
        } = {},
    ) => ({
        starts_at: `2026-11-09T${start}:00Z`,
        ends_at: `2026-11-09T${end}:00Z`,
        revision_id: effectiveNull ? null : id,
        effective: effectiveNull
            ? null
            : {
                  energy_mwh: energy,
                  quality,
                  source: originals.length ? "manual" : "meter",
                  provisional,
                  aggregated: false,
              },
        observation: originals.length
            ? {
                  id,
                  energy_mwh: energy,
                  quality,
                  source: "manual",
                  note: "",
                  updated_at: "2026-11-09T10:00:00Z",
                  can_revert: true,
              }
            : null,
        provider_originals: originals,
        other_basis_observations: [],
        can_edit: false,
        can_revert: false,
        can_propose: pending == null,
        can_propose_revert: false,
        pending_request_id: pending,
    });

    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                available_start_date: "2026-11-09",
                available_end_date: "2026-11-09",
                start_date: "2026-11-09",
                end_date: "2026-11-09",
                resolution_minutes: 15,
                days: [
                    {
                        date: "2026-11-09",
                        total_mwh: 40,
                        daylight_windows: [
                            {
                                starts_at: "2026-11-09T04:00:00Z",
                                ends_at: "2026-11-09T14:00:00Z",
                            },
                        ],
                    },
                ],
                intervals: [
                    q(101, "05:00", "05:15", {
                        quality: "outage",
                        originals: [wideMeter],
                    }),
                    q(102, "05:15", "05:30", { quality: "curtailed" }),
                    q(103, "05:30", "05:45", { provisional: true }),
                    q(104, "05:45", "06:00", { pending: 55 }),
                    q(201, "06:00", "06:15", { effectiveNull: true }),
                    q(202, "06:15", "06:30", { quality: "invalid" }),
                    q(203, "06:30", "06:45", { effectiveNull: true }),
                    q(204, "06:45", "07:00", { effectiveNull: true }),
                ],
            },
        }),
    );

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    const h08Row = page.locator(".production-hour-row", {
        hasText: /08:00.09:00/,
    });
    const h09Row = page.locator(".production-hour-row", {
        hasText: /09:00.10:00/,
    });
    await expect(h08Row).toContainText("Outage");
    await expect(h08Row).toContainText("Curtailed");
    await expect(h08Row).toContainText("Provisional");
    await expect(h08Row).toContainText("Pending");
    await expect(h08Row).toContainText("08:00–10:00");
    await expect(h09Row).toContainText("Incomplete");
    await expect(h09Row.locator(".production-value")).toHaveText("—");

    // Expand 08:00-09:00 and stage one quarter change as a viewer to exercise staged_short.
    await h08Row.getByRole("button").click();
    await page
        .getByRole("button", { name: "Edit 08:15–08:30", exact: true })
        .click();
    await page.getByLabel("Actual production for 08:15–08:30 (MWh)").fill("12");
    await page
        .getByRole("button", { name: "Add to change request", exact: true })
        .click();
    await expect(h08Row).toContainText("1 staged");
});

test("direct grouped removal handles preview error, commit refusal, unconfirmed network drop, orphaned poll failure and confirmation", async ({
    page,
}) => {
    await mockApi(page);
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const slots = [
        ["08:00", "08:15", 301],
        ["08:15", "08:30", 302],
        ["08:30", "08:45", 303],
        ["08:45", "09:00", 304],
    ] as const;

    let restored = false;
    let lockedByOther = false;
    let historyReads = 0;
    await page.route("**/api/**/production/?*", (route) => {
        historyReads += 1;
        return route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: restored ? 1 : 4,
                        recorded_count: restored ? 1 : 4,
                        missing_count: 0,
                        complete: true,
                        total_mwh: restored ? 1.8 : 1.0,
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("09:00") },
                        ],
                    },
                ],
                intervals: restored
                    ? [
                          {
                              starts_at: at("08:00"),
                              ends_at: at("09:00"),
                              effective: {
                                  energy_mwh: 1.8,
                                  quality: "valid",
                                  source: "meter",
                                  source_kind: "settlement_injection",
                                  provisional: false,
                                  aggregated: false,
                              },
                              observation: null,
                              revision_id: null,
                              provider_originals: [
                                  {
                                      starts_at: at("08:00"),
                                      ends_at: at("09:00"),
                                      energy_mwh: 1.8,
                                      quality: "valid",
                                      source_kind: "settlement_injection",
                                      provisional: false,
                                  },
                              ],
                              other_basis_observations: [],
                              can_edit: true,
                              can_revert: false,
                              can_propose: false,
                              can_propose_revert: false,
                              edit_unavailable_reason: null,
                              proposal_unavailable_reason: null,
                              pending_request_id: null,
                              revert_effective: null,
                          },
                      ]
                    : slots.map(([start, end, id]) => ({
                          starts_at: at(start),
                          ends_at: at(end),
                          effective: {
                              energy_mwh: 0.25,
                              quality: "valid",
                              source: "operator",
                              source_kind: "manual",
                              provisional: false,
                              aggregated: false,
                          },
                          observation: {
                              id,
                              energy_mwh: 0.25,
                              quality: "valid",
                              source: "operator",
                          },
                          revision_id: id,
                          provider_originals: [
                              {
                                  starts_at: at("08:00"),
                                  ends_at: at("09:00"),
                                  energy_mwh: 1.8,
                                  quality: "valid",
                                  source_kind: "settlement_injection",
                                  provisional: false,
                              },
                          ],
                          other_basis_observations: [],
                          can_edit: !lockedByOther,
                          can_revert: !lockedByOther,
                          can_propose: false,
                          can_propose_revert: false,
                          edit_unavailable_reason: lockedByOther
                              ? "workspace_readonly"
                              : null,
                          proposal_unavailable_reason: null,
                          pending_request_id: null,
                          revert_effective: {
                              intervals: [],
                              token: `v1:${id}`,
                          },
                      })),
            },
        });
    });

    let previewAttempt = 0;
    await page.route("**/production/changes/preview/", (route) => {
        previewAttempt += 1;
        if (previewAttempt === 1)
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Preview unavailable."),
            });
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 1.8,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: `v1:grp-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });

    let commitAttempt = 0;
    let releaseOrphanedCommit!: () => void;
    let reachedOrphanedCommit!: () => void;
    const orphanCommitHeld = new Promise<void>((resolve) => {
        releaseOrphanedCommit = resolve;
    });
    const orphanCommitReached = new Promise<void>((resolve) => {
        reachedOrphanedCommit = resolve;
    });
    await page.route("**/production/changes/", async (route) => {
        commitAttempt += 1;
        if (commitAttempt === 1)
            return route.fulfill({
                status: 409,
                json: errorBody("conflict", "Group values changed meanwhile."),
            });
        if (commitAttempt === 2) return route.abort("failed");
        if (commitAttempt === 3) {
            reachedOrphanedCommit();
            await orphanCommitHeld;
            return route.fulfill({
                status: 409,
                json: errorBody("conflict", "Orphaned group write refused."),
            });
        }
        restored = true;
        return route.fulfill({
            json: { created: 4, existing: 0, ids: [901, 902, 903, 904] },
        });
    });

    await page.goto(`/app/w/1/plants/11/production/?date=${date}`);
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /Edit 08:00.08:15/ }).click();

    const editor = page.locator(".production-row-editor");
    const previewButton = editor.getByRole("button", {
        name: /^Remove all 4 entered values for 08:00.09:00$/,
    });
    const confirmButton = editor.getByRole("button", {
        name: "Remove 4 values for 08:00–09:00",
        exact: true,
    });

    // 1. Preview failure shows server error; reloading current values restores editing.
    await previewButton.click();
    await expect(editor).toContainText("Preview unavailable.");
    await editor
        .getByRole("button", { name: "Reload current values", exact: true })
        .click();

    // 2. Preview succeeds; first commit refused with 409.
    await previewButton.click();
    await expect(confirmButton).toBeVisible();
    await confirmButton.click();
    await expect(editor).toContainText("Group values changed meanwhile.");
    await editor
        .getByRole("button", { name: "Reload current values", exact: true })
        .click();

    // 3. Second commit drops (UnconfirmedError) and triggers a background reload.
    const readsBeforeDrop = historyReads;
    await previewButton.click();
    await expect(confirmButton).toBeVisible();
    await confirmButton.click();
    await expect.poll(() => historyReads).toBeGreaterThan(readsBeforeDrop);
    await editor
        .getByRole("button", { name: "Reload current values", exact: true })
        .click();

    // 4. Third commit is orphaned by a background visibility refetch revoking access, then fails.
    await previewButton.click();
    await expect(confirmButton).toBeVisible();
    await confirmButton.click();
    await orphanCommitReached;
    lockedByOther = true;
    await page.clock.fastForward(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(editor).toContainText(
        "This interval changed and can no longer be edited.",
    );
    releaseOrphanedCommit();
    await expect(editor).toContainText("Orphaned group write refused.");
    await editor.getByRole("button", { name: "Cancel", exact: true }).click();

    // 5. Access returns; fourth commit succeeds and restores the meter reading.
    lockedByOther = false;
    await page.clock.fastForward(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await page.getByRole("button", { name: /Edit 08:00.08:15/ }).click();
    await previewButton.click();
    await expect(confirmButton).toBeVisible();
    await confirmButton.click();
    await expect(editor).toHaveCount(0);
    await expect(
        page.locator("tr", { hasText: /08:00.09:00/ }).first(),
    ).toContainText("1.800");
});

test("production editor validates invalid energy, confirms decimal comma and refuses configuration mismatch on stale reload", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await mockApi(page);
    const date = "2026-11-09";
    let configId = 31;
    let saves = 0;
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: configId,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 1,
                        recorded_count: 1,
                        missing_count: 0,
                        complete: true,
                        total_mwh: 1.0,
                        daylight_windows: [
                            {
                                starts_at: `${date}T08:00:00+03:00`,
                                ends_at: `${date}T09:00:00+03:00`,
                            },
                        ],
                    },
                ],
                intervals: [
                    {
                        starts_at: `${date}T08:00:00+03:00`,
                        ends_at: `${date}T09:00:00+03:00`,
                        effective: {
                            energy_mwh: 1.0,
                            quality: "valid",
                            source: "meter",
                            source_kind: "settlement_injection",
                            provisional: false,
                            aggregated: false,
                        },
                        observation: null,
                        revision_id: 10,
                        provider_originals: [],
                        other_basis_observations: [],
                        can_edit: true,
                        can_revert: false,
                        can_propose: false,
                        can_propose_revert: false,
                        edit_unavailable_reason: null,
                        proposal_unavailable_reason: null,
                        pending_request_id: null,
                        revert_effective: null,
                    },
                ],
            },
        }),
    );
    await page.route("**/production/changes/", (route) => {
        saves += 1;
        return route.fulfill({
            status: 409,
            json: errorBody("conflict", "Value changed elsewhere."),
        });
    });

    await page.goto(`/app/w/1/plants/11/production/?date=${date}`);
    await page.getByRole("button", { name: /Edit 08:00.09:00/ }).click();
    const editor = page.locator(".production-row-editor");
    const input = editor.getByLabel(/Actual production/);
    const saveButton = editor.getByRole("button", {
        name: "Save",
        exact: true,
    });

    // 1. Invalid energy text shows client validation error without posting.
    await input.fill("not-a-number");
    await saveButton.click();
    await expect(editor).toContainText(
        "Enter zero or a positive value in MWh.",
    );
    expect(saves).toBe(0);

    // 2. Ambiguous thousands comma in English requires confirmation, then posts and hits 409 conflict.
    await input.fill("1,234");
    await saveButton.click();
    await editor
        .getByRole("button", { name: "Use 1.234 MWh", exact: true })
        .click();
    await saveButton.click();
    await expect.poll(() => saves).toBe(1);
    await expect(editor).toContainText("Value changed elsewhere.");

    // 3. Reloading current values when the plant configuration changed shows update_failed.
    configId = 99;
    await editor
        .getByRole("button", { name: "Reload current values", exact: true })
        .click();
    await expect(page.locator("main .notice.error")).toContainText(
        "Production readings couldn't be updated.",
    );
});

test("viewer staging validates ambiguous comma, invalid energy and excess decimals before adding to change request", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await signIn(page, { language: "en", role: "viewer" });
    const date = "2026-11-09";
    await page.route("**/production-source/", (route) =>
        route.fulfill({ json: { update_failed: false } }),
    );
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        available_count: 1,
                        recorded_count: 1,
                        missing_count: 0,
                        complete: true,
                        total_mwh: 1.0,
                        daylight_windows: [
                            {
                                starts_at: `${date}T08:00:00+03:00`,
                                ends_at: `${date}T09:00:00+03:00`,
                            },
                        ],
                    },
                ],
                intervals: [
                    {
                        starts_at: `${date}T08:00:00+03:00`,
                        ends_at: `${date}T09:00:00+03:00`,
                        effective: {
                            energy_mwh: 1.0,
                            quality: "valid",
                            source: "meter",
                            source_kind: "settlement_injection",
                            provisional: false,
                            aggregated: false,
                        },
                        observation: null,
                        revision_id: 10,
                        provider_originals: [],
                        other_basis_observations: [],
                        can_edit: false,
                        can_revert: false,
                        can_propose: true,
                        can_propose_revert: false,
                        edit_unavailable_reason: "workspace_readonly",
                        proposal_unavailable_reason: null,
                        pending_request_id: null,
                        revert_effective: null,
                    },
                ],
            },
        }),
    );

    await page.goto(`/app/w/1/plants/11/production/?date=${date}`);
    await page.getByRole("button", { name: /Edit 08:00.09:00/ }).click();
    const editor = page.locator(".production-row-editor");
    const input = editor.getByLabel(/Actual production/);
    const stageButton = editor.getByRole("button", {
        name: "Add to change request",
        exact: true,
    });

    // 1. Ambiguous comma triggers confirmation warning.
    await input.fill("1,234");
    await stageButton.click();
    await expect(
        editor.getByRole("button", { name: "Use 1.234 MWh", exact: true }),
    ).toBeVisible();

    // 2. Invalid text triggers invalid_energy.
    await input.fill("abc");
    await stageButton.click();
    await expect(editor).toContainText(
        "Enter zero or a positive value in MWh.",
    );

    // 3. Too many decimals triggers too_many_decimals.
    await input.fill("1.23456");
    await stageButton.click();
    await expect(editor).toContainText("Enter up to 3 decimal places.");

    // 4. Valid value stages cleanly.
    await input.fill("1.25");
    await stageButton.click();
    await expect(editor).toHaveCount(0);
    await expect(
        page.getByRole("region", { name: "Change request", exact: true }),
    ).toContainText("1.25");
});
