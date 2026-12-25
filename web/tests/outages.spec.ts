import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    accountWith,
    answer,
    defaultDisplayUnits,
    defaultRowLayout,
    missingPerformanceDay,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
    type AccountState,
    type Mock,
} from "./support/workspace";
import { errorBody } from "./support/errors";
import type { components } from "../src/lib/schema";
import { downloadedRecords } from "./support/workbook";

type Schemas = components["schemas"];

const proposed = answer("ChangeRequestOutput", {
    id: 9,
    kind: "incident",
    status: "pending",
});

test.use({ timezoneId: "Europe/Istanbul" });

// A partial record covers whole plant days from 3 November; any other record starts at 11:00 on 11 November.
const PARTIAL_START = "2026-11-02T21:00:00.000Z";
const isPartialEffect = (effect: unknown) =>
    effect === "stations_out" || effect === "reduced_capacity";

async function workspace(
    page: Page,
    configurationChanged = false,
    {
        configured = true,
        role = "admin",
        timezone = "Europe/Istanbul",
        stations = 28,
        language = "en",
        capacityRows,
    }: {
        configured?: boolean;
        role?: "admin" | "viewer";
        timezone?: string;
        stations?: number | null;
        language?: "en" | "tr";
        capacityRows?: Schemas["CapacityRowOutput"][];
    } = {},
) {
    const paged = <T>(results: T[]) => ({
        results,
        count: results.length,
        next: null,
        previous: null,
    });
    let incident: Mock<Schemas["IncidentOutput"]> | null = null;
    let createdUnder: string | undefined;
    let creations = 0;
    let outageReads = 0;
    let partialReads = 0;
    let conflict = false;
    let dropAnswer: (() => void) | null = null;
    const proposals: unknown[] = [];
    const configuration = {
        id: 31,
        revision: 1,
        created_at: "2026-01-01T00:00:00Z",
        inverter_capacity_mw: 4,
        measurement_basis: "net_export",
        mounting_type: "tracking",
        production_start: "2026-01-01",
    };
    const region = {
        id: 11,
        name: "Outage region",
        latitude: 36.9,
        longitude: 30.7,
        timezone,
        revision: 1,
        status: "approved",
    };
    await page.clock.setFixedTime(new Date("2026-11-11T12:00:00Z"));
    await page.route("**/api/**", async (route) => {
        const path = new URL(route.request().url()).pathname;
        const method = route.request().method();
        let data: unknown;
        if (path === "/api/session/")
            data = {
                user: { id: 1, username: "user", email: "user@example.test" },
                csrf_token: "token",
                language,
            };
        else if (path === "/api/tenants/")
            data = paged([tenantRow({ id: 1, name: "Tenant", role })]);
        else if (path.endsWith("/change-requests/incidents/")) {
            proposals.push(route.request().postDataJSON());
            data = proposed;
        } else if (path.endsWith("/change-requests/")) data = paged([]);
        else if (path.endsWith("/sites/"))
            data = paged([
                {
                    ...region,
                    plant: {
                        id: 21,
                        name: "Outage plant",
                        region_id: 11,
                        display_units: defaultDisplayUnits,
                        current_configuration: configured
                            ? configuration
                            : null,
                        parameters: configuration,
                        capacity: {
                            revision: 1,
                            rows: capacityRows ?? [
                                {
                                    ...defaultRowLayout,
                                    entry: 1,
                                    first_day: "2026-01-01",
                                    state: "current",
                                    dc_capacity_mw: 5,
                                    export_limit_mw: 4,
                                    inverter_station_count: stations,
                                },
                            ],
                        },
                        parameters_revision: 1,
                        forecast_interval_minutes: 60,
                    },
                },
            ]);
        else if (path.endsWith("/performance/"))
            data = answer("PerformanceOutput", {
                start_date: "2026-01-01",
                end_date: "2026-01-01",
                comparison_interval_minutes: 60,
                days: [missingPerformanceDay("2026-01-01")],
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                requested_days: 1,
            });
        else if (path.endsWith("/outage-candidates/") && method === "GET")
            data = answer("OutageCandidatePage", {
                ...paged([]),
            });
        else if (path.endsWith("/outages/") && method === "GET") {
            const openOnly =
                new URL(route.request().url()).searchParams.get("scope") ===
                "open_loss";
            if (openOnly) partialReads++;
            else outageReads++;
            const results =
                incident &&
                (!openOnly ||
                    (incident.status === "active" &&
                        isPartialEffect(incident.effect)))
                    ? [
                          {
                              ...incident,
                              pending_request_id: null,
                              pending_return_request_id: null,
                              open_loss_question:
                                  incident.status === "active" &&
                                  isPartialEffect(incident.effect)
                                      ? ("still_so" as const)
                                      : null,
                              open_loss_next_ask_on: null,
                              open_loss_answer_id: null,
                              open_loss_recorded_by: null,
                              open_loss_confirmed_on: null,
                          },
                      ]
                    : [];
            data = answer("IncidentPage", {
                results,
                count: results.length,
                next: null,
                previous: null,
                ...(role === "admin"
                    ? {
                          can_propose: false,
                          proposal_unavailable_reason: "admin_edits_directly",
                      }
                    : {
                          can_propose: configured,
                          proposal_unavailable_reason: configured
                              ? null
                              : "configuration_unavailable",
                      }),
            });
        } else if (path.includes("/outages/")) {
            expect(route.request().headers()["x-csrftoken"]).toBe("token");
            const body = route.request().postDataJSON();
            const refuseStale = () =>
                route.fulfill({
                    status: 409,
                    json: answer("IncidentConflict", {
                        ...errorBody(
                            "incident_revision_changed",
                            "The outage changed in the meantime. Check its current values and save again.",
                        ),
                        current: {
                            ...incident,
                            pending_request_id: null,
                            pending_return_request_id: null,
                            open_loss_question:
                                incident?.status === "active" &&
                                isPartialEffect(incident.effect)
                                    ? ("still_so" as const)
                                    : null,
                            open_loss_next_ask_on: null,
                            open_loss_answer_id: null,
                            open_loss_recorded_by: null,
                            open_loss_confirmed_on: null,
                        },
                    }),
                });
            if (conflict) {
                conflict = false;
                incident = {
                    ...incident,
                    title: "Changed meanwhile",
                    revision: Number(incident?.revision) + 1,
                };
                await refuseStale();
                return;
            }
            if (method === "POST" && path.endsWith("/outages/")) {
                const { idempotency_key, ...values } = body;
                expect(values.starts_at).toBe(
                    isPartialEffect(values.effect)
                        ? PARTIAL_START
                        : "2026-11-11T08:00:00.000Z",
                );
                if (!incident || idempotency_key !== createdUnder) {
                    creations++;
                    createdUnder = idempotency_key;
                    incident = {
                        ...values,
                        id: 51,
                        revision: 1,
                        declared_configuration_id: configurationChanged
                            ? 30
                            : 31,
                        status: values.ends_at ? "resolved" : "active",
                        created_at: "2026-11-11T12:00:00Z",
                        updated_at: "2026-11-11T12:00:00Z",
                    };
                }
            } else {
                const { expected_revision, ...values } = body;
                if (expected_revision !== incident?.revision) {
                    await refuseStale();
                    return;
                }
                incident = {
                    ...incident,
                    ...values,
                    revision: Number(incident?.revision) + 1,
                };
                const update = route.request().method() === "PUT";
                const finished =
                    path.endsWith("/cancel/") || path.endsWith("/resolve/");
                incident = {
                    ...incident,
                    ...(finished ? { expected_return_on: null } : {}),
                    ...(update && !incident?.ends_at
                        ? { declared_configuration_id: configuration.id }
                        : {}),
                    status: path.endsWith("/cancel/")
                        ? "cancelled"
                        : incident?.ends_at
                          ? "resolved"
                          : "active",
                };
            }
            data = incident;
            if (dropAnswer) {
                const dropped = dropAnswer;
                dropAnswer = null;
                await route.abort("failed");
                dropped();
                return;
            }
        } else if (path.endsWith("/forecast/")) {
            const unknownImpact = incident?.effect === "unknown";
            const intervals = [0, 2, 0].map((power, index) => ({
                start: `2026-11-12T${String(index + 8).padStart(2, "0")}:00:00Z`,
                end: `2026-11-12T${String(index + 9).padStart(2, "0")}:00:00Z`,
                mean_power_mw: power,
                energy_mwh: power,
                quality_flags: [],
            }));
            const result = {
                complete: true,
                energy_mwh: 2,
                partial_energy_mwh: 2,
                coverage_fraction: 1,
                intervals,
                quality_flags: [],
            };
            data = {
                date: "2026-11-12",
                timezone: region.timezone,
                freshness: "fresh",
                source_kind: "forecasts",
                result,
                outage_scenario:
                    incident?.status === "active" &&
                    !isPartialEffect(incident.effect)
                        ? {
                              evaluated_at: "2026-11-11T12:00:00Z",
                              status: unknownImpact
                                  ? "unknown_impact"
                                  : "estimated",
                              incident_revision_ids: [incident?.revision],
                              incidents: [
                                  {
                                      id: incident.id,
                                      revision: incident.revision,
                                      kind: incident.kind,
                                      starts_at: incident.starts_at,
                                      ends_at: incident.ends_at,
                                      effect: incident.effect,
                                      stations_out: incident.stations_out,
                                      available_dc_mw: incident.available_dc_mw,
                                      declared_configuration_id:
                                          incident.declared_configuration_id,
                                  },
                              ],
                              result: {
                                  ...result,
                                  energy_mwh: unknownImpact ? null : 0,
                                  partial_energy_mwh: 0,
                                  intervals: intervals.map((row) => ({
                                      ...row,
                                      mean_power_mw: unknownImpact ? null : 0,
                                      energy_mwh: unknownImpact ? null : 0,
                                  })),
                              },
                          }
                        : null,
            };
        } else throw new Error(`Unmocked ${method} ${path}`);
        await route.fulfill({ json: data });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /Outage plant/ }).click();
    return {
        reads: () => outageReads,
        partialReads: () => partialReads,
        proposals: () => proposals,
        incident: () => incident,
        creations: () => creations,
        conflict: () => {
            conflict = true;
        },
        elsewhere: (change: Partial<Schemas["IncidentOutput"]>) => {
            incident = {
                ...incident,
                ...change,
                revision: Number(incident?.revision ?? 0) + 1,
            };
        },
        dropAnswer: () =>
            new Promise<void>((resolve) => {
                dropAnswer = resolve;
            }),
    };
}

