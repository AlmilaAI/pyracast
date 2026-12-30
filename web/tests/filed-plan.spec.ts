import { expect, test, type Page } from "@playwright/test";
import { planColumn, planHours } from "../src/features/forecast/day-forecast";
import { canShowFiledPlanAction } from "../src/features/forecast/panel/filed-plan-eligibility";
import {
    buildFiledPlanSeed,
    buildFiledPlanSubmission,
    hydrateFiledPlanFromStatus,
    parseFiledPlanMwh,
    type FiledPlanOpenSnapshot,
    type FiledPlanStatus,
} from "../src/features/forecast/panel/filed-plan-model";
import type { Forecast } from "../src/lib/api";
import { accessibilityViolations } from "./support/accessibility";
import { test as browserTest } from "./support/test";
import * as ws from "./support/workspace";

const HOUR = 3_600_000;
const TODAY = "2026-11-14";
const TOMORROW = "2026-11-15";
const iso = (ms: number) => new Date(ms).toISOString();

function dayHours(date: string) {
    const start = Date.parse(`${date}T00:00:00+03:00`);
    return Array.from({ length: 24 }, (_, hour) => ({
        starts_at: iso(start + hour * HOUR),
        ends_at: iso(start + (hour + 1) * HOUR),
    }));
}

function makeForecast(
    date: string,
    at: (h: number, q: number) => number | null,
    options: {
        step?: 15 | 60;
        asOf?: string;
        planDeadlines?: Forecast["plan_deadlines"];
        reference?: Forecast["reference"];
        figureStamp?: string | null;
        forecastId?: number | null;
        outageScenario?: Forecast["outage_scenario"];
        otherFigure?: Forecast["other_figure"];
        returnHoursAvailable?: boolean;
        forecastUpdate?: Forecast["forecast_update"];
    } = {},
): Forecast {
    const step = options.step ?? 60;
    const start = Date.parse(`${date}T00:00:00+03:00`);
    const perHour = 60 / step;
    const stepMs = step * 60_000;
    const windows = [
        { start: iso(start + 7 * HOUR), end: iso(start + 17 * HOUR) },
    ];
    const intervals = Array.from({ length: 24 * perHour }, (_, i) => {
        const energy = at(Math.floor(i / perHour), i % perHour);
        return {
            start: iso(start + i * stepMs),
            end: iso(start + (i + 1) * stepMs),
            mean_power_mw: energy == null ? null : energy * perHour,
            energy_mwh: energy,
        };
    });
    const asOf = options.asOf ?? `${TODAY}T13:10:00Z`;
    return ws.answer("PlantForecastOutput", {
        plant_id: 21,
        date,
        timezone: "Europe/Istanbul",
        freshness: "fresh",
        configuration_id: 31,
        forecast_reasons: [],
        as_of: asOf,
        figure_stamp:
            options.figureStamp === undefined
                ? "0123456789abcdef"
                : options.figureStamp,
        selection:
            options.forecastId === null
                ? null
                : {
                      mode: "auto",
                      forecast_id: options.forecastId ?? 501,
                      options: [],
                  },
        outage_scenario: options.outageScenario ?? null,
        other_figure: options.otherFigure ?? null,
        return_hours_available: options.returnHoursAvailable ?? false,
        ...(options.forecastUpdate !== undefined
            ? { forecast_update: options.forecastUpdate }
            : {}),
        plan_deadlines:
            options.planDeadlines === undefined
                ? {
                      sale: `${TODAY}T09:30:00Z`,
                      plan: `${TODAY}T12:30:00Z`,
                      day_start: iso(start),
                      revision_minutes: 30,
                  }
                : options.planDeadlines,
        reference: options.reference ?? null,
        result: {
            start: iso(start),
            end: iso(start + 24 * HOUR),
            resolution_minutes: step,
            complete: true,
            energy_mwh: 20,
            daylight: { status: "normal", complete: true, windows },
            intervals,
        },
    }) as Forecast;
}

function emptyStatus(
    date: string,
    overrides: Partial<FiledPlanStatus> = {},
): FiledPlanStatus {
    return {
        target_date: date,
        status: "none",
        outcome: null,
        revision: 0,
        action: null,
        measurement_basis: null,
        total_mwh: null,
        recorded_at: null,
        declared_filed_at: null,
        recorded_by: null,
        copied_from_trial: false,
        hours: [],
        ...overrides,
    };
}

function confirmedStatus(
    date: string,
    valueAt: (hour: number) => number,
    overrides: Partial<FiledPlanStatus> = {},
): FiledPlanStatus {
    const hours = dayHours(date).map((slot, hour) => ({
        ...slot,
        energy_mwh: valueAt(hour),
    }));
    return {
        target_date: date,
        status: "confirmed",
        outcome: null,
        revision: 1,
        action: "entered_values",
        measurement_basis: "net_export",
        total_mwh: hours.reduce((acc, h) => acc + h.energy_mwh, 0),
        recorded_at: `${TODAY}T13:10:05Z`,
        declared_filed_at: null,
        recorded_by: "Deniz Kaya",
        copied_from_trial: false,
        hours,
        ...overrides,
    };
}

function makePlantSite({
    units = ws.licensed100MwUnits,
    regime = null,
    measurementBasis = "net_export",
}: {
    units?: typeof ws.licensed100MwUnits;
    regime?: {
        revision: number;
        rows: {
            entry: number;
            first_day: string;
            state: "current" | "planned" | "past";
            licence_kind: "licensed" | "unlicensed";
            licence_power_mwe: number | null;
            connection_power_mw: number | null;
            seller: "self" | "aggregator" | "incumbent_supplier" | "other";
            seller_other: string | null;
            scheme: null;
            scheme_ends_on: null;
            purchase_start: null;
            grid_level: "transmission" | "distribution" | null;
            feeds_consumer_at_connection_point: boolean | null;
            field_sources: Record<string, "workspace">;
            warnings: [];
        }[];
    } | null;
    measurementBasis?: "net_export" | "ac_generation";
} = {}) {
    return {
        ...ws.region,
        plant: {
            ...ws.plant,
            display_units: units,
            regime,
            current_configuration: {
                ...ws.plant.current_configuration,
                measurement_basis: measurementBasis,
            },
        },
        reminder: null,
    };
}

async function noHorizontalScroll(page: Page) {
    const fits = await page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
    );
    expect(fits).toBe(true);
}