async function create(page: Page, impact = "Full outage") {
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption({ label: impact });
    if (impact === "Full outage")
        await page
            .getByRole("radio", { name: "Yes, the end is not known" })
            .check();
    await page.getByLabel("Type", { exact: true }).selectOption("inverter");
    await page.getByLabel("Title").fill("Inverter disconnected");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-11T11:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("heading", {
            name: "Inverter disconnected",
            exact: true,
        }),
    ).toBeVisible();
}

for (const width of [390, 1280])
    test(`an outage form opens in view, stands alone and gives the focus back to its button (${width} px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 844 });
        const state = await workspace(page);
        await create(page);
        // A long page above the card, as on a plant with many records.
        await page.evaluate(() => {
            const record =
                document.querySelector<HTMLElement>("article.provenance")!;
            record.style.marginTop = "1600px";
            record.style.marginBottom = "1600px";
        });
        const edit = page.getByRole("button", {
            name: "Edit outage",
            exact: true,
        });
        await edit.click();
        const form = page.getByRole("region", { name: "Edit outage" });
        const heading = form.getByRole("heading", { name: "Edit outage" });
        await expect(heading).toBeFocused();
        await expect(heading).toBeInViewport({ ratio: 1 });
        await expect(
            page.getByRole("heading", { name: "Inverter disconnected" }),
        ).toHaveCount(0);
        for (const name of ["Report outage", "Download Excel"])
            await expect(
                page.getByRole("button", { name, exact: true }),
            ).toHaveCount(0);
        await form.getByRole("button", { name: "Close", exact: true }).click();
        await expect(edit).toBeFocused();
        await expect(edit).toBeInViewport();

        const report = page.getByRole("button", {
            name: "Report outage",
            exact: true,
        });
        await report.click();
        await page.getByRole("button", { name: "Close", exact: true }).click();
        await expect(report).toBeFocused();
        expect(state.incident()?.revision).toBe(1);
    });

test("a report asks for its effect first and is named by its type without a title", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Report outage" });
    const effect = form.getByLabel("Effect", { exact: true });
    await expect(effect).toHaveValue("");
    await expect(form.getByLabel(/^(Start|Started on)$/)).toHaveCount(0);
    await form.getByRole("button", { name: "Save", exact: true }).click();
    expect(
        await effect.evaluate(
            (select: HTMLSelectElement) => select.validity.valueMissing,
        ),
    ).toBe(true);
    await effect.evaluate((select: HTMLSelectElement) => {
        select.form!.noValidate = true;
    });
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        form.getByText("Choose the effect.", { exact: true }),
    ).toBeVisible();
    expect(state.incident()).toBeNull();

    await effect.selectOption("plant_stopped");
    await page
        .getByRole("radio", { name: "Yes, the end is not known" })
        .check();
    await form.getByLabel("Start", { exact: true }).fill("2026-11-11T11:00");
    await form.getByLabel("Type", { exact: true }).selectOption("grid");
    await expect(form.getByLabel(/^Expected return/)).toHaveCount(0);
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.locator("article.provenance").getByRole("heading"),
    ).toHaveText("Grid");
    expect(state.incident()).toMatchObject({ title: "", kind: "grid" });
});

test("the type follows the effect until a person chooses one", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Report outage" });
    const effect = form.getByLabel("Effect", { exact: true });
    const type = form.getByLabel("Type", { exact: true });
    const save = form.getByRole("button", { name: "Save", exact: true });
    await expect(type).toHaveValue("");
    for (const [chosen, started] of [
        ["stations_out", "inverter"],
        ["reduced_capacity", "panels"],
        ["unknown", ""],
        ["plant_stopped", ""],
    ] as const) {
        await effect.selectOption(chosen);
        await expect(type).toHaveValue(started);
    }
    await expect(type.locator("option:checked")).toHaveText("Choose");
    await form.getByLabel("Start", { exact: true }).fill("2026-11-11T11:00");
    await save.click();
    expect(
        await type.evaluate(
            (select: HTMLSelectElement) => select.validity.valueMissing,
        ),
    ).toBe(true);
    expect(state.incident()).toBeNull();

    await type.selectOption("grid");
    for (const chosen of ["stations_out", "reduced_capacity"]) {
        await effect.selectOption(chosen);
        await expect(type).toHaveValue("grid");
    }
    await form.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await form.getByLabel("Started on", { exact: true }).fill("2026-11-03");
    await save.click();
    const record = page.locator("article.provenance");
    await expect(record.getByRole("heading")).toHaveText("Grid");

    await record
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const edited = page.getByRole("region", { name: "Edit outage" });
    await expect(edited.getByLabel("Type", { exact: true })).toHaveValue(
        "grid",
    );
    await edited.getByLabel("Effect", { exact: true }).selectOption("unknown");
    await expect(edited.getByLabel("Type", { exact: true })).toHaveValue(
        "grid",
    );
});

test("a report of some panels out without a title is named after the panels", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await page.getByLabel("Started on", { exact: true }).fill("2026-11-03");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.locator("article.provenance").getByRole("heading"),
    ).toHaveText("Panels");
    expect(state.incident()).toMatchObject({ title: "", kind: "panels" });
});

test("a full outage's lifecycle names the full outage in both figures and restores one forecast", async ({
    page,
}) => {
    const state = await workspace(page);
    await expect.poll(state.partialReads).toBe(1);
    expect(state.reads()).toBe(0);
    await create(page);
    expect(state.incident()).toMatchObject({
        effect: "plant_stopped",
        stations_out: [],
        available_dc_mw: null,
        ends_at: null,
    });
    await expect(page.getByText("Full outage", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page
            .locator(".day-total")
            .getByText("Without full outage", { exact: true }),
    ).toBeVisible();
    await expect(
        page
            .locator(".day-total")
            .getByText("With full outage", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("section.panel").getByRole("status")).toHaveCount(
        0,
    );
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download Excel", exact: true })
        .click();
    const records = await downloadedRecords(await download);
    expect(records).toHaveLength(3);
    expect(records[1]).toEqual({
        Start: "2026-11-12 12:00",
        End: "2026-11-12 13:00",
        "Without full outage (MWh)": 2,
        "With full outage (MWh)": 0,
    });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Inverter disconnected" }),
    ).toBeVisible();
    const accessibility = await accessibilityViolations(page);
    expect(accessibility).toEqual([]);
    await page.getByRole("button", { name: "End outage", exact: true }).click();
    await page.getByLabel("End", { exact: true }).fill("2026-11-11T14:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Ended", { exact: true })).toBeVisible();
    expect(state.incident()).toMatchObject({
        ends_at: "2026-11-11T11:00:00.000Z",
        revision: 2,
    });
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page.locator(".day-total").getByText("Daily total", { exact: true }),
    ).toBeVisible();
    await expect(
        page
            .locator(".day-total")
            .getByText("With full outage", { exact: true }),
    ).toHaveCount(0);
});

test("a failed reload after saving keeps the outages until a retry loads them", async ({
    page,
}) => {
    await workspace(page);
    await create(page);
    let unavailable = false;
    await page.route("**/outages/", (route) =>
        unavailable && route.request().method() === "GET"
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Outage service is busy."),
              })
            : route.fallback(),
    );
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page.getByLabel("Panel capacity still in service (MWp)").fill("2");
    unavailable = true;
    await page.getByRole("button", { name: "Save" }).click();
    const notice = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Outage service is busy.");
    await expect(
        page.getByRole("heading", {
            name: "Inverter disconnected",
            exact: true,
        }),
    ).toBeVisible();
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(
        page.getByText("Panel capacity in service: 2\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
});

test("a creation saved again after its answer was lost keeps its key, also across a whitespace-only edit, and shows one outage, and an edit sends a new key", async ({
    page,
}) => {
    const state = await workspace(page);
    const keys: unknown[] = [];
    let reachable = false;
    await page.route("**/plants/21/outages/", (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        keys.push(route.request().postDataJSON().idempotency_key);
        return reachable ? route.fallback() : route.abort("failed");
    });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption({ label: "Full outage" });
    await page
        .getByRole("radio", { name: "Yes, the end is not known" })
        .check();
    await page.getByLabel("Type", { exact: true }).selectOption("inverter");
    await page.getByLabel("Title").fill("Inverter disconnected");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-11T11:00");
    const save = page.getByRole("button", { name: "Save", exact: true });
    const unconfirmed = page
        .getByRole("alert")
        .filter({ hasText: "It is not known whether it was saved." });
    await save.click();
    await expect(unconfirmed).toBeVisible();
    await page.getByLabel("Title").fill("Inverter tripped");
    reachable = true;
    const dropped = state.dropAnswer();
    await save.click();
    await dropped;
    await expect(unconfirmed).toBeVisible();
    await page.getByLabel("Title").fill("  Inverter tripped ");
    await save.click();
    await expect(
        page.getByRole("heading", { name: "Inverter tripped", exact: true }),
    ).toBeVisible();
    await expect(save).toHaveCount(0);
    await expect(page.locator("h3[data-outage]")).toHaveCount(1);
    expect(keys).toHaveLength(3);
    expect(keys[1]).not.toBe(keys[0]);
    expect(keys[2]).toBe(keys[1]);
    expect(typeof keys[1]).toBe("string");
    expect(state.creations()).toBe(1);
});

test("an edit saved again after its answer was lost closes as saved, shows the outage once at its new revision and sends no further write", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    const revisions: unknown[] = [];
    page.on("request", (request) => {
        if (request.method() === "PUT")
            revisions.push(request.postDataJSON().expected_revision);
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page.getByLabel("Panel capacity still in service (MWp)").fill("2.50");
    await page.getByLabel("Notes (optional)").fill(" Replaced fuse ");
    const save = page.getByRole("button", { name: "Save" });
    const dropped = state.dropAnswer();
    await save.click();
    await dropped;
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "It is not known whether it was saved." }),
    ).toBeVisible();
    await save.click();
    await expect(page.getByRole("region", { name: "Edit outage" })).toHaveCount(
        0,
    );
    await expect(page.locator("h3[data-outage]")).toHaveCount(1);
    await expect(
        page.getByText("Panel capacity in service: 2.5\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("Someone changed this outage after you opened it."),
    ).toHaveCount(0);
    expect(state.incident()).toMatchObject({
        revision: 2,
        available_dc_mw: 2.5,
        notes: "Replaced fuse",
    });
    expect(revisions).toEqual([1, 1]);
});

test("an edit that ends an active outage, saved again after its answer was lost, closes as saved although the status moved to resolved", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    const revisions: unknown[] = [];
    page.on("request", (request) => {
        if (request.method() === "PUT")
            revisions.push(request.postDataJSON().expected_revision);
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page
        .getByLabel("End (optional)", { exact: true })
        .fill("2026-11-11T14:00");
    const save = page.getByRole("button", { name: "Save" });
    const dropped = state.dropAnswer();
    await save.click();
    await dropped;
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "It is not known whether it was saved." }),
    ).toBeVisible();
    await save.click();
    await expect(page.getByRole("region", { name: "Edit outage" })).toHaveCount(
        0,
    );
    await expect(
        page.getByText("Someone changed this outage after you opened it."),
    ).toHaveCount(0);
    expect(state.incident()).toMatchObject({
        revision: 2,
        status: "resolved",
        ends_at: "2026-11-11T11:00:00.000Z",
    });
    expect(revisions).toEqual([1, 1]);
});

test("a first save that meets an outage someone else saved with the same values shows the stale notice and saves only when asked", async ({
    page,
}) => {
    const state = await workspace(page, true);
    await create(page);
    const revisions: unknown[] = [];
    page.on("request", (request) => {
        if (request.method() === "PUT")
            revisions.push(request.postDataJSON().expected_revision);
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    state.elsewhere({});
    const save = page.getByRole("button", { name: "Save" });
    await save.click();
    await expect(
        page.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await expect(save).toBeEnabled();
    expect(revisions).toEqual([1]);
    expect(state.incident()?.revision).toBe(2);
    await save.click();
    await expect(page.getByRole("region", { name: "Edit outage" })).toHaveCount(
        0,
    );
    expect(revisions).toEqual([1, 2]);
    expect(state.incident()).toMatchObject({
        revision: 3,
        declared_configuration_id: 31,
    });
});

test("an edit sent again after an unanswered try to an outage cancelled meanwhile shows the cancelled outage and cannot send", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    const revisions: unknown[] = [];
    let reachable = false;
    await page.route("**/plants/21/outages/51/", (route) => {
        revisions.push(route.request().postDataJSON().expected_revision);
        return reachable ? route.fallback() : route.abort("failed");
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const save = page.getByRole("button", { name: "Save" });
    await save.click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "It is not known whether it was saved." }),
    ).toBeVisible();
    // The export waits for the reads the unanswered try started; one answered after the cancellation removes Save.
    await expect(
        page.getByRole("button", {
            name: "Download Excel",
            exact: true,
            includeHidden: true,
        }),
    ).toBeEnabled();
    state.elsewhere({ status: "cancelled" });
    reachable = true;
    await save.click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await expect(
        editor.getByRole("status").filter({
            hasText:
                "This outage is now Cancelled, so your change cannot be applied.",
        }),
    ).toBeVisible();
    await expect(save).toHaveCount(0);
    expect(revisions).toEqual([1, 1]);
    expect(state.incident()).toMatchObject({
        revision: 2,
        status: "cancelled",
    });
});

test("unknown impact remains missing and stale edits show a conflict", async ({
    page,
}) => {
    const state = await workspace(page, true);
    await create(page, "Effect unknown");
    expect(state.incident()).toMatchObject({
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
    });
    await expect(
        page.getByText(
            /Technical details changed. Check the capacity in the outage record./,
        ),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    const notice = page.locator("section.panel").getByRole("status");
    await expect(notice).toHaveText(
        "Outage impact is unknown. Enter the stations out or the panel capacity still in service in the outage record to update the forecast.",
    );
    const outageLink = notice.getByRole("link", { name: "outage record" });
    await expect(outageLink).toHaveAttribute(
        "href",
        `/app/w/1/plants/11/outages/#outage-${state.incident()!.id}`,
    );
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.getByText(/full outage/i)).toHaveCount(0);
    await expect(page.getByRole("table").getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    const intervalValues = page.getByRole("table").locator(".interval-value");
    await expect(intervalValues).toHaveText(["—"]);
    await expect(
        page.getByRole("table").getByRole("cell", { name: /No value\./ }),
    ).toHaveCount(1);

    // Following the link opens the Outages tab and focuses the outage card's heading.
    await outageLink.click();
    await expect(page).toHaveURL(
        new RegExp(
            `/app/w/1/plants/11/outages/#outage-${state.incident()!.id}$`,
        ),
    );
    const cardHeading = page.locator(
        `#outage-${state.incident()!.id} h3[data-fragment-target]`,
    );
    await expect(cardHeading).toBeVisible();
    await expect(cardHeading).toBeFocused();
});

test("a record of stations out shows no second figure and no notice on the forecast", async ({
    page,
}) => {
    const state = await workspace(page, true);
    await reportStations(page, [10, 12]);
    expect(state.incident()).toMatchObject({ effect: "stations_out" });
    await expect(
        page.getByText(
            /Technical details changed. Check the capacity in the outage record./,
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect(
        page.locator(".day-total").getByText("Daily total", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/with (full )?outage/i)).toHaveCount(0);
    await expect(page.locator("section.panel").getByRole("status")).toHaveCount(
        0,
    );
});

test("a stale edit keeps what was typed, shows what changed and saves only when asked", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    const writes: string[] = [];
    page.on("request", (request) => {
        if (request.method() === "PUT") writes.push(request.url());
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page.getByLabel("Panel capacity still in service (MWp)").fill("2");
    state.conflict();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(
        page.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await expect(
        page.getByText("Title: Inverter disconnected → Changed meanwhile"),
    ).toBeVisible();
    await expect(
        page.getByLabel("Panel capacity still in service (MWp)"),
    ).toHaveValue("2");
    expect(writes).toHaveLength(1);
    expect(state.incident()).toMatchObject({
        revision: 2,
        title: "Changed meanwhile",
    });
    await page.getByRole("button", { name: "Save" }).click();
    const savedTitle = { name: "Inverter disconnected", exact: true };
    const savedCard = page
        .getByRole("article")
        .filter({ has: page.getByRole("heading", savedTitle) });
    await expect(savedCard).toBeVisible();
    await expect(
        savedCard.getByText("Panel capacity in service: 2\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        savedCard.getByText("Still so?", { exact: true }),
    ).toBeVisible();
    await expect(
        savedCard.getByRole("button", { name: "Still so", exact: true }),
    ).toBeVisible();
    expect(writes).toHaveLength(2);
    expect(state.incident()).toMatchObject({
        revision: 3,
        title: "Inverter disconnected",
        available_dc_mw: 2,
    });
});

const conflictWords = {
    en: {
        edit: "Edit outage",
        save: "Save",
        row: "Panel capacity still in service (MWp): — → 1.5\u00a0MWp",
        apply: "Someone else changed it meanwhile. Try again to apply your change to the current version, or discard your change.",
        gone: ["Available inverter", "Save again"],
        revision: "now revision 2",
    },
    tr: {
        edit: "Kesintiyi düzenle",
        save: "Kaydet",
        row: "Devrede kalan panel gücü (MWp): — → 1,5\u00a0MWp",
        apply: "Bu arada başka biri değiştirdi. Değişikliğinizi güncel sürüme uygulamak için tekrar deneyin ya da değişikliğinizi bırakın.",
        gone: ["Kullanılabilir evirici", "yeniden kaydedin"],
        revision: "şimdi 2. sürüm",
    },
};

for (const language of ["en", "tr"] as const)
    test(`an outage conflict names a changed capacity as the form does and asks to try again (${language})`, async ({
        page,
    }) => {
        const state = await workspace(page);
        await create(page);
        if (language === "tr") {
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        user: {
                            id: 1,
                            username: "user",
                            email: "user@example.test",
                        },
                        csrf_token: "token",
                        language: "tr",
                    },
                }),
            );
            await page.clock.runFor(5_000);
            await page.evaluate(() => window.dispatchEvent(new Event("focus")));
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        }
        const words = conflictWords[language];
        await page
            .getByRole("button", { name: words.edit, exact: true })
            .click();
        state.elsewhere({ effect: "reduced_capacity", available_dc_mw: 1.5 });
        await page
            .getByRole("button", { name: words.save, exact: true })
            .click();
        await expect(page.getByText(words.row, { exact: true })).toBeVisible();
        await expect(
            page.getByText(words.apply, { exact: true }),
        ).toBeVisible();
        for (const old of words.gone)
            await expect(page.getByText(old)).toHaveCount(0);
        await expect(page.getByText(words.revision)).toHaveCount(0);
    });

test("an outage card and its editor show a capacity still in service with every decimal it was entered with", async ({
    page,
}) => {
    await workspace(page);
    await create(page);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page
        .getByLabel("Panel capacity still in service (MWp)")
        .fill("2.345678");
    await page.getByRole("button", { name: "Save" }).click();
    const panels = page.getByText(
        "Panel capacity in service: 2.345678\u00a0MWp",
        { exact: true },
    );
    await expect(panels).toHaveJSProperty(
        "textContent",
        "Panel capacity in service: 2.345678\u00a0MWp",
    );
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(
        page.getByLabel("Panel capacity still in service (MWp)"),
    ).toHaveValue("2.345678");
});

test("the outage export waits for the list reloaded after a stale edit", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    let holding = false;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let reloading!: () => void;
    const reload = new Promise<void>((resolve) => {
        reloading = resolve;
    });
    await page.route("**/plants/21/outages/", async (route) => {
        if (holding && route.request().method() === "GET") {
            reloading();
            await gate;
        }
        return route.fallback();
    });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    state.conflict();
    holding = true;
    await page.getByRole("button", { name: "Save" }).click();
    await reload;
    await expect(
        page.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "Download Excel" }),
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Working…" })).toBeDisabled();
    holding = false;
    release();
    await expect(
        page.getByRole("heading", { name: "Changed meanwhile" }),
    ).toBeVisible();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download Excel" }).click();
    const records = await downloadedRecords(await download);
    expect(records.map((record) => record.Title)).toEqual([
        "Changed meanwhile",
    ]);
});

test("a stale edit can be discarded for the current version", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    state.conflict();
    await page.getByRole("button", { name: "Save" }).click();
    await page.getByRole("button", { name: "Discard my change" }).click();
    await expect(page.getByRole("region", { name: "Edit outage" })).toHaveCount(
        0,
    );
    await expect(
        page.getByRole("heading", { name: "Changed meanwhile" }),
    ).toBeVisible();
    expect(state.incident()?.revision).toBe(2);
});

test("rejects future times and cancels an incorrect incident from the line that names it", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page, "Effect unknown");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Start", { exact: true }).fill("2026-11-12T11:00");
    await page.getByRole("button", { name: "Save" }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Choose now or an earlier time." }),
    ).toBeVisible();
    expect(state.incident()?.revision).toBe(1);
    await page.getByRole("button", { name: "Close" }).click();
    await page.getByText("Cancel this record", { exact: true }).click();
    expect(state.incident()?.status).toBe("active");
    await page
        .getByRole("button", { name: "Cancel this record", exact: true })
        .click();
    await page.getByText("1 cancelled", { exact: true }).click();
    await expect(page.getByText("Cancelled", { exact: true })).toBeVisible();
    expect(state.incident()?.revision).toBe(2);
});