test("parseFiledPlanMwh enforces strict locale decimal syntax without grouping", () => {
    expect(parseFiledPlanMwh("0,450", "tr")).toEqual({
        ok: true,
        canonical: "0.450",
        normalized6: "0.450000",
    });
    expect(parseFiledPlanMwh("1,234567", "tr")).toEqual({
        ok: true,
        canonical: "1.234567",
        normalized6: "1.234567",
    });
    expect(parseFiledPlanMwh("27.800", "en")).toEqual({
        ok: true,
        canonical: "27.800",
        normalized6: "27.800000",
    });
    expect(parseFiledPlanMwh("  0  ", "tr")).toEqual({
        ok: true,
        canonical: "0",
        normalized6: "0.000000",
    });

    expect(parseFiledPlanMwh("", "tr")).toEqual({ ok: false, reason: "blank" });
    expect(parseFiledPlanMwh("   ", "en")).toEqual({
        ok: false,
        reason: "blank",
    });
    expect(parseFiledPlanMwh("-0,1", "tr")).toEqual({
        ok: false,
        reason: "negative",
    });
    expect(parseFiledPlanMwh("−1", "en")).toEqual({
        ok: false,
        reason: "negative",
    });
    expect(parseFiledPlanMwh("1,1234567", "tr")).toEqual({
        ok: false,
        reason: "too_many_decimals",
    });
    expect(parseFiledPlanMwh("1.1234567", "en")).toEqual({
        ok: false,
        reason: "too_many_decimals",
    });
    // Grouping and wrong decimal mark must be rejected, never silently reinterpreted.
    for (const bad of ["1.234", "1.234,5", "1 234", "1e3", "NaN", "Infinity"]) {
        expect(parseFiledPlanMwh(bad, "tr"), `tr:${bad}`).toEqual({
            ok: false,
            reason: "invalid",
        });
    }
    for (const bad of ["1,234", "1,234.5", "1 234", "1e3", "NaN", "Infinity"]) {
        expect(parseFiledPlanMwh(bad, "en"), `en:${bad}`).toEqual({
            ok: false,
            reason: "invalid",
        });
    }
});

test("canShowFiledPlanAction enforces member rights, live day, deadlines and per-date regime", () => {
    const base = {
        date: TOMORROW,
        live: true,
        issued: true,
        hasPlanDeadlines: true,
        regimeRows: null as
            | {
                  first_day: string;
                  licence_kind: "licensed" | "unlicensed";
              }[]
            | null,
        displayUnitsRegime: "licensed" as const,
        keep: true,
        manage: true,
        propose: false,
    };
    expect(canShowFiledPlanAction(base)).toBe(true);
    // Viewer member allowed.
    expect(
        canShowFiledPlanAction({ ...base, manage: false, propose: true }),
    ).toBe(true);
    // Unknown role rejected even when keep=true.
    expect(
        canShowFiledPlanAction({ ...base, manage: false, propose: false }),
    ).toBe(false);
    // Support visit rejected even with manage=true.
    expect(canShowFiledPlanAction({ ...base, keep: false })).toBe(false);
    // Non-live day or missing deadlines rejected.
    expect(canShowFiledPlanAction({ ...base, live: false })).toBe(false);
    expect(canShowFiledPlanAction({ ...base, hasPlanDeadlines: false })).toBe(
        false,
    );
    // Unlicensed day hidden via regime rows even when server returns plan_deadlines (transmission/aggregator).
    expect(
        canShowFiledPlanAction({
            ...base,
            regimeRows: [
                { first_day: "2026-01-01", licence_kind: "unlicensed" },
            ],
        }),
    ).toBe(false);
    // Date-specific transition: unlicensed today, licensed tomorrow.
    const transition = [
        { first_day: TOMORROW, licence_kind: "licensed" as const },
        { first_day: "2026-01-01", licence_kind: "unlicensed" as const },
    ];
    expect(
        canShowFiledPlanAction({
            ...base,
            date: TODAY,
            regimeRows: transition,
            displayUnitsRegime: "unlicensed",
        }),
    ).toBe(false);
    expect(
        canShowFiledPlanAction({
            ...base,
            date: TOMORROW,
            regimeRows: transition,
            displayUnitsRegime: "unlicensed",
        }),
    ).toBe(true);
    // Fallback to Copy guard when regimeRows is null.
    expect(
        canShowFiledPlanAction({
            ...base,
            regimeRows: null,
            displayUnitsRegime: "unlicensed",
        }),
    ).toBe(false);
});

test("planHours shares Copy rounding, quarters, outages, and dark/sunlit missingness", () => {
    const q = makeForecast(
        TOMORROW,
        (h, i) =>
            h < 7 || h > 16
                ? null
                : h === 12
                  ? 0.1125
                  : h === 13 && i === 2
                    ? null
                    : 0,
        { step: 15 },
    );
    const hours = planHours(q, ws.unlicensed800KwUnits, "tr");
    expect(hours).toHaveLength(24);
    expect(hours[0]!.value).toBe("0,000");
    expect(hours[12]!.value).toBe("0,450");
    expect(hours[12]!.canonical).toBe("0.450");
    // Missing quarter in sunlit hour stays blank (never zeroed).
    expect(hours[13]!.value).toBe("");
    expect(hours[13]!.canonical).toBeNull();
    expect(planColumn(q, ws.unlicensed800KwUnits, "tr")).toBeNull();
});