for (const role of ["admin", "viewer"] as const) {
    test(`without a plant configuration the ${role} cannot report an outage and sees why`, async ({
        page,
    }) => {
        await workspace(page, false, { configured: false, role });
        await page
            .getByRole("button", { name: "Outages", exact: true })
            .click();
        await expect(
            page.getByText(
                "You can report outages after Pyracast approves the technical details.",
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: /^(Report|Submit) outage$/ }),
        ).toHaveCount(0);
    });
}

test("less panel capacity needs the panel capacity still in service", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Title").fill("Inverter disconnected");
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await page.getByLabel("Started on", { exact: true }).fill("2026-11-11");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("alert").filter({
            hasText:
                "Enter the panel capacity still in service, or choose Effect unknown.",
        }),
    ).toBeVisible();
    expect(state.incident()).toBeNull();
});

test("the panel capacity input shows the panel capacity as its ceiling", async ({
    page,
}) => {
    await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await expect(
        page.getByLabel("Panel capacity still in service (MWp)"),
    ).toHaveAttribute("max", "5");
    await expect(page.getByLabel(/Inverter capacity|exported/)).toHaveCount(0);
});

test("the outage form says how to record faults, stations coming back and the panel total", async ({
    page,
}) => {
    await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const backdate = "Enter the day the fault began, even if it was weeks ago.";
    await expect(page.getByText(backdate, { exact: true })).toHaveCount(0);
    await page.getByLabel("Effect").selectOption("stations_out");
    await expect(
        page.getByText(
            "Also choose a station running at less than half. If the stations differ in size, choose 'Some panels out'.",
            { exact: true },
        ),
    ).toBeVisible();
    await page.getByLabel("Effect").selectOption("reduced_capacity");
    await expect(
        page.getByLabel("Started on", { exact: true }),
    ).toHaveAccessibleDescription(backdate);
    await expect(
        page.getByText("Enter what is left after every fault.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Panel capacity still in service (MWp)"),
    ).toHaveAccessibleDescription("Installed: 5 MWp");
});

test("an emptied resolution is refused before it is sent", async ({ page }) => {
    const state = await workspace(page);
    await create(page);
    const resolutions: string[] = [];
    page.on("request", (request) => {
        if (request.url().endsWith("/resolve/"))
            resolutions.push(request.url());
    });
    await page.getByRole("button", { name: "End outage", exact: true }).click();
    const resolvedAt = page.getByLabel("End", {
        exact: true,
    });
    await resolvedAt.fill("");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    expect(
        await resolvedAt.evaluate(
            (input: HTMLInputElement) => input.validity.valueMissing,
        ),
    ).toBe(true);
    expect(resolutions).toEqual([]);
    expect(state.incident()?.revision).toBe(1);
});

test("an ongoing outage is tagged as a warning and a resolved one is labelled", async ({
    page,
}) => {
    await workspace(page);
    await create(page);
    const tag = page.locator("article.provenance .tag");
    await expect(tag).toHaveText("Ongoing");
    await expect(tag).toHaveClass(/tag-warning/);
    await page.getByRole("button", { name: "End outage", exact: true }).click();
    await page.getByLabel("End", { exact: true }).fill("2026-11-11T14:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(tag).toHaveText("Ended");
    await expect(tag).toHaveClass(/tag-neutral/);
});

test.describe("in a browser zone west of the plant", () => {
    test.use({ timezoneId: "America/New_York" });

    test("outage times are entered and shown in plant time", async ({
        page,
    }) => {
        const state = await workspace(page);
        await page
            .getByRole("button", { name: "Outages", exact: true })
            .click();
        await expect(page.getByText(/device timezone/)).toHaveCount(0);
        await page
            .getByRole("button", { name: "Report outage", exact: true })
            .click();
        await page.getByLabel("Effect").selectOption("plant_stopped");
        await page
            .getByRole("radio", { name: "Yes, the end is not known" })
            .check();
        await page.getByLabel("Type", { exact: true }).selectOption("inverter");
        await expect(page.getByLabel("Start", { exact: true })).toHaveValue(
            "2026-11-11T15:00",
        );
        await page.getByLabel("Title").fill("Inverter disconnected");
        await page
            .getByLabel("Start", { exact: true })
            .fill("2026-11-11T11:00");
        await page.getByRole("button", { name: "Save", exact: true }).click();
        await expect(page.getByText(/Start: 11 Nov 2026, 11:00/)).toBeVisible();
        expect(state.incident()).toMatchObject({
            starts_at: "2026-11-11T08:00:00.000Z",
        });
    });
});

type OutageRow = Schemas["IncidentListOutput"];

test("editing only an outage title keeps the start in the second occurrence of a repeated hour", async ({
    page,
}) => {
    const state = await workspace(page, false, {
        timezone: "Europe/Berlin",
    });
    state.elsewhere({
        ...listedOutage(51, "Inverter offline", null),
        starts_at: "2026-10-25T01:00:00Z",
    });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await expect(editor.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-10-25T02:00",
    );
    await editor.getByLabel("Title").fill("Inverter disconnected");

    const sent = page.waitForRequest(
        (request) =>
            request.method() === "PUT" &&
            request.url().endsWith("/outages/51/"),
    );
    await editor.getByRole("button", { name: "Save", exact: true }).click();
    expect((await sent).postDataJSON()).toMatchObject({
        title: "Inverter disconnected",
        starts_at: "2026-10-25T01:00:00.000Z",
    });
});

function listedOutage(
    id: number,
    title: string,
    pending: number | null,
): OutageRow {
    return {
        id,
        revision: 2,
        kind: "inverter",
        title,
        notes: "",
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: null,
        planned: false,
        ended_from_production: false,
        expected_return_on: null,
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
        status: "active",
        declared_configuration_id: 31,
        created_at: "2026-11-09T08:10:00Z",
        updated_at: "2026-11-09T08:10:00Z",
        pending_request_id: pending,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    };
}

function memberList(held: number | null = null) {
    return answer("IncidentPage", {
        ...paged([
            listedOutage(4, "Inverter offline", held === 4 ? 9 : null),
            listedOutage(5, "Export limited", null),
        ]),
        can_propose: true,
        proposal_unavailable_reason: null,
    });
}

// A member whose clock runs, so the outage list is read again when the page regains focus.
async function memberOutages(
    page: Page,
    read: () =>
        ReturnType<typeof memberList> | Promise<ReturnType<typeof memberList>>,
) {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Workspace", role: "viewer" }),
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.route("**/api/**/outages/", async (route) =>
        route.fulfill({ json: await read() }),
    );
    return account;
}

async function openOutages(page: Page) {
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Outages", exact: true }).click();
}

async function readOnFocus(page: Page) {
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
}

function outageCard(page: Page, title: string) {
    return page.locator("article").filter({
        has: page.getByRole("heading", { name: title }),
    });
}

// A route waits at the gate until the test opens it; `reached` settles once a request waits there.
function gate() {
    let open!: () => void;
    let arrive!: () => void;
    const opened = new Promise<void>((resolve) => {
        open = resolve;
    });
    const reached = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    return {
        open,
        reached,
        async pass() {
            arrive();
            await opened;
        },
    };
}

const heldText =
    "Your change request for this outage is waiting for approval. Withdraw it before you send another change.";

test("while a resolution is sent and the list reloads after it, no other proposal of the screen can be opened or sent", async ({
    page,
}) => {
    const answered = gate();
    const reload = gate();
    let sent = false;
    const submissions: unknown[] = [];
    await memberOutages(page, async () => {
        if (sent) await reload.pass();
        return memberList(sent ? 4 : null);
    });
    await page.route("**/change-requests/incidents/", async (route) => {
        submissions.push(route.request().postDataJSON());
        await answered.pass();
        sent = true;
        await route.fulfill({ status: 201, json: proposed });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    const other = outageCard(page, "Export limited");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    await inverter
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await answered.reached;

    const quiet = async () => {
        await expect(
            inverter.getByRole("button", { name: "Saving…", exact: true }),
        ).toBeDisabled();
        await expect(
            inverter.getByRole("button", {
                name: "Edit outage",
                exact: true,
            }),
        ).toHaveCount(0);
        await expect(
            inverter.getByText("Cancel this record", { exact: true }),
        ).toHaveCount(0);
        for (const name of ["Edit outage", "End outage"])
            await expect(
                other.getByRole("button", { name, exact: true }),
            ).toBeDisabled();
        await expect(
            page.getByRole("button", { name: "Report outage", exact: true }),
        ).toBeDisabled();
    };
    await quiet();
    answered.open();
    await reload.reached;
    await quiet();
    reload.open();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    await expect(
        other.getByRole("button", { name: "Edit outage", exact: true }),
    ).toBeEnabled();
    expect(submissions).toHaveLength(1);
});

test("an outage editor that is sending stands alone until its answer", async ({
    page,
}) => {
    const answered = gate();
    const submissions: unknown[] = [];
    await memberOutages(page, () => memberList());
    await page.route("**/change-requests/incidents/", async (route) => {
        submissions.push(route.request().postDataJSON());
        await answered.pass();
        await route.fulfill({ status: 201, json: proposed });
    });
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await editor.getByLabel("Title").fill("Inverter replaced");
    await editor
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await answered.reached;
    const submit = page.getByRole("button", {
        name: "Report outage",
        exact: true,
    });
    await expect(submit).toHaveCount(0);
    await expect(
        editor.getByRole("button", { name: "Saving…", exact: true }),
    ).toBeDisabled();
    answered.open();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    await expect(editor).toHaveCount(0);
    await expect(submit).toBeEnabled();
    expect(submissions).toEqual([
        expect.objectContaining({
            action: "update",
            incident_id: 4,
            values: expect.objectContaining({ title: "Inverter replaced" }),
        }),
    ]);
});

test("a resolution form whose outage comes to wait for the member's own request keeps what was typed, cannot send and does not reopen by itself", async ({
    page,
}) => {
    let held: number | null = null;
    const submissions: unknown[] = [];
    await memberOutages(page, () => memberList(held));
    await page.route("**/change-requests/incidents/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposed });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    const resolvedAt = inverter.getByLabel("End", { exact: true });
    await resolvedAt.fill("2026-11-10T14:00");

    held = 4;
    await readOnFocus(page);
    const pending = inverter.getByRole("link", {
        name: "Waiting for approval · View (Inverter offline)",
    });
    await expect(pending).toBeVisible();
    await expect(
        inverter.getByRole("status").filter({ hasText: heldText }),
    ).toBeVisible();
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
    const close = inverter.getByRole("button", { name: "Close", exact: true });
    await expect(close).toBeFocused();

    held = null;
    await readOnFocus(page);
    await expect(pending).toHaveCount(0);
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
    await close.click();
    await expect(resolvedAt).toHaveCount(0);
    await readOnFocus(page);
    await expect(
        inverter.getByRole("button", {
            name: "End outage",
            exact: true,
        }),
    ).toBeVisible();
    await expect(resolvedAt).toHaveCount(0);
    expect(submissions).toHaveLength(0);
});

test("a confirmed resolution that was recorded although its answer was lost offers nothing more to send", async ({
    page,
}) => {
    let recorded = false;
    const confirmed: boolean[] = [];
    await memberOutages(page, () => memberList(recorded ? 4 : null));
    await page.route("**/change-requests/incidents/", (route) => {
        const { confirm_large_update = false } = route
            .request()
            .postDataJSON() as { confirm_large_update?: boolean };
        confirmed.push(confirm_large_update);
        if (!confirm_large_update)
            return route.fulfill({
                status: 409,
                json: {
                    code: "outage_update_confirmation_required",
                    message: "Confirmation required.",
                    changed_days: 40,
                    first_date: "2026-10-01",
                    last_date: "2026-11-09",
                },
            });
        recorded = true;
        return route.abort("failed");
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    const resolvedAt = inverter.getByLabel("End", { exact: true });
    await resolvedAt.fill("2026-11-10T14:00");
    const send = inverter.getByRole("button", {
        name: "Send for approval",
        exact: true,
    });
    await send.click();
    const question = inverter
        .locator(".notice")
        .filter({ hasText: /forecasts of 40 days/ });
    await question
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();

    await expect(
        inverter.getByRole("status").filter({ hasText: heldText }),
    ).toBeVisible();
    await expect(inverter.getByRole("alert")).toContainText("Outcome unknown");
    await expect(question).toHaveCount(0);
    await expect(send).toHaveCount(0);
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", { name: "Close", exact: true }),
    ).toBeFocused();
    expect(confirmed).toEqual([false, true]);
});

test("a conflict answer that already carries the member's own request holds the editor before the list reloads", async ({
    page,
}) => {
    const reload = gate();
    let conflicted = false;
    const submissions: unknown[] = [];
    const current: OutageRow = {
        ...listedOutage(4, "Changed meanwhile", 9),
        revision: 3,
    };
    await memberOutages(page, async () => {
        if (!conflicted) return memberList();
        await reload.pass();
        return { ...memberList(4), results: [current] };
    });
    await page.route("**/change-requests/incidents/", async (route) => {
        submissions.push(route.request().postDataJSON());
        conflicted = true;
        await route.fulfill({
            status: 409,
            json: answer("IncidentConflict", {
                ...errorBody(
                    "incident_revision_changed",
                    "The outage changed in the meantime. Check its current values and save again.",
                ),
                current,
            }),
        });
    });
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await editor.getByLabel("Title").fill("Inverter replaced");
    await editor
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await reload.reached;

    await expect(
        editor.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await expect(
        editor.getByRole("status").filter({ hasText: heldText }),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await expect(editor.getByLabel("Title")).toHaveValue("Inverter replaced");
    reload.open();
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    expect(submissions).toHaveLength(1);
    await editor.getByRole("button", { name: "Close", exact: true }).click();
    await expect(
        page.getByRole("link", {
            name: "Waiting for approval · View (Changed meanwhile)",
        }),
    ).toBeVisible();
});

function memberPage(
    results: OutageRow[],
    reason: string | null = null,
): ReturnType<typeof memberList> {
    return answer("IncidentPage", {
        ...paged(results),
        can_propose: reason === null,
        proposal_unavailable_reason: reason,
    });
}

// Another tab saves the session's language; this tab reads the session again when its window regains focus.
async function sessionLanguage(page: Page, account: AccountState) {
    account.current = accountWith({ language_preference: "en" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language: account.current?.user.language_preference,
            },
        }),
    );
    return async (next: string) => {
        account.current = accountWith({ language_preference: next });
        await page.clock.runFor(5_000);
        await page.evaluate(() => window.dispatchEvent(new Event("focus")));
        await expect(page.locator("html")).toHaveAttribute("lang", next);
        await expect(
            page.getByRole("heading", { name: "Kesintiler" }),
        ).toBeVisible();
    };
}

const cancelledText =
    "This outage is now Cancelled, so your change cannot be applied.";

function cancelledFour(): OutageRow {
    return {
        ...listedOutage(4, "Inverter offline", null),
        revision: 3,
        status: "cancelled",
    };
}

test("a language change keeps what was typed into an open resolution and where the focus was", async ({
    page,
}) => {
    const account = await memberOutages(page, () => memberList());
    const speak = await sessionLanguage(page, account);
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    await inverter.getByLabel("End", { exact: true }).fill("2026-11-10T14:00");

    await speak("tr");
    const end = inverter.getByLabel("Bitiş", { exact: true });
    await expect(end).toHaveValue("2026-11-10T14:00");
    await expect(end).toBeFocused();
});

test("a language change while a resolution is sent keeps it sending, sends it once and reports no success before the answer", async ({
    page,
}) => {
    const answered = gate();
    const submissions: unknown[] = [];
    const account = await memberOutages(page, () =>
        memberList(submissions.length ? 4 : null),
    );
    const speak = await sessionLanguage(page, account);
    await page.route("**/change-requests/incidents/", async (route) => {
        submissions.push(route.request().postDataJSON());
        await answered.pass();
        await route.fulfill({ status: 201, json: proposed });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    await inverter
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await answered.reached;

    await speak("tr");
    await expect(
        inverter.getByRole("button", { name: "Kaydediliyor…", exact: true }),
    ).toBeDisabled();
    await expect(
        inverter.getByRole("button", { name: "Onaya gönder", exact: true }),
    ).toHaveCount(0);
    await expect(page.getByText("Kaydedildi.", { exact: true })).toHaveCount(0);
    answered.open();
    await expect(page.getByText(/^Onaya gönderildi\./)).toBeVisible();
    await expect(page.getByText("Kaydedildi.", { exact: true })).toHaveCount(0);
    expect(submissions).toHaveLength(1);
});

test("an open resolution whose outage someone else cancels stays in view, held, with what was typed", async ({
    page,
}) => {
    let cancelled = false;
    await memberOutages(page, () =>
        cancelled
            ? memberPage([
                  cancelledFour(),
                  listedOutage(5, "Export limited", null),
              ])
            : memberList(),
    );
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    const resolvedAt = inverter.getByLabel("End", { exact: true });
    await resolvedAt.fill("2026-11-10T14:00");

    cancelled = true;
    await readOnFocus(page);
    await expect(
        inverter.getByRole("status").filter({ hasText: cancelledText }),
    ).toBeVisible();
    await expect(resolvedAt).toBeVisible();
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        inverter.getByRole("button", { name: "Close", exact: true }),
    ).toBeFocused();
});

test("an open cancellation whose outage someone else cancels stays in view, held, with what was typed", async ({
    page,
}) => {
    let cancelled = false;
    await memberOutages(page, () =>
        cancelled
            ? memberPage([
                  cancelledFour(),
                  listedOutage(5, "Export limited", null),
              ])
            : memberList(),
    );
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter.getByText("Cancel this record", { exact: true }).click();
    const reason = inverter.getByLabel("Reason (optional)", { exact: true });
    await reason.fill("Entered twice");

    cancelled = true;
    await readOnFocus(page);
    await expect(
        inverter.getByRole("status").filter({ hasText: cancelledText }),
    ).toBeVisible();
    await expect(reason).toBeVisible();
    await expect(reason).toHaveValue("Entered twice");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        inverter.getByRole("button", { name: "Close", exact: true }),
    ).toBeFocused();
});

test("an open resolution whose outage leaves the list stays in view, held, until it is closed", async ({
    page,
}) => {
    let removed = false;
    await memberOutages(page, () =>
        removed
            ? memberPage([listedOutage(5, "Export limited", null)])
            : memberList(),
    );
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    const resolvedAt = inverter.getByLabel("End", { exact: true });
    await resolvedAt.fill("2026-11-10T14:00");

    removed = true;
    await readOnFocus(page);
    await expect(
        inverter.getByRole("status").filter({
            hasText:
                "This outage is no longer listed, so your change cannot be applied.",
        }),
    ).toBeVisible();
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
    const close = inverter.getByRole("button", { name: "Close", exact: true });
    await expect(close).toBeFocused();
    await close.click();
    await expect(inverter).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "Outages" })).toBeFocused();
});

test("a conflict whose current version is cancelled keeps its messages in view after the reload, and discarding it closes the form", async ({
    page,
}) => {
    const reload = gate();
    let conflicted = false;
    const current = cancelledFour();
    await memberOutages(page, async () => {
        if (!conflicted) return memberList();
        await reload.pass();
        return memberPage([current, listedOutage(5, "Export restored", null)]);
    });
    await page.route("**/change-requests/incidents/", async (route) => {
        conflicted = true;
        await route.fulfill({
            status: 409,
            json: answer("IncidentConflict", {
                ...errorBody(
                    "incident_revision_changed",
                    "The outage changed in the meantime. Check its current values and save again.",
                ),
                current,
            }),
        });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter.getByText("Cancel this record", { exact: true }).click();
    const reason = inverter.getByLabel("Reason (optional)", { exact: true });
    await reason.fill("Entered twice");
    await inverter
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await reload.reached;
    reload.open();
    await expect(
        page.getByRole("heading", { name: "Export restored" }),
    ).toBeVisible();

    await expect(
        inverter.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await expect(
        inverter.getByRole("status").filter({ hasText: cancelledText }),
    ).toBeVisible();
    await expect(reason).toHaveValue("Entered twice");
    await inverter
        .getByRole("button", { name: "Discard my change", exact: true })
        .click();
    await expect(reason).toHaveCount(0);
});

test("closing or sending a workflow returns the focus to the control that opened it, or else to its outage's heading", async ({
    page,
}) => {
    let sent = false;
    await memberOutages(page, () => memberList(sent ? 4 : null));
    await page.route("**/change-requests/incidents/", (route) => {
        sent = true;
        return route.fulfill({ status: 201, json: proposed });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    const other = outageCard(page, "Export limited");
    const resolve = inverter.getByRole("button", {
        name: "End outage",
        exact: true,
    });
    await resolve.click();
    await inverter.getByRole("button", { name: "Close", exact: true }).click();
    await expect(resolve).toBeFocused();

    const suggest = other.getByRole("button", {
        name: "Edit outage",
        exact: true,
    });
    await suggest.click();
    await page
        .getByRole("region", { name: "Edit outage" })
        .getByRole("button", { name: "Close", exact: true })
        .click();
    await expect(suggest).toBeFocused();

    const propose = page.getByRole("button", {
        name: "Report outage",
        exact: true,
    });
    await propose.click();
    await page
        .getByRole("region", { name: "Report outage" })
        .getByRole("button", { name: "Close", exact: true })
        .click();
    await expect(propose).toBeFocused();

    await resolve.click();
    await inverter
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    await expect(resolve).toHaveCount(0);
    await expect(
        inverter.getByRole("heading", { name: "Inverter offline" }),
    ).toBeFocused();
});

test("the limit message is in the page once while it holds an open editor", async ({
    page,
}) => {
    const limitText =
        "Too many of your change requests for this plant are waiting for approval. Withdraw one or wait for a decision before you send another.";
    let limited = false;
    await memberOutages(page, () =>
        limited
            ? memberPage(
                  [
                      listedOutage(4, "Inverter offline", null),
                      listedOutage(5, "Export limited", null),
                  ],
                  "pending_request_limit",
              )
            : memberList(),
    );
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    limited = true;
    await readOnFocus(page);
    await expect(editor.getByRole("status")).toHaveText(limitText);
    await expect(page.getByText(limitText, { exact: true })).toHaveCount(1);
    await editor.getByRole("button", { name: "Close", exact: true }).click();
    await expect(editor).toHaveCount(0);
    await expect(page.getByText(limitText, { exact: true })).toHaveCount(1);
});

test("an administrator who loses direct access with an editor open on an outage holding their request is held at once", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    await memberOutages(page, () => memberList(4));
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Workspace", role })]),
        }),
    );
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await editor.getByLabel("Title").fill("Inverter replaced");
    await expect(
        editor.getByRole("button", {
            name: "Save",
            exact: true,
        }),
    ).toBeEnabled();

    role = "viewer";
    await page.clock.runFor(120_001);
    await expect(
        editor.getByRole("status").filter({ hasText: heldText }),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await expect(editor.getByLabel("Title")).toHaveValue("Inverter replaced");
});

test("a resolution whose outage someone else cancels while it is sent stays held with what was typed once the send fails", async ({
    page,
}) => {
    const answered = gate();
    let cancelled = false;
    await memberOutages(page, () =>
        cancelled
            ? memberPage([
                  cancelledFour(),
                  listedOutage(5, "Export limited", null),
              ])
            : memberList(),
    );
    await page.route("**/change-requests/incidents/", async (route) => {
        await answered.pass();
        await route.fulfill({
            status: 503,
            json: errorBody("busy", "The service is busy."),
        });
    });
    await openOutages(page);
    const inverter = outageCard(page, "Inverter offline");
    await inverter
        .getByRole("button", { name: "End outage", exact: true })
        .click();
    const resolvedAt = inverter.getByLabel("End", { exact: true });
    await resolvedAt.fill("2026-11-10T14:00");
    await inverter
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await answered.reached;

    cancelled = true;
    await readOnFocus(page);
    await expect(
        inverter.getByText("Cancelled", { exact: true }),
    ).toBeVisible();
    answered.open();
    await expect(
        inverter.getByRole("button", { name: "Saving…", exact: true }),
    ).toHaveCount(0);
    await expect(
        inverter.getByRole("status").filter({ hasText: cancelledText }),
    ).toBeVisible();
    await expect(resolvedAt).toHaveValue("2026-11-10T14:00");
    await expect(
        inverter.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toHaveCount(0);
});

test("an administrator demoted while a failing save is sent is held on an outage holding their request", async ({
    page,
}) => {
    const answered = gate();
    let role: "admin" | "viewer" = "admin";
    await memberOutages(page, () => memberList(4));
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Workspace", role })]),
        }),
    );
    await page.route("**/outages/4/", async (route) => {
        await answered.pass();
        await route.fulfill({
            status: 403,
            json: errorBody(
                "workspace_admin_required",
                "Only a workspace administrator can change outages.",
            ),
        });
    });
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await editor.getByLabel("Title").fill("Inverter replaced");
    await editor.getByRole("button", { name: "Save", exact: true }).click();
    await answered.reached;

    role = "viewer";
    await readOnFocus(page);
    // The hidden list names the pending request once the member's access arrived.
    await expect(
        page.getByRole("link", {
            name: /^Waiting for approval/,
            includeHidden: true,
        }),
    ).toHaveCount(1);
    answered.open();
    await expect(
        editor.getByRole("button", { name: "Saving…", exact: true }),
    ).toHaveCount(0);
    await expect(
        editor.getByRole("status").filter({ hasText: heldText }),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await expect(editor.getByLabel("Title")).toHaveValue("Inverter replaced");
});

test("a conflict whose reload repeats the limit already listed while the change was sent holds the editor", async ({
    page,
}) => {
    const answered = gate();
    let limited = false;
    const current: OutageRow = {
        ...listedOutage(4, "Changed meanwhile", null),
        revision: 3,
    };
    await memberOutages(page, () =>
        limited
            ? memberPage(
                  [current, listedOutage(5, "Export limited", null)],
                  "pending_request_limit",
              )
            : memberList(),
    );
    await page.route("**/change-requests/incidents/", async (route) => {
        await answered.pass();
        await route.fulfill({
            status: 409,
            json: answer("IncidentConflict", {
                ...errorBody(
                    "incident_revision_changed",
                    "The outage changed in the meantime. Check its current values and save again.",
                ),
                current,
            }),
        });
    });
    await openOutages(page);
    await outageCard(page, "Inverter offline")
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await editor.getByLabel("Title").fill("Inverter replaced");
    await editor
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await answered.reached;

    limited = true;
    await readOnFocus(page);
    await expect(
        page.getByRole("heading", {
            name: "Changed meanwhile",
            includeHidden: true,
        }),
    ).toHaveCount(1);
    answered.open();
    await expect(
        editor.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    await expect(
        editor.getByRole("status").filter({
            hasText:
                "Too many of your change requests for this plant are waiting for approval.",
        }),
    ).toBeVisible();
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await expect(editor.getByLabel("Title")).toHaveValue("Inverter replaced");
});

const stationWords = {
    en: {
        outages: "Outages",
        report: "Report outage",
        title: "Title",
        effect: "Effect",
        option: "Inverter stations out",
        station: (number: number) => `Station ${number}`,
        firstDay: "Started on",
        backDayOptional: "Back in service on (optional)",
        save: "Save",
        card: (numbers: string) => `Stations out: ${numbers}`,
        end: "Back in service",
        saveReturn: "Save",
        backDay: "Back in service on",
        earlier: "An earlier day",
    },
    tr: {
        outages: "Kesintiler",
        report: "Kesinti bildir",
        title: "Başlık",
        effect: "Etki",
        option: "İnverter istasyonları devre dışı",
        station: (number: number) => `İstasyon ${number}`,
        firstDay: "Başladığı gün",
        backDayOptional: "Devreye girdiği gün (isteğe bağlı)",
        save: "Kaydet",
        card: (numbers: string) => `Devre dışı istasyonlar: ${numbers}`,
        end: "Yeniden devrede",
        saveReturn: "Kaydet",
        backDay: "Devreye girdiği gün",
        earlier: "Daha önceki bir gün",
    },
};

async function openStationsForm(page: Page, words = stationWords.en) {
    await page
        .getByRole("button", { name: words.outages, exact: true })
        .click();
    await page.getByRole("button", { name: words.report, exact: true }).click();
    await page.getByLabel(words.title).fill("Inverter disconnected");
    await page.getByLabel(words.effect).selectOption({ label: words.option });
}

async function reportStations(
    page: Page,
    numbers: number[],
    words = stationWords.en,
) {
    await openStationsForm(page, words);
    await page.getByLabel(words.firstDay, { exact: true }).fill("2026-11-03");
    for (const number of numbers)
        await page
            .getByRole("checkbox", { name: words.station(number), exact: true })
            .check();
    await page.getByRole("button", { name: words.save, exact: true }).click();
    await expect(
        page.getByText(words.card(numbers.join(", ")), { exact: true }),
    ).toBeVisible();
}

const overflows = (page: Page) =>
    page.evaluate(
        () =>
            document.documentElement.scrollWidth >
            document.documentElement.clientWidth,
    );

for (const language of ["en", "tr"] as const)
    for (const width of [360, 1280])
        test(`stations out are chosen by number and entered and ended as plant days (${language}, ${width} px)`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 900 });
            const state = await workspace(page, false, { language });
            const words = stationWords[language];
            await openStationsForm(page, words);
            await expect(
                page.getByRole("checkbox", {
                    name: /^(Station|İstasyon) \d+$/,
                }),
            ).toHaveCount(28);
            for (const label of [words.firstDay, words.backDayOptional])
                await expect(
                    page.getByLabel(label, { exact: true }),
                ).toHaveAttribute("type", "date");
            await expect(page.getByLabel(/^(Start|Başlangıç)$/)).toHaveCount(0);
            const target = await page
                .locator("label")
                .filter({
                    has: page.getByRole("checkbox", {
                        name: words.station(28),
                        exact: true,
                    }),
                })
                .boundingBox();
            expect(target?.width).toBeGreaterThanOrEqual(44);
            expect(target?.height).toBeGreaterThanOrEqual(44);
            expect(await overflows(page)).toBe(false);
            await page
                .getByLabel(words.firstDay, { exact: true })
                .fill("2026-11-03");
            for (const number of [10, 12])
                await page
                    .getByRole("checkbox", {
                        name: words.station(number),
                        exact: true,
                    })
                    .check();
            await page
                .getByRole("button", { name: words.save, exact: true })
                .click();
            await expect(
                page.getByText(words.card("10, 12"), { exact: true }),
            ).toBeVisible();
            expect(state.incident()).toMatchObject({
                effect: "stations_out",
                stations_out: [10, 12],
                available_dc_mw: null,
                starts_at: PARTIAL_START,
                ends_at: null,
            });
            await page
                .getByRole("button", { name: words.end, exact: true })
                .click();
            await page
                .getByRole("radio", { name: words.earlier, exact: true })
                .check();
            const back = page.getByLabel(words.backDay, { exact: true });
            await expect(back).toHaveAttribute("type", "date");
            await expect(back).toHaveAttribute("min", "2026-11-04");
            await back.fill("2026-11-08");
            await page
                .getByRole("button", { name: words.saveReturn, exact: true })
                .click();
            await expect
                .poll(() => state.incident()?.ends_at)
                .toBe("2026-11-07T21:00:00.000Z");
        });

test("a hundred stations stay usable on a 360 px screen", async ({ page }) => {
    await page.setViewportSize({ width: 360, height: 800 });
    await workspace(page, false, { stations: 100 });
    await openStationsForm(page);
    await expect(
        page.getByRole("checkbox", { name: /^Station \d+$/ }),
    ).toHaveCount(100);
    expect(await overflows(page)).toBe(false);
    const last = page.getByRole("checkbox", {
        name: "Station 100",
        exact: true,
    });
    await last.check();
    await expect(last).toBeChecked();
    const target = await page
        .locator("label")
        .filter({ has: last })
        .boundingBox();
    expect(target?.width).toBeGreaterThanOrEqual(44);
    expect(target?.height).toBeGreaterThanOrEqual(44);
});

for (const role of ["admin", "viewer"] as const)
    test(`a capacity row without a station count tells the ${role} how to get one`, async ({
        page,
    }) => {
        await workspace(page, false, { role, stations: null });
        await openStationsForm(page);
        await expect(page.getByRole("checkbox")).toHaveCount(0);
        const missing = page.getByRole("link", {
            name: "Enter the number of inverter stations under Capacity first.",
            exact: true,
        });
        const viewer = page.getByText(
            "Ask the workspace administrator to enter the station count.",
            { exact: true },
        );
        if (role === "admin") {
            await expect(missing).toHaveAttribute(
                "href",
                "/app/w/1/plants/11/settings/?view=configuration",
            );
            await expect(viewer).toHaveCount(0);
        } else {
            await expect(viewer).toBeVisible();
            await expect(missing).toHaveCount(0);
        }
    });

test("a stale save keeps the chosen stations and saves them when asked", async ({
    page,
}) => {
    const state = await workspace(page);
    await reportStations(page, [10, 12]);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await expect(
        editor.getByRole("checkbox", { name: "Station 10", exact: true }),
    ).toBeChecked();
    await editor
        .getByRole("checkbox", { name: "Station 14", exact: true })
        .check();
    state.conflict();
    await editor.getByRole("button", { name: "Save" }).click();
    await expect(
        page.getByRole("alert").filter({
            hasText: "Someone changed this outage after you opened it.",
        }),
    ).toBeVisible();
    for (const number of [10, 12, 14])
        await expect(
            editor.getByRole("checkbox", {
                name: `Station ${number}`,
                exact: true,
            }),
        ).toBeChecked();
    await editor.getByRole("button", { name: "Save" }).click();
    await expect(editor).toHaveCount(0);
    expect(state.incident()).toMatchObject({
        revision: 3,
        title: "Inverter disconnected",
        stations_out: [10, 12, 14],
    });
});

test("a stations record needs at least one station before it is sent", async ({
    page,
}) => {
    const state = await workspace(page);
    await openStationsForm(page);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Choose the stations that are out." }),
    ).toBeVisible();
    expect(state.incident()).toBeNull();
});