test("seed, hydration and submission preserve provenance, 6 decimals, declared_filed_at and basis safety", () => {
    const forecast = makeForecast(TOMORROW, (h) =>
        h < 7 || h > 16 ? null : h === 12 ? 27.8746 : 0,
    );
    const seed = buildFiledPlanSeed({
        forecast,
        displayUnits: ws.licensed100MwUnits,
        locale: "tr",
        trial: null,
    });
    expect(seed.seedComplete).toBe(true);
    expect(seed.copiedFigure).toEqual({
        forecast_id: 501,
        figure_stamp: "0123456789abcdef",
        copied_at: forecast.as_of,
        copied_from_trial: false,
    });
    const snapshot: FiledPlanOpenSnapshot = {
        contextKey: "u1|1|11|21|2026-11-15",
        owner: "u1",
        scope: { tenant_id: 1, region_id: 11, plant_id: 21 },
        date: TOMORROW,
        today: TODAY,
        timezone: "Europe/Istanbul",
        locale: "tr",
        displayUnits: ws.licensed100MwUnits,
        measurementBasis: "net_export",
        source: seed,
    };

    // Intact seed on none -> copied_forecast with copied_figure.
    const intact = buildFiledPlanSubmission({
        values: seed.hours.map((h) => h.value),
        snapshot,
        expectedRevision: 0,
        preservedDeclaredFiledAt: null,
        mode: "seed",
    });
    expect(intact.ok).toBe(true);
    if (intact.ok) {
        expect(intact.body.action).toBe("copied_forecast");
        expect(intact.body.copied_figure).toEqual(seed.copiedFigure);
        expect(intact.body.declared_filed_at).toBeUndefined();
    }

    // Confirmed record retains 6 decimal places and preserves declared_filed_at on correction.
    const confirmed = confirmedStatus(
        TOMORROW,
        (h) => (h === 12 ? 1.234567 : 0),
        {
            revision: 2,
            declared_filed_at: "2026-11-14T11:45:00Z",
        },
    );
    const hydratedEdit = hydrateFiledPlanFromStatus({
        server: confirmed,
        snapshot,
    });
    expect(hydratedEdit.mode).toBe("edit");
    expect(hydratedEdit.values[12]).toBe("1,234567");
    expect(hydratedEdit.preservedDeclaredFiledAt).toBe("2026-11-14T11:45:00Z");

    const correction = buildFiledPlanSubmission({
        values: hydratedEdit.values,
        snapshot,
        expectedRevision: hydratedEdit.expectedRevision,
        preservedDeclaredFiledAt: hydratedEdit.preservedDeclaredFiledAt,
        mode: hydratedEdit.mode,
    });
    expect(correction.ok).toBe(true);
    if (correction.ok) {
        expect(correction.body.action).toBe("entered_values");
        expect(correction.body.copied_figure).toBeUndefined();
        expect(correction.body.declared_filed_at).toBe("2026-11-14T11:45:00Z");
        expect(correction.body.hours[12]!.energy_mwh).toBe("1.234567");
    }

    // Measurement basis change never silently carries values across basis.
    const otherBasis = confirmedStatus(TOMORROW, (h) => (h === 12 ? 99 : 0), {
        measurement_basis: "ac_generation",
        revision: 3,
    });
    const hydratedBasis = hydrateFiledPlanFromStatus({
        server: otherBasis,
        snapshot,
    });
    expect(hydratedBasis.mode).toBe("basis_changed");
    expect(hydratedBasis.values[12]).toBe("27,875");
    expect(hydratedBasis.expectedRevision).toBe(3);

    // Unverifiable forecast (missing figure_stamp) submits entered_values without copied_figure.
    const unverifiable = makeForecast(
        TOMORROW,
        (h) => (h < 7 || h > 16 ? null : 1),
        { figureStamp: null },
    );
    const unvSeed = buildFiledPlanSeed({
        forecast: unverifiable,
        displayUnits: ws.licensed100MwUnits,
        locale: "tr",
        trial: null,
    });
    expect(unvSeed.copiedFigure).toBeNull();
});