test("a day after today is refused before it is sent", async ({ page }) => {
    const state = await workspace(page);
    await openStationsForm(page);
    const firstDay = page.getByLabel("Started on", { exact: true });
    await expect(firstDay).toHaveAttribute("max", "2026-11-11");
    await firstDay.fill("2026-11-12");
    await page
        .getByRole("checkbox", { name: "Station 1", exact: true })
        .check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    expect(
        await firstDay.evaluate(
            (input: HTMLInputElement) => input.validity.rangeOverflow,
        ),
    ).toBe(true);
    expect(state.incident()).toBeNull();
});

test("a fault under an earlier capacity row is entered while a later row is planned", async ({
    page,
}) => {
    const row = (
        entry: number,
        first_day: string,
        state: Schemas["CapacityRowOutput"]["state"],
        inverter_station_count: number,
    ) => ({
        ...defaultRowLayout,
        entry,
        first_day,
        state,
        dc_capacity_mw: 5,
        export_limit_mw: 4,
        inverter_station_count,
    });
    const state = await workspace(page, false, {
        capacityRows: [
            row(3, "2026-12-01", "planned", 32),
            row(2, "2026-11-05", "current", 30),
            row(1, "2026-01-01", "past", 28),
        ],
    });
    await openStationsForm(page);
    const stations = page.getByRole("checkbox", { name: /^Station \d+$/ });
    const firstDay = page.getByLabel("Started on", { exact: true });
    await expect(firstDay).toHaveAttribute("min", "2026-01-01");
    await expect(stations).toHaveCount(30);
    await firstDay.fill("2025-12-31");
    await expect(stations).toHaveCount(0);
    await firstDay.fill("2026-11-03");
    await expect(stations).toHaveCount(28);
    await page
        .getByLabel("Back in service on (optional)", { exact: true })
        .fill("2026-11-05");
    await page
        .getByRole("checkbox", { name: "Station 28", exact: true })
        .check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Stations out: 28", { exact: true }),
    ).toBeVisible();
    expect(state.incident()).toMatchObject({
        stations_out: [28],
        starts_at: PARTIAL_START,
        ends_at: "2026-11-04T21:00:00.000Z",
    });
});

test("a Turkish administrator is sent to the section named Kurulu güç for a station count", async ({
    page,
}) => {
    await workspace(page, false, { stations: null, language: "tr" });
    await openStationsForm(page, stationWords.tr);
    await expect(
        page.getByRole("link", {
            name: "Önce Kurulu güç bölümüne inverter istasyonu sayısını girin.",
            exact: true,
        }),
    ).toBeVisible();
});

test("the station help shows only with the stations effect", async ({
    page,
}) => {
    await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Effect").selectOption("plant_stopped");
    const stationsHelp = page.getByText(
        "Also choose a station running at less than half. If the stations differ in size, choose 'Some panels out'.",
        { exact: true },
    );
    await expect(page.getByLabel("Start", { exact: true })).toBeVisible();
    await expect(stationsHelp).toHaveCount(0);
    await page
        .getByLabel("Effect")
        .selectOption({ label: "Inverter stations out" });
    await expect(stationsHelp).toBeVisible();
    await page.getByLabel("Title").fill("Inverter disconnected");
    await page.getByLabel("Started on", { exact: true }).fill("2026-11-03");
    await page
        .getByRole("checkbox", { name: "Station 2", exact: true })
        .check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(stationsHelp).toBeVisible();
    await expect(page.getByText(/^Record each fault separately/)).toHaveCount(
        0,
    );
    await expect(
        page.getByText(/^When the stations are back, end this outage/),
    ).toHaveCount(0);
});

for (const [recorded, powers, help] of [
    ["every", [5, 1], "Also choose a station running at less than half."],
    [
        "one",
        [5, null, null],
        "Also choose a station running at less than half. If the stations differ in size, choose 'Some panels out'.",
    ],
] as const)
    test(`the station help with the power of ${recorded} station recorded`, async ({
        page,
    }) => {
        await workspace(page, false, {
            capacityRows: [
                {
                    ...defaultRowLayout,
                    entry: 1,
                    first_day: "2026-01-01",
                    state: "current",
                    dc_capacity_mw: 8.4,
                    export_limit_mw: 6,
                    inverter_station_count: powers.length,
                    stations: powers.map((ac_capacity_mw, index) => ({
                        number: index + 1,
                        name: "",
                        ac_capacity_mw,
                        inverter_make: "",
                        field_sources: {},
                    })),
                },
            ],
        });
        await openStationsForm(page);
        await expect(page.getByText(help, { exact: true })).toBeVisible();
    });

test("changing the effect keeps the period the operator entered", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await page.getByLabel("Title").fill("Inverter disconnected");
    const effect = page.getByLabel("Effect");
    await effect.selectOption("plant_stopped");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-03T09:30");
    await page
        .getByLabel("End (optional)", { exact: true })
        .fill("2026-11-05T10:00");
    await effect.selectOption({ label: "Inverter stations out" });
    const firstDay = page.getByLabel("Started on", { exact: true });
    await expect(firstDay).toHaveValue("2026-11-03");
    await expect(firstDay).toHaveAttribute("min", "2026-01-01");
    await expect(
        page.getByLabel("Back in service on (optional)", {
            exact: true,
        }),
    ).toHaveValue("2026-11-05");
    await effect.selectOption({ label: "Full outage" });
    await expect(page.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-11-03T09:30",
    );
    await expect(
        page.getByLabel("End (optional)", { exact: true }),
    ).toHaveValue("2026-11-05T10:00");
    await effect.selectOption({ label: "Inverter stations out" });
    await page
        .getByRole("checkbox", { name: "Station 2", exact: true })
        .check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Stations out: 2", { exact: true }),
    ).toBeVisible();
    expect(state.incident()).toMatchObject({
        starts_at: PARTIAL_START,
        ends_at: "2026-11-04T21:00:00.000Z",
    });
});

test("a stations record without a station names the station group", async ({
    page,
}) => {
    await workspace(page);
    await openStationsForm(page);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    const group = page.getByRole("group", { name: "Stations out" });
    await expect(
        group.getByText("Choose the stations that are out.", { exact: true }),
    ).toBeVisible();
    await page
        .getByRole("alert")
        .getByRole("button", {
            name: "Stations out: Choose the stations that are out.",
        })
        .click();
    await expect(
        page.getByRole("checkbox", { name: "Station 1", exact: true }),
    ).toBeFocused();
});

test("a viewer's stations record is sent as a proposal with plant days", async ({
    page,
}) => {
    const state = await workspace(page, false, { role: "viewer" });
    await openStationsForm(page);
    await page.getByLabel("Started on", { exact: true }).fill("2026-11-03");
    await page
        .getByRole("checkbox", { name: "Station 3", exact: true })
        .check();
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => state.proposals().length).toBe(1);
    expect(state.proposals()[0]).toMatchObject({
        action: "create",
        values: {
            effect: "stations_out",
            stations_out: [3],
            available_dc_mw: null,
            starts_at: PARTIAL_START,
            ends_at: null,
            expected_return_on: null,
        },
    });
    expect(state.incident()).toBeNull();
});

test("a first report of stations out takes an expected return day", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Report outage" });
    await form
        .getByLabel("Effect", { exact: true })
        .selectOption("stations_out");
    await form.getByLabel("Started on", { exact: true }).fill("2026-11-03");
    await form.getByRole("checkbox", { name: "Station 4" }).check();
    await form.getByText("Add an expected return", { exact: true }).click();
    const expected = form.getByLabel("Expected return (optional)", {
        exact: true,
    });
    await expect(expected).toHaveAttribute("min", "2026-11-04");
    await expected.fill("2026-11-20");
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Expected return: 20 Nov 2026")).toBeVisible();
    expect(state.incident()).toMatchObject({
        stations_out: [4],
        expected_return_on: "2026-11-20",
    });
});