browserTest(
    "records tomorrow first KGÜP, corrects after reload preserving 6 decimals, and matches hand-check deltas at 390 and 1440",
    async ({ page }) => {
        const hours = dayHours(TOMORROW);
        let forecastCalls = 0;
        let getFiledCalls = 0;
        const posts: Record<string, unknown>[] = [];
        let serverStatus: FiledPlanStatus = emptyStatus(TOMORROW);
        let currentRef: Forecast["reference"] = null;

        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        const session = {
            ...ws.sessionIdentity(ws.firstAccount),
            language: "tr",
        };
        const site = makePlantSite();
        await page.route("**/api/session/", (r) =>
            r.fulfill({ json: session }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([site]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) => {
            forecastCalls++;
            return r.fulfill({
                json: makeForecast(
                    TOMORROW,
                    (h) => (h < 7 || h > 16 ? null : h === 12 ? 27.8746 : 0),
                    { reference: currentRef },
                ),
            });
        });
        await page.route("**/plants/21/filed-plan/**", async (route) => {
            if (route.request().method() === "GET") {
                getFiledCalls++;
                return route.fulfill({ json: serverStatus });
            }
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            posts.push(body);
            const postedHours = body.hours as {
                starts_at: string;
                energy_mwh: string;
            }[];
            const h12 = Number(postedHours[12]!.energy_mwh);
            const nextRev = serverStatus.revision + 1;
            serverStatus = confirmedStatus(
                TOMORROW,
                (h) => Number(postedHours[h]!.energy_mwh),
                {
                    revision: nextRev,
                    outcome: nextRev === 1 ? "recorded" : "revised",
                    declared_filed_at:
                        (body.declared_filed_at as string | undefined) ??
                        (nextRev === 1 ? "2026-11-14T11:40:00Z" : null),
                    hours: postedHours.map((item, idx) => ({
                        starts_at: hours[idx]!.starts_at,
                        ends_at: hours[idx]!.ends_at,
                        energy_mwh:
                            idx === 10 && nextRev === 1
                                ? 1.234567
                                : Number(item.energy_mwh),
                    })),
                },
            );
            currentRef = {
                kind: "confirmed",
                at: `${TODAY}T13:10:05Z`,
                hours: hours.map((slot, idx) => ({
                    start: slot.starts_at,
                    energy_mwh: idx === 12 ? h12 : 0,
                    delta_mwh: idx === 12 ? 27.8746 - h12 : 0,
                })),
            };
            return route.fulfill({ json: serverStatus });
        });

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await expect(
            page.getByRole("heading", { name: "Üretim tahmini", exact: true }),
        ).toBeVisible();
        expect(getFiledCalls).toBe(0);
        await noHorizontalScroll(page);

        const trigger = page.getByRole("button", {
            name: "Bildirdiğim ilk KGÜP",
            exact: true,
        });
        await trigger.click();

        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await expect(
            dialog.getByRole("heading", { name: /15 Kasım 2026 · İlk KGÜP/ }),
        ).toBeVisible();
        expect(getFiledCalls).toBe(1);
        await noHorizontalScroll(page);
        expect(await accessibilityViolations(page)).toEqual([]);

        const hour12 = dialog.getByLabel("12:00 (MWh)");
        await expect(hour12).toHaveValue("27,875");
        await hour12.fill("28,000");

        const beforeRefreshCalls = forecastCalls;
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();

        await expect(dialog).toHaveCount(0);
        const correctTrigger = page.getByRole("button", {
            name: "Kaydı düzelt",
            exact: true,
        });
        await expect(correctTrigger).toBeVisible();
        await expect(correctTrigger).toBeFocused();
        expect(posts).toHaveLength(1);
        expect(posts[0]!.action).toBe("entered_values");
        expect(posts[0]!.expected_revision).toBe(0);
        expect(posts[0]!.copied_figure).toBeUndefined();
        expect(forecastCalls).toBe(beforeRefreshCalls + 1);
        await expect(
            page.getByText("Kaydedildi: 15 Kasım 2026 ilk KGÜP (Pyracast)."),
        ).toBeVisible();
        await expect(
            page.getByText(/Kaydedilen ilk KGÜP’e göre.*12:00'de −0,125/),
        ).toBeVisible();
        await noHorizontalScroll(page);

        // Reload at 1440px and correct record: retains 6 decimals and declared_filed_at.
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.reload();
        await expect(correctTrigger).toBeVisible();
        await correctTrigger.click();
        await expect(dialog).toBeVisible();
        await expect(dialog.getByLabel("10:00 (MWh)")).toHaveValue("1,234567");
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("28,000");
        await dialog.getByLabel("12:00 (MWh)").fill("27,800");
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();

        await expect(dialog).toHaveCount(0);
        expect(posts).toHaveLength(2);
        expect(posts[1]!.expected_revision).toBe(1);
        expect(posts[1]!.action).toBe("entered_values");
        expect(posts[1]!.declared_filed_at).toBe("2026-11-14T11:40:00Z");
        expect(
            (posts[1]!.hours as { energy_mwh: string }[])[10]!.energy_mwh,
        ).toBe("1.234567");
        await expect(
            page.getByText(/Kaydedilen ilk KGÜP’e göre.*12:00'de \+0,075/),
        ).toBeVisible();
        await noHorizontalScroll(page);
    },
);

browserTest(
    "records licensed today after noon including elapsed hours in EN, while Copy stays hidden",
    async ({ page }) => {
        const hours = dayHours(TODAY);
        const posts: Record<string, unknown>[] = [];
        let saved = false;

        await page.clock.setFixedTime(new Date(`${TODAY}T11:30:00Z`));
        await ws.mockApi(page);
        const session = {
            ...ws.sessionIdentity(ws.firstAccount),
            language: "en",
        };
        const site = makePlantSite();
        await page.route("**/api/session/", (r) =>
            r.fulfill({ json: session }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([site]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({
                json: makeForecast(
                    TODAY,
                    (h) => (h < 7 || h > 16 ? null : h === 9 ? 10 : 0),
                    {
                        asOf: `${TODAY}T11:30:00Z`,
                        planDeadlines: {
                            sale: "2026-11-13T09:30:00Z",
                            plan: "2026-11-13T12:30:00Z",
                            day_start: hours[0]!.starts_at,
                            revision_minutes: 30,
                        },
                        reference: saved
                            ? {
                                  kind: "confirmed",
                                  at: `${TODAY}T11:30:05Z`,
                                  hours: hours.map((slot, idx) => ({
                                      start: slot.starts_at,
                                      energy_mwh: idx === 9 ? 10 : 0,
                                      delta_mwh: 0,
                                  })),
                              }
                            : null,
                    },
                ),
            }),
        );
        await page.route("**/plants/21/filed-plan/**", async (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: emptyStatus(TODAY) });
            }
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            posts.push(body);
            saved = true;
            return route.fulfill({
                json: confirmedStatus(TODAY, (h) => (h === 9 ? 10 : 0), {
                    outcome: "recorded",
                    action: "copied_forecast",
                }),
            });
        });

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`/app/w/1/plants/11/forecast/?date=${TODAY}`);
        await expect(
            page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
        ).toHaveCount(0);
        const trigger = page.getByRole("button", {
            name: "First KGÜP I filed",
            exact: true,
        });
        await expect(trigger).toBeVisible();
        await trigger.click();

        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await expect(
            dialog.getByText(
                "First KGÜP filed yesterday · Forecast on screen (MWh)",
            ),
        ).toBeVisible();
        // Elapsed morning hour (09:00 at 14:30 Istanbul) is editable.
        const hour09 = dialog.getByLabel("09:00 (MWh)");
        await expect(hour09).toBeEnabled();
        await expect(hour09).toHaveValue("10.000");
        await expect(dialog.getByLabel("00:00 (MWh)")).toHaveValue("0.000");
        await expect(dialog.getByLabel("23:00 (MWh)")).toHaveValue("0.000");
        await noHorizontalScroll(page);

        await dialog
            .getByRole("button", { name: "Save in Pyracast", exact: true })
            .click();

        await expect(dialog).toHaveCount(0);
        expect(posts).toHaveLength(1);
        expect(posts[0]!.action).toBe("copied_forecast");
        expect(posts[0]!.copied_figure).toEqual({
            forecast_id: 501,
            figure_stamp: "0123456789abcdef",
            copied_at: `${TODAY}T11:30:00Z`,
            copied_from_trial: false,
        });
        expect(posts[0]!.declared_filed_at).toBeUndefined();
        await expect(
            page.getByText("Same as your recorded first KGÜP"),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    },
);

browserTest(
    "early save before 15:30 acknowledges with dated Kaydedildi while sent reference stands",
    async ({ page }) => {
        const hours = dayHours(TOMORROW);
        await page.clock.setFixedTime(new Date(`${TODAY}T11:00:00Z`));
        await ws.mockApi(page);
        const session = {
            ...ws.sessionIdentity(ws.firstAccount),
            language: "tr",
        };
        const site = makePlantSite();
        const sentForecast = makeForecast(
            TOMORROW,
            (h) => (h < 7 || h > 16 ? null : h === 12 ? 12 : 0),
            {
                asOf: `${TODAY}T11:00:00Z`,
                reference: {
                    kind: "sent",
                    at: `${TODAY}T06:00:00Z`,
                    hours: hours.map((slot, idx) => ({
                        start: slot.starts_at,
                        energy_mwh: idx === 12 ? 10 : 0,
                        delta_mwh: idx === 12 ? 2 : 0,
                    })),
                },
            },
        );
        await page.route("**/api/session/", (r) =>
            r.fulfill({ json: session }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([site]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({ json: sentForecast }),
        );
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: emptyStatus(TOMORROW) });
            }
            return route.fulfill({
                json: confirmedStatus(TOMORROW, (h) => (h === 12 ? 12 : 0), {
                    outcome: "recorded",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);

        await expect(
            page.getByText("Kaydedildi: 15 Kasım 2026 ilk KGÜP (Pyracast)."),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Kaydı düzelt", exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(/E-postadaki tahmine göre \(09:00\)/),
        ).toBeVisible();
    },
);

browserTest(
    "allows member viewer, hides from editing support visit with zero filed-plan requests, and hides on unlicensed plant even with deadlines",
    async ({ page }) => {
        const hours = dayHours(TOMORROW);
        const confirmedForecast = makeForecast(
            TOMORROW,
            (h) => (h < 7 || h > 16 ? null : h === 12 ? 12 : 0),
            {
                reference: {
                    kind: "confirmed",
                    at: `${TODAY}T13:10:05Z`,
                    hours: hours.map((slot, idx) => ({
                        start: slot.starts_at,
                        energy_mwh: idx === 12 ? 10 : 0,
                        delta_mwh: idx === 12 ? 2 : 0,
                    })),
                },
            },
        );

        // 1) Member viewer can record.
        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/", (r) =>
            r.fulfill({
                json: ws.paged([
                    ws.tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({
                json: makeForecast(TOMORROW, (h) =>
                    h < 7 || h > 16 ? null : 1,
                ),
            }),
        );
        let viewerPosted = false;
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: emptyStatus(TOMORROW) });
            }
            viewerPosted = true;
            return route.fulfill({
                json: confirmedStatus(TOMORROW, () => 1, {
                    outcome: "recorded",
                }),
            });
        });
        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(viewerPosted).toBe(true);

        // 2) Editing support visit sees comparison, NO action, ZERO filed-plan requests.
        let supportFiledCalls = 0;
        const supportAccount = ws.accountWith({ ...ws.adminUser, id: 71 });
        await page.unrouteAll({ behavior: "ignoreErrors" });
        await ws.mockApi(page, { account: { current: supportAccount } });
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(supportAccount),
                    language: "tr",
                    support: {
                        visit_id: 71,
                        tenant_id: 1,
                        workspace: "Sunfield Energy",
                        ends_at: "2026-11-14T15:00:00Z",
                        editing: true,
                    },
                },
            }),
        );
        await page.route("**/api/tenants/", (r) =>
            r.fulfill({
                json: ws.paged([
                    ws.tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({ json: confirmedForecast }),
        );
        await page.route("**/plants/21/filed-plan/**", (r) => {
            supportFiledCalls++;
            return r.fulfill({ status: 500 });
        });
        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await expect(
            page.getByText(/Kaydedilen ilk KGÜP’e göre/),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: /Bildirdiğim ilk KGÜP|Kaydı düzelt/,
            }),
        ).toHaveCount(0);
        expect(supportFiledCalls).toBe(0);

        // 3) Unlicensed plant with transmission/aggregator deadlines still hides action.
        await page.unrouteAll({ behavior: "ignoreErrors" });
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({
                json: ws.paged([
                    makePlantSite({
                        units: ws.unlicensed800KwUnits,
                        regime: {
                            revision: 1,
                            rows: [
                                {
                                    entry: 1,
                                    first_day: "2026-01-01",
                                    state: "current",
                                    licence_kind: "unlicensed",
                                    licence_power_mwe: null,
                                    connection_power_mw: 0.8,
                                    seller: "aggregator",
                                    seller_other: null,
                                    scheme: null,
                                    scheme_ends_on: null,
                                    purchase_start: null,
                                    grid_level: "transmission",
                                    feeds_consumer_at_connection_point: false,
                                    field_sources: {},
                                    warnings: [],
                                },
                            ],
                        },
                    }),
                ]),
            }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({ json: confirmedForecast }),
        );
        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await expect(
            page.getByRole("heading", { name: "Üretim tahmini", exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: /Bildirdiğim ilk KGÜP|Kaydı düzelt/,
            }),
        ).toHaveCount(0);
    },
);

browserTest(
    "handles quarter hours, outages, missing daylight validation, and active trial seeding without side-effect writes",
    async ({ page }) => {
        const posts: Record<string, unknown>[] = [];
        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );

        const base = makeForecast(
            TOMORROW,
            (h, q) =>
                h < 7 || h > 16
                    ? null
                    : h === 12
                      ? 0.1125
                      : h === 13 && q === 1
                        ? null
                        : h === 11
                          ? 2
                          : 0,
            { step: 15 },
        );
        const stoppedResult = makeForecast(
            TOMORROW,
            (h, q) =>
                h < 7 || h > 16
                    ? null
                    : h === 12
                      ? 0.1125
                      : h === 13 && q === 1
                        ? null
                        : 0,
            { step: 15 },
        ).result!;
        const withOutage: Forecast = {
            ...base,
            outage_scenario: {
                status: "planned",
                evaluated_at: `${TODAY}T12:00:00Z`,
                incident_revision_ids: [1],
                incidents: [],
                result: stoppedResult,
            },
        };
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({ json: withOutage }),
        );
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: emptyStatus(TOMORROW) });
            }
            posts.push(
                route.request().postDataJSON() as Record<string, unknown>,
            );
            return route.fulfill({
                json: confirmedStatus(TOMORROW, () => 0, {
                    outcome: "recorded",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        // Outage zeroed hour 11; 4 × 0.1125 -> 0,450; missing quarter leaves hour 13 blank.
        await expect(dialog.getByLabel("11:00 (MWh)")).toHaveValue("0,000");
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("0,450");
        await expect(dialog.getByLabel("13:00 (MWh)")).toHaveValue("");

        // Submitting with blank sunlit hour focuses it and does not POST.
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog.getByLabel("13:00 (MWh)")).toBeFocused();
        expect(posts).toHaveLength(0);

        // Wrong decimal separator / grouping rejected.
        await dialog.getByLabel("13:00 (MWh)").fill("1.234");
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog.getByLabel("13:00 (MWh)")).toHaveAttribute(
            "aria-invalid",
            "true",
        );
        expect(posts).toHaveLength(0);

        // Valid value saves as entered_values.
        await dialog.getByLabel("13:00 (MWh)").fill("0,500");
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(posts).toHaveLength(1);
        expect(posts[0]!.action).toBe("entered_values");

        // Now test active ready trial seeding and copied_from_trial=true.
        const trialForecast = makeForecast(
            TOMORROW,
            (h) => (h < 7 || h > 16 ? null : h === 12 ? 5 : 0),
            {
                returnHoursAvailable: true,
                otherFigure: {
                    assumption: "outage_over",
                    result: makeForecast(TOMORROW, (h) =>
                        h < 7 || h > 16 ? null : h === 12 ? 8 : 0,
                    ).result!,
                },
            },
        );
        const trialLines = Array.from({ length: 24 }, (_, h) =>
            h === 12 ? "7,250" : "0,000",
        ).join("\n");
        await page.unroute("**/plants/21/forecast/**");
        await page.route("**/plants/21/forecast/**", (r) => {
            if (r.request().url().includes("/return-hours/")) {
                return r.fulfill({
                    json: {
                        figure_stamp: "0123456789abcdef",
                        trial: {
                            outages: [{ label: "Kesinti", choice: "0" }],
                            choices: [{ value: "0", label: "11:00" }],
                            result: trialForecast.other_figure!.result,
                            plan_column: trialLines,
                        },
                    },
                });
            }
            return r.fulfill({ json: trialForecast });
        });
        await page.reload();
        await page
            .getByRole("button", { name: "Başka saat dene", exact: true })
            .click();
        await expect(
            page.getByRole("button", {
                name: "Denemeyi kopyala (24 saat, MWh)",
                exact: true,
            }),
        ).toBeVisible();
        // Running a trial never writes a filed plan.
        expect(posts).toHaveLength(1);

        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        await expect(dialog).toBeVisible();
        await expect(dialog.getByText("Deneme: 11:00 (MWh)")).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("7,250");
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(posts).toHaveLength(2);
        expect(posts[1]!.action).toBe("copied_forecast");
        expect(
            (posts[1]!.copied_figure as Record<string, unknown>)
                .copied_from_trial,
        ).toBe(true);
    },
);