for (const language of ["en", "tr"] as const) {
    test(`expected return day appears only for open partial outages, renders on the card and clears on return in ${language}`, async ({
        page,
    }) => {
        const en = language === "en";
        const state = await workspace(page, false, { language });
        await page
            .getByRole("button", {
                name: en ? "Outages" : "Kesintiler",
                exact: true,
            })
            .click();
        await page
            .getByRole("button", {
                name: en ? "Report outage" : "Kesinti bildir",
                exact: true,
            })
            .click();
        const editor = page.getByRole("region", {
            name: en
                ? /^(Report|Edit) outage$/
                : /^Kesinti(yi düzenle| bildir)$/,
        });
        const expectedField = editor.getByLabel(
            en
                ? "Expected return (optional)"
                : "Beklenen dönüş günü (isteğe bağlı)",
            { exact: true },
        );
        const effect = editor.getByLabel(en ? "Effect" : "Etki", {
            exact: true,
        });
        // Wait for the editor and its effect selector before asserting hidden fields.
        await expect(editor).toBeVisible();
        await expect(effect).toHaveValue("");
        await expect(effect.locator("option").first()).toHaveText(
            en ? "Choose" : "Seçin",
        );
        await effect.selectOption("reduced_capacity");
        await editor
            .getByLabel(en ? "Title (optional)" : "Başlık (isteğe bağlı)", {
                exact: true,
            })
            .fill("Panel repair");
        await editor
            .getByLabel(en ? "Started on" : "Başladığı gün", {
                exact: true,
            })
            .fill("2026-11-03");
        const panels = en
            ? "Panel capacity still in service (MWp)"
            : "Devrede kalan panel gücü (MWp)";
        await editor.getByLabel(panels).fill("4");
        const save = page.getByRole("button", {
            name: en ? "Save" : "Kaydet",
            exact: true,
        });
        // A first entry only offers the day.
        await expect(expectedField).toBeHidden();
        await save.click();
        await page
            .getByRole("button", {
                name: en ? "Edit outage" : "Kesintiyi düzenle",
                exact: true,
            })
            .click();
        await expect(expectedField).toBeVisible();
        await expect(expectedField).toHaveAttribute("min", "2026-11-04");
        await expect(expectedField).not.toHaveAttribute("max");
        const firstDayHelp = editor.getByText(
            en
                ? /Enter the day the fault began, even if it was weeks ago\./
                : /Arıza haftalar önce başladıysa bile başladığı günü girin\./,
        );
        await expect(firstDayHelp).toBeVisible();
        const helpBeforeExpected = await firstDayHelp.evaluate(
            (helpEl, inputEl) =>
                Boolean(
                    helpEl.compareDocumentPosition(inputEl) &
                    Node.DOCUMENT_POSITION_FOLLOWING,
                ),
            await expectedField.elementHandle(),
        );
        expect(helpBeforeExpected).toBe(true);
        await expect(expectedField).toHaveAccessibleDescription(
            en
                ? "We ask on this day whether it is back."
                : "Bu gün yeniden devrede olup olmadığını sorarız.",
        );
        await expectedField.fill("2026-11-20");

        // Hiding via end date or effect switch preserves draft when returning to open partial.
        const endField = editor.getByLabel(
            en
                ? "Back in service on (optional)"
                : "Devreye girdiği gün (isteğe bağlı)",
            { exact: true },
        );
        await endField.fill("2026-11-08");
        await expect(expectedField).toHaveCount(0);
        await endField.fill("");
        await expect(expectedField).toHaveValue("2026-11-20");
        await effect.selectOption("plant_stopped");
        await expect(expectedField).toHaveCount(0);
        await effect.selectOption("reduced_capacity");
        await expect(expectedField).toHaveValue("2026-11-20");

        await save.click();

        const cardLine = en
            ? "Expected return: 20 Nov 2026"
            : "Beklenen dönüş günü: 20 Kasım 2026";
        await expect(page.getByText(cardLine, { exact: true })).toBeVisible();
        expect(state.incident()).toMatchObject({
            effect: "reduced_capacity",
            expected_return_on: "2026-11-20",
        });

        // Stale edit diff displays the changed expected return day in formatted prose.
        await page
            .getByRole("button", {
                name: en ? "Edit outage" : "Kesintiyi düzenle",
                exact: true,
            })
            .click();
        state.elsewhere({ expected_return_on: "2026-11-25" });
        await page
            .getByRole("region", {
                name: en ? "Edit outage" : "Kesintiyi düzenle",
            })
            .getByRole("button", {
                name: en ? "Save" : "Kaydet",
                exact: true,
            })
            .click();
        const staleRow = en
            ? "Expected return: 20 Nov 2026 → 25 Nov 2026"
            : "Beklenen dönüş günü: 20 Kasım 2026 → 25 Kasım 2026";
        await expect(page.getByText(staleRow, { exact: true })).toBeVisible();
        await page
            .getByRole("button", {
                name: en ? "Discard my change" : "Değişikliğimi bırak",
                exact: true,
            })
            .click();

        // Resolving clears expected_return_on and hides the card line.
        await page
            .getByRole("button", {
                name: en ? "Back in service" : "Yeniden devrede",
                exact: true,
            })
            .click();
        await page
            .getByRole("button", {
                name: en ? "Save" : "Kaydet",
                exact: true,
            })
            .click();
        await expect(
            page.getByText(en ? "Ended" : "Sona erdi", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(
                en
                    ? "Expected return: 25 Nov 2026"
                    : "Beklenen dönüş günü: 25 Kasım 2026",
                { exact: true },
            ),
        ).toHaveCount(0);
    });
}

test("outages tab hides the download of an empty list, keeps heading sr-only, merges partial effect, and asks a viewer for no reason", async ({
    page,
}) => {
    await workspace(page, true, { role: "viewer" });
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await expect(
        page.getByText("No outages recorded.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { level: 2, name: "Outages", exact: true }),
    ).toHaveClass(/\bsr-only\b/);
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toHaveCount(0);

    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Report outage", exact: true }),
    ).toHaveCount(0);
    const editor = page.getByRole("region", { name: "Report outage" });
    await editor.getByLabel("Effect").selectOption("reduced_capacity");
    await expect(
        editor.getByLabel("Started on", { exact: true }),
    ).toHaveAccessibleDescription(
        "Enter the day the fault began, even if it was weeks ago.",
    );
    await expect(
        editor.getByText("Installed: 5 MWp", { exact: true }),
    ).toBeVisible();
    await editor.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await expect(editor.getByText(/= 4,000\s*kWp/)).toHaveCount(0);
    await expect(
        editor.getByText("Enter what is left after every fault.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        editor.getByLabel("Reason (optional)", { exact: true }),
    ).toHaveCount(0);
    await expect(
        editor
            .locator(".form-footer")
            .getByRole("button", { name: "Close", exact: true }),
    ).toBeVisible();
});

test("outage card toggles cancel disclosure closed and validates resolution end time", async ({
    page,
}) => {
    const state = await workspace(page);
    await page.getByRole("button", { name: "Outages", exact: true }).click();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const createForm = page.getByRole("region", { name: "Report outage" });
    await createForm.getByLabel("Effect").selectOption("plant_stopped");
    await page
        .getByRole("radio", { name: "Yes, the end is not known" })
        .check();
    await createForm
        .getByLabel("Type", { exact: true })
        .selectOption("inverter");
    await createForm.getByLabel("Title").fill("Inverter trip");
    await createForm
        .getByLabel("Start", { exact: true })
        .fill("2026-11-11T11:00");
    await createForm.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Inverter trip", exact: true }),
    ).toBeVisible();

    const card = page.locator(`#outage-${state.incident()!.id}`);
    const cancelSummary = card.locator("details > summary");
    await cancelSummary.click();
    await expect(
        card.getByRole("button", {
            name: "Cancel this record",
            exact: true,
        }),
    ).toBeVisible();
    await cancelSummary.click();
    await expect(
        card.getByRole("button", {
            name: "Cancel this record",
            exact: true,
        }),
    ).toHaveCount(0);

    await card.getByRole("button", { name: "End outage", exact: true }).click();
    const resolveForm = card.locator("form");
    const endedInput = resolveForm.getByLabel("End", { exact: true });
    await resolveForm.evaluate((form: HTMLFormElement) => {
        form.noValidate = true;
    });
    await endedInput.fill("");
    await resolveForm
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(card.locator(".notice.error")).toContainText(
        "Choose the end time.",
    );

    await endedInput.fill("2026-11-11T09:00");
    await resolveForm
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(card.locator(".notice.error")).toContainText(
        "Choose an end after the start.",
    );
});

for (const [language, text] of [
    [
        "en",
        {
            note: "Grid · 11 Nov 2026, 11:00–13:00 (from production data)",
            edit: "Edit outage",
            end: "End (optional)",
            save: "Save",
        },
    ],
    [
        "tr",
        {
            note: "Şebeke · 11 Kasım 2026, 11:00–13:00 (üretim verisine göre)",
            edit: "Kesintiyi düzenle",
            end: "Bitiş (isteğe bağlı)",
            save: "Kaydet",
        },
    ],
] as const) {
    test(`a stop ended from production data says so and one edit opens it again in ${language}`, async ({
        page,
    }) => {
        const state = await workspace(page, false, { language });
        state.elsewhere({
            id: 51,
            kind: "grid",
            title: "Transformer fault",
            notes: "",
            starts_at: "2026-11-11T08:00:00Z",
            ends_at: "2026-11-11T10:00:00Z",
            ended_from_production: true,
            effect: "plant_stopped",
            stations_out: [],
            available_dc_mw: null,
            expected_return_on: null,
            declared_configuration_id: 31,
            revision: 1,
            status: "resolved",
            created_at: "2026-11-11T08:05:00Z",
            updated_at: "2026-11-11T11:00:00Z",
        });
        await page.goto("/app/w/1/plants/11/outages/");
        await expect(page.getByText(text.note, { exact: true })).toBeVisible();
        await page
            .getByRole("button", { name: text.edit, exact: true })
            .click();
        await page.getByLabel(text.end, { exact: true }).fill("");
        await page
            .getByRole("button", { name: text.save, exact: true })
            .click();
        await expect.poll(() => state.incident()?.ends_at).toBeNull();
    });
}

test("a stop that production data ends under an open editor stays open once its person saves again", async ({
    page,
}) => {
    const state = await workspace(page);
    await create(page);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Title").fill("Transformer fault");
    state.elsewhere({
        status: "resolved",
        ends_at: "2026-11-11T10:00:00Z",
        ended_from_production: true,
    });
    const save = page.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(
        page
            .getByText(
                "Someone changed this outage after you opened it. Your entries are kept.",
            )
            .first(),
    ).toBeVisible();
    await expect(page.getByLabel("Title")).toHaveValue("Transformer fault");
    await save.click();
    await expect
        .poll(() => state.incident())
        .toMatchObject({ title: "Transformer fault", ends_at: null });
});