browserTest(
    "handles 409 conflict, lost answer identical retry, double click, late poll superseding, refresh error, and midnight",
    async ({ page }) => {
        const hours = dayHours(TOMORROW);
        await page.clock.install({ time: new Date(`${TODAY}T13:10:00Z`) });
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );

        let forecastResponseCount = 0;
        let failNextForecast = false;
        const stalePollGate: { release?: () => void } = {};
        let useConfirmed = false;
        await page.route("**/plants/21/forecast/**", async (route) => {
            forecastResponseCount++;
            if (failNextForecast) {
                failNextForecast = false;
                return route.fulfill({
                    status: 500,
                    json: { code: "server_error", message: "Hata" },
                });
            }
            if (forecastResponseCount === 2) {
                // Hold this poll so save + targeted refresh can supersede it.
                await new Promise<void>((resolve) => {
                    stalePollGate.release = resolve;
                });
                return route.fulfill({
                    json: makeForecast(
                        TOMORROW,
                        (h) => (h < 7 || h > 16 ? null : h === 12 ? 99 : 0),
                        { reference: null },
                    ),
                });
            }
            return route.fulfill({
                json: makeForecast(
                    TOMORROW,
                    (h) => (h < 7 || h > 16 ? null : h === 12 ? 15 : 0),
                    {
                        reference: useConfirmed
                            ? {
                                  kind: "confirmed",
                                  at: `${TODAY}T13:10:05Z`,
                                  hours: hours.map((slot, idx) => ({
                                      start: slot.starts_at,
                                      energy_mwh: idx === 12 ? 14 : 0,
                                      delta_mwh: idx === 12 ? 1 : 0,
                                  })),
                              }
                            : null,
                    },
                ),
            });
        });

        let postAttempt = 0;
        const postBodies: Record<string, unknown>[] = [];
        let holdPost: (() => void) | null = null;
        await page.route("**/plants/21/filed-plan/**", async (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({
                    json: emptyStatus(TOMORROW, {
                        status: "retracted",
                        revision: 2,
                    }),
                });
            }
            postAttempt++;
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            postBodies.push(body);
            if (postAttempt === 1) {
                // First POST: 409 conflict with newer revision 3.
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "filed_plan_conflict",
                        message: "Conflict",
                        current: confirmedStatus(
                            TOMORROW,
                            (h) => (h === 12 ? 16 : 0),
                            { revision: 3 },
                        ),
                    },
                });
            }
            if (postAttempt === 2) {
                // Hold to test double click, then return 502 (lost answer -> unconfirmed).
                await new Promise<void>((resolve) => {
                    holdPost = resolve;
                });
                return route.fulfill({ status: 502, body: "" });
            }
            // Third POST: identical retry accepted as unchanged.
            useConfirmed = true;
            return route.fulfill({
                json: confirmedStatus(TOMORROW, (h) => (h === 12 ? 14 : 0), {
                    revision: 4,
                    outcome: "unchanged",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await expect(
            page.getByRole("button", {
                name: "Bildirdiğim ilk KGÜP",
                exact: true,
            }),
        ).toBeVisible();
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();

        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        // Draft edits survive a background poll and a 409 conflict.
        await dialog.getByLabel("12:00 (MWh)").fill("14,000");

        // Trigger background poll while dialog is open (cadence.background is 120s).
        await page.clock.fastForward(125_000);
        await expect.poll(() => stalePollGate.release !== undefined).toBe(true);
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("14,000");

        // Save -> 409 conflict retains draft and offers load current.
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog.getByText(/Bu günün kaydı değişti/)).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("14,000");
        expect(postBodies[0]!.expected_revision).toBe(2);

        // Load current loads revision 3's value (16,000).
        await dialog
            .getByRole("button", { name: "Güncel kaydı yükle", exact: true })
            .click();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("16,000");
        await dialog.getByLabel("12:00 (MWh)").fill("14,000");

        // Double click Save while request is in flight -> only 1 POST sent.
        const submitBtn = dialog.locator('button[type="submit"]');
        await submitBtn.click();
        await expect(submitBtn).toBeDisabled();
        await submitBtn.click({ force: true });
        expect(postBodies).toHaveLength(2);
        holdPost!();

        // Lost answer -> unconfirmed, inputs locked, retry sends identical payload.
        await expect(
            dialog.getByText(/Yanıt alınamadı; kayıt işlenmiş olabilir/),
        ).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toBeDisabled();

        // Force the next refresh to fail first to prove refresh error is separate from save.
        failNextForecast = true;
        await dialog
            .getByRole("button", {
                name: "Aynı kaydı tekrar dene",
                exact: true,
            })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(postBodies).toHaveLength(3);
        expect(postBodies[2]).toEqual(postBodies[1]);

        await expect(
            page.getByText(
                "Kaydedildi: 15 Kasım 2026 ilk KGÜP (Pyracast). Tahmin yenilenemedi.",
            ),
        ).toBeVisible();

        // Retry refresh succeeds and supersedes the older held poll.
        await page
            .getByRole("button", { name: "Tahmini yenile", exact: true })
            .click();
        await expect(
            page.getByText(/Kaydedilen ilk KGÜP’e göre.*12:00'de \+1/),
        ).toBeVisible();

        // Release older held poll late: must NOT overwrite the fresh confirmed reference!
        stalePollGate.release?.();
        await page.waitForTimeout(100);
        await expect(
            page.getByText(/Kaydedilen ilk KGÜP’e göre.*12:00'de \+1/),
        ).toBeVisible();
    },
);

browserTest(
    "guards midnight transition when open on today",
    async ({ page }) => {
        const hours = dayHours(TODAY);
        await page.clock.install({ time: new Date(`${TODAY}T20:59:55Z`) });
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({
                json: makeForecast(TODAY, (h) => (h < 7 || h > 16 ? null : 1), {
                    asOf: `${TODAY}T20:59:55Z`,
                    planDeadlines: {
                        sale: "2026-11-13T09:30:00Z",
                        plan: "2026-11-13T12:30:00Z",
                        day_start: hours[0]!.starts_at,
                        revision_minutes: 30,
                    },
                }),
            }),
        );
        await page.route("**/plants/21/filed-plan/**", (r) =>
            r.fulfill({ json: emptyStatus(TODAY) }),
        );

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TODAY}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await expect(
            dialog.getByRole("button", {
                name: "Pyracast’a kaydet",
                exact: true,
            }),
        ).toBeEnabled();

        // Cross local midnight: TODAY becomes yesterday -> Save locks immediately.
        await page.clock.fastForward(10_000);
        await expect(
            dialog.getByText("Bu gün için kayıt şu an yapılamıyor."),
        ).toBeVisible();
        await expect(
            dialog.getByRole("button", {
                name: "Pyracast’a kaydet",
                exact: true,
            }),
        ).toBeDisabled();
    },
);

browserTest(
    "refuses to assume missing status on GET failure, warns on basis change, guards updating state and unsaved navigation",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({
                json: ws.paged([
                    makePlantSite({ measurementBasis: "net_export" }),
                ]),
            }),
        );

        let updating = true;
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({
                json: makeForecast(
                    TOMORROW,
                    (h) => (h < 7 || h > 16 ? null : h === 12 ? 11 : 0),
                    {
                        forecastUpdate: updating
                            ? {
                                  state: "updating",
                                  updated_at: `${TODAY}T12:00:00Z`,
                                  late: false,
                              }
                            : undefined,
                    },
                ),
            }),
        );

        let getCount = 0;
        let postCount = 0;
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                getCount++;
                if (getCount === 1) {
                    return route.fulfill({
                        status: 500,
                        json: {
                            code: "server_error",
                            message: "Sunucu hatası",
                        },
                    });
                }
                return route.fulfill({
                    json: confirmedStatus(
                        TOMORROW,
                        (h) => (h === 12 ? 99 : 0),
                        {
                            measurement_basis: "ac_generation",
                            revision: 2,
                        },
                    ),
                });
            }
            postCount++;
            return route.fulfill({
                json: confirmedStatus(TOMORROW, (h) => (h === 12 ? 11 : 0), {
                    revision: 3,
                    outcome: "revised",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        const trigger = page.getByRole("button", {
            name: "Bildirdiğim ilk KGÜP",
            exact: true,
        });
        await expect(trigger).toBeDisabled();

        updating = false;
        await page.reload();
        await expect(trigger).toBeEnabled();
        await trigger.click();

        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        // Failed GET never shows Save button or assumes status="none".
        await expect(dialog.getByText("Sunucu hatası")).toBeVisible();
        await expect(
            dialog.getByRole("button", { name: "Pyracast’a kaydet" }),
        ).toHaveCount(0);

        // Retry GET -> basis mismatch warning, old 99 MWh NOT carried over (seeded 11,000 instead).
        await dialog
            .getByRole("button", { name: "Tekrar dene", exact: true })
            .click();
        await expect(
            dialog.getByText(
                "Önceki kayıt farklı ölçüm noktasındaydı; değerler taşınmadı.",
            ),
        ).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("11,000");

        // Edit and verify beforeunload guard is active, then cancel without writing.
        await dialog.getByLabel("12:00 (MWh)").fill("12,000");
        const prevented = await page.evaluate(() => {
            const event = new Event("beforeunload", { cancelable: true });
            window.dispatchEvent(event);
            return event.defaultPrevented;
        });
        expect(prevented).toBe(true);

        await dialog
            .getByRole("button", { name: "Vazgeç", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        await expect(trigger).toBeFocused();
        expect(postCount).toBe(0);
    },
);

browserTest(
    "stops save when forecast_basis disagrees with cached plant basis",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        // Cached /sites/ still says net_export, while live forecast_basis says ac_generation.
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({
                json: ws.paged([
                    makePlantSite({ measurementBasis: "net_export" }),
                ]),
            }),
        );
        const forecastWithNewBasis = {
            ...makeForecast(TOMORROW, (h) =>
                h < 7 || h > 16 ? null : h === 12 ? 15 : 0,
            ),
            forecast_basis: {
                panel_capacity_mwp: 100,
                limit_mw: 100,
                limit_kind: null,
                measurement_basis: "ac_generation" as const,
                history_from: null,
                history_through: null,
                latest_usable_production_day: null,
            },
        };
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({ json: forecastWithNewBasis }),
        );
        let posts = 0;
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({
                    json: confirmedStatus(TOMORROW, (h) =>
                        h === 12 ? 12.3 : 0,
                    ),
                });
            }
            posts++;
            return route.fulfill({ status: 500 });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await expect(dialog.getByText(/ölçüm noktası değişti/i)).toBeVisible();
        await expect(
            dialog.getByRole("button", { name: "Pyracast’a kaydet" }),
        ).toHaveCount(0);
        expect(posts).toBe(0);
    },
);

browserTest(
    "keeps unconfirmed state on 429 retry and never marks an unapplied old-basis revision as saved",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date(`${TODAY}T13:10:00Z`));
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({
                json: ws.paged([
                    makePlantSite({ measurementBasis: "net_export" }),
                ]),
            }),
        );
        await page.route("**/plants/21/forecast/**", (r) =>
            r.fulfill({
                json: makeForecast(TOMORROW, (h) =>
                    h < 7 || h > 16 ? null : h === 12 ? 12.3 : 0,
                ),
            }),
        );
        let postCalls = 0;
        const postBodies: Record<string, unknown>[] = [];
        const oldBasisRecord = confirmedStatus(
            TOMORROW,
            (h) => (h === 12 ? 12.3 : 0),
            {
                revision: 1,
                measurement_basis: "ac_generation",
            },
        );
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: oldBasisRecord });
            }
            postCalls++;
            postBodies.push(
                route.request().postDataJSON() as Record<string, unknown>,
            );
            if (postCalls === 1) {
                return route.fulfill({ status: 502, body: "" });
            }
            if (postCalls === 2) {
                return route.fulfill({
                    status: 429,
                    json: {
                        code: "throttled",
                        message: "Çok fazla istek.",
                        retry_after: 5,
                    },
                });
            }
            return route.fulfill({
                json: confirmedStatus(TOMORROW, (h) => (h === 12 ? 12.3 : 0), {
                    revision: 2,
                    outcome: "revised",
                    measurement_basis: "net_export",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("12,300");

        // 1) First POST drops (502) -> unconfirmed, inputs locked.
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(
            dialog.getByText(/Yanıt alınamadı; kayıt işlenmiş olabilir/),
        ).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toBeDisabled();

        // 2) Retry gets 429 -> MUST stay unconfirmed with inputs locked!
        await dialog
            .getByRole("button", {
                name: "Aynı kaydı tekrar dene",
                exact: true,
            })
            .click();
        await expect(dialog.getByText(/Çok fazla istek/)).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toBeDisabled();
        await expect(
            dialog.getByRole("button", {
                name: "Aynı kaydı tekrar dene",
                exact: true,
            }),
        ).toBeVisible();

        // 3) Check current record returns old-basis revision 1 with same 12.3 MWh -> MUST NOT mark saved!
        await dialog
            .getByRole("button", {
                name: "Güncel kaydı kontrol et",
                exact: true,
            })
            .click();
        await expect(dialog).toBeVisible();
        await expect(page.getByText(/Kaydedildi: 15 Kasım 2026/)).toHaveCount(
            0,
        );

        // 4) Resubmit now succeeds as revision 2 with identical payload.
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(postBodies).toHaveLength(3);
        expect(postBodies[2]).toEqual(postBodies[0]);
    },
);

browserTest(
    "preserves edited draft and locks save when a poll returns missing forecast, and computes decimal draft total cleanly",
    async ({ page }) => {
        await page.clock.install({ time: new Date(`${TODAY}T13:10:00Z`) });
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );
        let turnOff = false;
        await page.route("**/plants/21/forecast/**", (r) => {
            if (turnOff) {
                return r.fulfill({
                    json: {
                        ...makeForecast(TOMORROW, () => null),
                        freshness: "missing",
                        result: null,
                        forecasts_off_since: TODAY,
                    },
                });
            }
            return r.fulfill({
                json: makeForecast(TOMORROW, (h) =>
                    h < 7 || h > 16 ? null : h === 12 ? 0.01 : 0,
                ),
            });
        });
        await page.route("**/plants/21/filed-plan/**", (r) =>
            r.fulfill({ json: emptyStatus(TOMORROW) }),
        );

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();

        // Decimal sum boundary: 0,010 + 0,0045 -> 0,015 MWh (never 0,014).
        await dialog.getByLabel("13:00 (MWh)").fill("0,0045");
        await expect(dialog.getByText("Toplam: 0,015 MWh")).toBeVisible();

        // Edit hour 12 to 12,543210, then trigger poll returning forecasts off.
        await dialog.getByLabel("12:00 (MWh)").fill("12,543210");
        turnOff = true;
        await page.clock.fastForward(125_000);

        // Dialog MUST remain mounted with draft intact and Save locked!
        await expect(dialog).toBeVisible();
        await expect(dialog.getByLabel("12:00 (MWh)")).toHaveValue("12,543210");
        await expect(
            dialog.getByText("Bu gün için kayıt şu an yapılamıyor."),
        ).toBeVisible();
        await expect(
            dialog.getByRole("button", {
                name: "Pyracast’a kaydet",
                exact: true,
            }),
        ).toBeDisabled();
    },
);

browserTest(
    "refreshes past 15:30 when an in-flight pre-close read crosses the deadline and surfaces a failed 15:30 refresh",
    async ({ page }) => {
        const hours = dayHours(TOMORROW);
        await page.clock.install({ time: new Date(`${TODAY}T12:29:55Z`) });
        await ws.mockApi(page);
        await page.route("**/api/session/", (r) =>
            r.fulfill({
                json: {
                    ...ws.sessionIdentity(ws.firstAccount),
                    language: "tr",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([makePlantSite()]) }),
        );

        let forecastCall = 0;
        const preCloseGate: { release?: () => void } = {};
        const sentRef: Forecast["reference"] = {
            kind: "sent",
            at: `${TODAY}T06:00:00Z`,
            hours: hours.map((slot, idx) => ({
                start: slot.starts_at,
                energy_mwh: idx === 12 ? 10 : 0,
                delta_mwh: idx === 12 ? 5 : 0,
            })),
        };
        const confirmedRef: Forecast["reference"] = {
            kind: "confirmed",
            at: `${TODAY}T12:29:57Z`,
            hours: hours.map((slot, idx) => ({
                start: slot.starts_at,
                energy_mwh: idx === 12 ? 15 : 0,
                delta_mwh: 0,
            })),
        };
        await page.route("**/plants/21/forecast/**", async (route) => {
            forecastCall++;
            if (forecastCall === 1) {
                return route.fulfill({
                    json: makeForecast(
                        TOMORROW,
                        (h) => (h < 7 || h > 16 ? null : h === 12 ? 15 : 0),
                        { asOf: `${TODAY}T12:29:55Z`, reference: sentRef },
                    ),
                });
            }
            if (forecastCall === 2) {
                // Post-save refresh starts at 12:29:57 and is still in flight across 12:30:00!
                await new Promise<void>((resolve) => {
                    preCloseGate.release = resolve;
                });
                return route.fulfill({
                    json: makeForecast(
                        TOMORROW,
                        (h) => (h < 7 || h > 16 ? null : h === 12 ? 15 : 0),
                        { asOf: `${TODAY}T12:29:58Z`, reference: sentRef },
                    ),
                });
            }
            if (forecastCall === 3) {
                // First post-15:30 refresh fails -> failure MUST stay visible (not swallowed)!
                return route.fulfill({
                    status: 500,
                    json: {
                        code: "server_error",
                        message: "Sunucu hatası",
                    },
                });
            }
            // Retry after 15:30 returns confirmed reference!
            return route.fulfill({
                json: makeForecast(
                    TOMORROW,
                    (h) => (h < 7 || h > 16 ? null : h === 12 ? 15 : 0),
                    { asOf: `${TODAY}T12:30:02Z`, reference: confirmedRef },
                ),
            });
        });
        await page.route("**/plants/21/filed-plan/**", (route) => {
            if (route.request().method() === "GET") {
                return route.fulfill({ json: emptyStatus(TOMORROW) });
            }
            return route.fulfill({
                json: confirmedStatus(TOMORROW, (h) => (h === 12 ? 15 : 0), {
                    outcome: "recorded",
                }),
            });
        });

        await page.goto(`/app/w/1/plants/11/forecast/?date=${TOMORROW}`);
        await expect(
            page.getByText(/E-postadaki tahmine göre \(09:00\)/),
        ).toBeVisible();

        await page
            .getByRole("button", { name: "Bildirdiğim ilk KGÜP", exact: true })
            .click();
        const dialog = page.getByRole("dialog");
        await expect(dialog).toBeVisible();
        await dialog
            .getByRole("button", { name: "Pyracast’a kaydet", exact: true })
            .click();
        await expect(dialog).toHaveCount(0);

        // Wait until post-save pre-15:30 refresh is in flight, then cross 15:30 (12:30Z).
        await expect.poll(() => preCloseGate.release !== undefined).toBe(true);
        await page.clock.fastForward(6_000);
        preCloseGate.release?.();

        // 15:30 reload must have invalidated the pre-close read and surfaced its 500 failure visibly!
        await expect.poll(() => forecastCall).toBe(3);
        await expect(page.getByText(/Sunucu hatası/)).toBeVisible();

        // Retry from the visible refresh error -> confirmed equality arrives immediately!
        await page
            .getByRole("button", { name: /Tekrar dene|Yenile|Güncelle/ })
            .first()
            .click();
        await expect(
            page.getByText("Kaydedilen ilk KGÜP ile aynı"),
        ).toBeVisible();
        await expect(page.getByText(/ekran güncellenemedi/i)).toHaveCount(0);
    },
);
