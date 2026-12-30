import { reasonFor } from "./support/workspace";
import { accessibilityViolations } from "./support/accessibility";
import { withFont } from "./support/font";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    licensed100MwUnits,
    licensed1MwUnits,
    mockApi,
    ownSiteRegime,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
} from "./support/workspace";
import { downloadedPairs } from "./support/workbook";

const settingsPath = "/app/w/1/plants/11/settings/?view=configuration";
const fallbackFont = "Arial, Liberation Sans, sans-serif";

type LayoutArray = {
    position: number;
    dc_share: string;
    placement: "ground" | "roof";
    mount: "fixed" | "single_axis" | "dual_axis" | "other";
    tilt: number | null;
    azimuth: number | null;
    axis_azimuth: number | null;
    gcr: number | null;
    max_angle: number | null;
    backtrack: boolean | null;
    other_description: string;
    bifacial: boolean | null;
    bifaciality: number | null;
    gamma_pdc: number | null;
    thermal_class: "freestanding" | "semi_integrated" | "insulated" | null;
    field_sources: Record<string, "assumed" | "derived">;
};

type LayoutStation = {
    number: number;
    name: string;
    ac_capacity_mw: number | null;
    inverter_make: string;
    field_sources: Record<string, "assumed" | "derived">;
};

type LayoutRow = {
    entry: number;
    first_day: string;
    export_limit_mw: number | null;
    dc_capacity_mw: number;
    inverter_capacity_mw: number | null;
    inverter_station_count: number | null;
    state: "past" | "current" | "planned";
    arrays: LayoutArray[];
    stations: LayoutStation[];
    storage: {
        present: boolean | null;
        power_mw: number | null;
        energy_mwh: number | null;
        coupling: "ac" | "dc" | null;
        charges_from_grid: boolean | null;
        in_licence: boolean | null;
        in_market_unit: boolean | null;
    };
    other_generation: {
        present: boolean | null;
        kind: string;
        power_mw: number | null;
        in_licence: boolean | null;
        in_market_unit: boolean | null;
    };
    field_sources: Record<string, "assumed" | "derived">;
};

type LayoutPlant = {
    id: number;
    name: string;
    region_id: number;
    created_at: string;
    current_configuration: {
        id: number;
        revision: number;
        created_at: string;
        measurement_basis: "net_export" | "ac_generation";
        production_start: string;
        eic: string;
    };
    parameters: {
        inverter_capacity_mw: number | null;
        measurement_basis: "net_export" | "ac_generation";
        mounting_type: "fixed" | "tracking" | null;
        forecast_reasons: ReturnType<typeof reasonFor>[];
        production_start: string;
        eic: string;
    };
    capacity: {
        revision: number;
        rows: LayoutRow[];
    };
    parameters_revision: number;
    forecast_interval_minutes: 15 | 60;
    display_units: typeof plant.display_units;
};

const emptyStorage = {
    present: null,
    power_mw: null,
    energy_mwh: null,
    coupling: null,
    charges_from_grid: null,
    in_licence: null,
    in_market_unit: null,
};

const emptyOtherGeneration = {
    present: null,
    kind: "",
    power_mw: null,
    in_licence: null,
    in_market_unit: null,
};

const assumedTrackerArray: LayoutArray = {
    position: 1,
    dc_share: "1.000000",
    placement: "ground",
    mount: "single_axis",
    tilt: null,
    azimuth: null,
    axis_azimuth: 180,
    gcr: 0.45,
    max_angle: 55,
    backtrack: true,
    other_description: "",
    bifacial: null,
    bifaciality: null,
    gamma_pdc: -0.0035,
    thermal_class: "freestanding",
    field_sources: {
        placement: "assumed",
        axis_azimuth: "assumed",
        gcr: "assumed",
        max_angle: "assumed",
        backtrack: "assumed",
        gamma_pdc: "assumed",
        thermal_class: "assumed",
    },
};

const assumedFixedArray: LayoutArray = {
    position: 1,
    dc_share: "1.000000",
    placement: "ground",
    mount: "fixed",
    tilt: 25,
    azimuth: 180,
    axis_azimuth: null,
    gcr: null,
    max_angle: null,
    backtrack: null,
    other_description: "",
    bifacial: null,
    bifaciality: null,
    gamma_pdc: -0.0035,
    thermal_class: "freestanding",
    field_sources: {
        placement: "assumed",
        tilt: "assumed",
        azimuth: "assumed",
        gamma_pdc: "assumed",
        thermal_class: "assumed",
    },
};

const multiFaceArrays: LayoutArray[] = [
    {
        position: 1,
        dc_share: "0.600000",
        placement: "roof",
        mount: "fixed",
        tilt: 15,
        azimuth: 180,
        axis_azimuth: null,
        gcr: null,
        max_angle: null,
        backtrack: null,
        other_description: "",
        bifacial: false,
        bifaciality: null,
        gamma_pdc: -0.0038,
        thermal_class: "semi_integrated",
        field_sources: { dc_share: "derived" },
    },
    {
        position: 2,
        dc_share: "0.400000",
        placement: "roof",
        mount: "fixed",
        tilt: 15,
        azimuth: 90,
        axis_azimuth: null,
        gcr: null,
        max_angle: null,
        backtrack: null,
        other_description: "",
        bifacial: false,
        bifaciality: null,
        gamma_pdc: -0.0038,
        thermal_class: "semi_integrated",
        field_sources: { dc_share: "derived" },
    },
];

const multiFaceStations: LayoutStation[] = [
    {
        number: 1,
        name: "North roof",
        ac_capacity_mw: 1.5,
        inverter_make: "SMA",
        field_sources: {},
    },
    {
        number: 2,
        name: "South roof",
        ac_capacity_mw: 1,
        inverter_make: "Sungrow",
        field_sources: {},
    },
];

function makePlant({
    rows,
    mountingType,
    forecastUnavailableReason = null,
    inverterCapacityMw = null,
    displayUnits = plant.display_units,
}: {
    rows: LayoutRow[];
    mountingType: "fixed" | "tracking" | null;
    forecastUnavailableReason?: Parameters<typeof reasonFor>[0] | null;
    inverterCapacityMw?: number | null;
    displayUnits?: typeof plant.display_units;
}): LayoutPlant {
    return {
        id: plant.id,
        name: plant.name,
        region_id: plant.region_id,
        created_at: plant.created_at,
        current_configuration: {
            id: 31,
            revision: 1,
            created_at: plant.created_at,
            measurement_basis: "net_export",
            production_start: "2025-10-01",
            eic: "48W0000000001234",
        },
        parameters: {
            inverter_capacity_mw: inverterCapacityMw,
            measurement_basis: "net_export",
            mounting_type: mountingType,
            forecast_reasons: forecastUnavailableReason
                ? [
                      reasonFor(
                          forecastUnavailableReason,
                          rows.find((r) => r.state === "current")?.first_day ??
                              rows[0]?.first_day ??
                              "2025-10-01",
                          { actor: "workspace_admin" },
                      ),
                  ]
                : [],
            production_start: "2025-10-01",
            eic: "48W0000000001234",
        },
        capacity: {
            revision: 3,
            rows,
        },
        parameters_revision: 1,
        forecast_interval_minutes: 60,
        display_units: displayUnits,
    };
}

async function mockLayoutSettings(
    page: Page,
    {
        plantData,
        role = "admin",
        language = "en",
    }: {
        plantData: LayoutPlant;
        role?: "admin" | "viewer";
        language?: "en" | "tr";
    },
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
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: plantData, reminder: null }]),
        }),
    );
}

async function withTextZoom(
    page: Page,
    percent: number,
    check: () => Promise<void>,
) {
    const sheet = await page.evaluateHandle((zoom) => {
        const style = new CSSStyleSheet();
        style.replaceSync(`html { font-size: ${zoom}% !important; }`);
        document.adoptedStyleSheets = [...document.adoptedStyleSheets, style];
        return style;
    }, percent);
    try {
        await check();
    } finally {
        await page.evaluate((adopted) => {
            document.adoptedStyleSheets = document.adoptedStyleSheets.filter(
                (item) => item !== adopted,
            );
        }, sheet);
        await sheet.dispose();
    }
}

function sectionByHeading(page: Page, heading: string) {
    return page.locator("section").filter({
        has: page.getByRole("heading", { name: heading, exact: true }),
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    for (const role of ["admin", "viewer"] as const) {
        test(`single assumed tracker layout renders under current row with disclosure and support note (${language}, ${role})`, async ({
            page,
        }) => {
            const trackerRow: LayoutRow = {
                entry: 1,
                first_day: "2025-10-01",
                export_limit_mw: 100,
                dc_capacity_mw: 130.48,
                inverter_capacity_mw: null,
                inverter_station_count: null,
                state: "current",
                arrays: [assumedTrackerArray],
                stations: [],
                storage: emptyStorage,
                other_generation: emptyOtherGeneration,
                field_sources: {},
            };
            await mockLayoutSettings(page, {
                plantData: makePlant({
                    rows: [trackerRow],
                    mountingType: "tracking",
                    forecastUnavailableReason: null,
                }),
                role,
                language,
            });
            await page.setViewportSize({ width: 390, height: 844 });
            await page.goto(settingsPath);

            const capacity = sectionByHeading(
                page,
                tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
            );
            const detailsPanel = sectionByHeading(
                page,
                tr ? "Teknik bilgiler" : "Technical details",
            );
            await expect(capacity).toBeVisible();
            await expect(detailsPanel).toBeVisible();

            if (role === "viewer") {
                await expect(
                    detailsPanel.getByText(
                        tr ? "Panel montajı" : "Panel mounting",
                        { exact: true },
                    ),
                ).toHaveCount(0);
                await expect(
                    detailsPanel.getByText(
                        tr
                            ? "İnverter gücü (MW AC)"
                            : "Inverter capacity (MW AC)",
                        { exact: true },
                    ),
                ).toHaveCount(0);
            }

            // Layout lives directly inside CapacityList with no duplicate separate layout section.
            await expect(
                capacity.getByText(tr ? "Panel grupları" : "Arrays", {
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                page.getByText(tr ? "Panel grupları" : "Arrays", {
                    exact: true,
                }),
            ).toHaveCount(1);
            await expect(capacity).toContainText(
                tr ? "tek eksenli takipçi" : "single-axis tracking",
            );
            await expect(capacity).toContainText(
                tr ? "Arazide" : "On the ground",
            );
            await expect(capacity).toContainText(
                tr ? "(varsayılan)" : "(assumed)",
            );
            await expect(capacity).toContainText(
                tr
                    ? "Varsayılan değerler farklıysa bize yazın: info@pyracast.app"
                    : "If an assumed value is wrong, write to us: info@pyracast.app",
            );

            // Single <details> disclosure opened via keyboard holds bracketed technical terms and %/°C.
            const disclosure = capacity.locator("details");
            await expect(disclosure).toHaveCount(1);
            const summary = disclosure.locator("summary");
            await expect(summary).toHaveText(tr ? "Ayrıntılar" : "Details");
            await summary.focus();
            await expect(summary).toBeFocused();
            await page.keyboard.press("Enter");
            await expect(disclosure).toHaveAttribute("open", "");
            await expect(disclosure).toContainText(
                tr ? "Zemin kaplama oranı" : "Ground coverage ratio",
            );
            await expect(disclosure).toContainText(tr ? "%45" : "45%");
            await expect(disclosure).toContainText(
                tr
                    ? "Gölge önleme (geri takip)"
                    : "Shade avoidance (backtracking)",
            );
            await expect(disclosure).toContainText(
                tr
                    ? "Modül sıcaklık katsayısı"
                    : "Module temperature coefficient",
            );
            await expect(disclosure).toContainText(tr ? "-0,35" : "-0.35");
            await expect(disclosure).toContainText("%/°C");
            await expect(disclosure).toContainText(
                tr ? "Açık raf" : "Open rack",
            );

            expect(await accessibilityViolations(page)).toEqual([]);
            for (const width of [390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                for (const font of [null, fallbackFont]) {
                    await withFont(page, font, async () => {
                        expect(
                            await page.evaluate(
                                () => document.documentElement.scrollWidth,
                            ),
                        ).toBeLessThanOrEqual(width);
                    });
                }
            }
            await page.setViewportSize({ width: 390, height: 844 });
            await withTextZoom(page, 200, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(390);
            });
        });
    }

    test(`single fixed array keeps fixed forecast notice and empty in-force state shows not set yet (${language})`, async ({
        page,
    }) => {
        const fixedRow: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: 10,
            dc_capacity_mw: 12,
            inverter_capacity_mw: 10,
            inverter_station_count: null,
            state: "current",
            arrays: [assumedFixedArray],
            stations: [],
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockLayoutSettings(page, {
            plantData: makePlant({
                rows: [fixedRow],
                mountingType: "fixed",
                forecastUnavailableReason: "undeclared_array_direction",
                inverterCapacityMw: 10,
            }),
            role: "viewer",
            language,
        });
        await page.goto(settingsPath);
        await expect(
            page.getByText(
                tr
                    ? "Sabit panellerinizin baktığı yön Pyracast tarafından kaydedilene kadar tahminler bekler."
                    : "Forecasts wait until Pyracast records the direction your fixed panels face.",
                { exact: true },
            ),
        ).toBeVisible();

        const plannedOnlyRow: LayoutRow = {
            ...fixedRow,
            entry: 2,
            first_day: "2027-01-01",
            state: "planned",
        };
        await mockLayoutSettings(page, {
            plantData: makePlant({
                rows: [plannedOnlyRow],
                mountingType: "fixed",
                forecastUnavailableReason: "undeclared_array_direction",
                inverterCapacityMw: 10,
            }),
            role: "viewer",
            language,
        });
        await page.goto(settingsPath);
        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        await expect(
            capacity.getByText(
                tr
                    ? "Panel düzeni: henüz belirlenmedi"
                    : "Panel layout: not set yet",
            ),
        ).toBeVisible();
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    for (const role of ["admin", "viewer"] as const) {
        test(`multi-array roof with zero export limit renders arrays, stations, storage, layout notice and Excel file (${language}, ${role})`, async ({
            page,
        }) => {
            const zeroExportRow: LayoutRow = {
                entry: 1,
                first_day: "2025-10-01",
                export_limit_mw: 0,
                dc_capacity_mw: 3,
                inverter_capacity_mw: 2.5,
                inverter_station_count: 2,
                state: "current",
                arrays: multiFaceArrays,
                stations: multiFaceStations,
                storage: {
                    present: true,
                    power_mw: 1,
                    energy_mwh: 2,
                    coupling: "ac",
                    charges_from_grid: false,
                    in_licence: true,
                    in_market_unit: null,
                },
                other_generation: {
                    present: false,
                    kind: "",
                    power_mw: null,
                    in_licence: null,
                    in_market_unit: null,
                },
                field_sources: {},
            };
            await mockLayoutSettings(page, {
                plantData: makePlant({
                    rows: [zeroExportRow],
                    mountingType: null,
                    forecastUnavailableReason: "export_limit_zero",
                    inverterCapacityMw: 2.5,
                }),
                role,
                language,
            });
            await page.setViewportSize({ width: 390, height: 844 });
            await page.goto(settingsPath);

            const capacity = sectionByHeading(
                page,
                tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
            );
            const detailsPanel = sectionByHeading(
                page,
                tr ? "Teknik bilgiler" : "Technical details",
            );
            await expect(capacity).toContainText("0 MW");
            await expect(capacity).toContainText(tr ? "Grup 1" : "Array 1");
            await expect(capacity).toContainText(tr ? "Grup 2" : "Array 2");
            await expect(capacity).toContainText(tr ? "Çatıda" : "On a roof");
            await expect(capacity).not.toContainText(
                tr ? "(hesaplanan)" : "(derived)",
            );
            await expect(capacity).toContainText("North roof");
            await expect(capacity).toContainText("SMA");
            await expect(capacity).toContainText(
                tr ? "Sahada depolama" : "Storage on site",
            );
            await expect(capacity).toContainText(
                tr ? "AC bağlı" : "AC-coupled",
            );
            await expect(
                capacity.getByText(
                    tr
                        ? "Şebekeye veriş sınırı sıfırken henüz tahmin yapılmıyor."
                        : "Forecasts are not yet available when the grid export limit is zero.",
                    { exact: true },
                ),
            ).toBeVisible();

            if (role === "admin") {
                await expect(
                    detailsPanel.getByRole("radiogroup", {
                        name: tr ? "Panel montajı" : "Panel mounting",
                    }),
                ).toHaveCount(0);
            }

            const [download] = await Promise.all([
                page.waitForEvent("download"),
                page
                    .getByRole("button", {
                        name: tr
                            ? "Teknik bilgileri indir (Excel)"
                            : "Download technical details (Excel)",
                    })
                    .click(),
            ]);
            const parsed = await downloadedPairs(download);
            expect(
                parsed[
                    tr ? "Şebekeye veriş sınırı (MW)" : "Grid export limit (MW)"
                ],
            ).toBe(0);
            expect(parsed[tr ? "Montaj" : "Mounting"]).toBe(
                tr ? "Çoklu dizi" : "Multiple arrays",
            );

            expect(await accessibilityViolations(page)).toEqual([]);
            for (const width of [390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
            }
        });
    }

    test(`unknown export limit shows Not known without MW, exports a blank cell and stays read-only in CapacityEditor (${language})`, async ({
        page,
    }) => {
        const unknownLimitRow: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: null,
            dc_capacity_mw: 3,
            inverter_capacity_mw: 2.5,
            inverter_station_count: 2,
            state: "current",
            arrays: multiFaceArrays,
            stations: multiFaceStations,
            storage: {
                present: false,
                power_mw: null,
                energy_mwh: null,
                coupling: null,
                charges_from_grid: null,
                in_licence: null,
                in_market_unit: null,
            },
            other_generation: {
                present: false,
                kind: "",
                power_mw: null,
                in_licence: null,
                in_market_unit: null,
            },
            field_sources: {},
        };
        const plantData = makePlant({
            rows: [unknownLimitRow],
            mountingType: null,
            forecastUnavailableReason: "export_limit_not_known",
            inverterCapacityMw: 2.5,
        });
        await mockLayoutSettings(page, { plantData, role: "admin", language });

        const putBodies: Record<string, unknown>[] = [];
        await page.route("**/plants/21/", (route) => {
            if (route.request().method() === "PUT") {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                putBodies.push(body);
                return route.fulfill({
                    json: {
                        ...plantData,
                        name:
                            typeof body.name === "string"
                                ? body.name
                                : plantData.name,
                        parameters_revision: 2,
                    },
                });
            }
            return route.continue();
        });

        const capacityBodies: Record<string, unknown>[] = [];
        await page.route("**/plants/21/capacity/", (route) => {
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            capacityBodies.push(body);
            return route.fulfill({
                json: {
                    ...plantData,
                    capacity: {
                        revision: 4,
                        rows: [
                            {
                                ...unknownLimitRow,
                                dc_capacity_mw:
                                    typeof body.dc_capacity_mw === "number"
                                        ? body.dc_capacity_mw
                                        : unknownLimitRow.dc_capacity_mw,
                            },
                        ],
                    },
                },
            });
        });

        await page.goto(settingsPath);
        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        const detailsPanel = sectionByHeading(
            page,
            tr ? "Teknik bilgiler" : "Technical details",
        );

        const unknownWord = tr ? "Bilinmiyor" : "Not known";
        await expect(capacity).toContainText(unknownWord);
        expect(await capacity.textContent()).not.toContain(`${unknownWord} MW`);
        expect(await capacity.textContent()).not.toContain(
            `${unknownWord}\u00a0MW`,
        );

        // The file leaves an unknown export limit empty, not 0.
        const [download] = await Promise.all([
            page.waitForEvent("download"),
            page
                .getByRole("button", {
                    name: tr
                        ? "Teknik bilgileri indir (Excel)"
                        : "Download technical details (Excel)",
                })
                .click(),
        ]);
        const parsed = await downloadedPairs(download);
        expect(
            parsed[
                tr ? "Şebekeye veriş sınırı (MW)" : "Grid export limit (MW)"
            ],
        ).toBeNull();

        // Admin can edit name and meter point without sending mounting_type.
        await detailsPanel
            .getByLabel(tr ? "Santral adı" : "Plant name")
            .fill("Updated roof plant");
        await detailsPanel
            .getByLabel(tr ? "Ölçüm noktası" : "Meter point")
            .selectOption("ac_generation");
        await detailsPanel
            .getByRole("button", {
                name: tr ? "Teknik bilgileri kaydet" : "Save technical details",
            })
            .click();
        await expect(
            detailsPanel.getByText(tr ? "Kaydedildi." : "Saved.", {
                exact: true,
            }),
        ).toBeVisible();
        expect(putBodies).toHaveLength(1);
        expect(putBodies[0]).not.toHaveProperty("mounting_type");
        expect(putBodies[0]?.name).toBe("Updated roof plant");
        expect(putBodies[0]?.measurement_basis).toBe("ac_generation");

        // CapacityEditor displays unknown limit as an empty positive-number input and submits null if left empty.
        await capacity.getByRole("button", { name: /MWp/ }).click();
        await expect(
            capacity.locator('input[name="export_limit_mw"]'),
        ).toHaveValue("");
        await expect(capacity).toContainText(unknownWord);
        await capacity
            .getByLabel(tr ? "Panel gücü (DC, MWp)" : "Panel power (DC, MWp)", {
                exact: true,
            })
            .fill("3.5");
        await capacity
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        await expect(capacity.getByRole("status")).toHaveText(
            tr ? "Kaydedildi." : "Saved.",
        );
        expect(capacityBodies).toHaveLength(1);
        expect(capacityBodies[0]?.export_limit_mw).toBeNull();
        expect(capacityBodies[0]?.dc_capacity_mw).toBe(3.5);
    });
}

test("CapacityEditor shows console-set 0 MW read-only and refuses clearing or zeroing a positive export limit", async ({
    page,
}) => {
    const zeroRow: LayoutRow = {
        entry: 1,
        first_day: "2025-10-01",
        export_limit_mw: 0,
        dc_capacity_mw: 3,
        inverter_capacity_mw: 2.5,
        inverter_station_count: 2,
        state: "current",
        arrays: multiFaceArrays,
        stations: multiFaceStations,
        storage: emptyStorage,
        other_generation: emptyOtherGeneration,
        field_sources: {},
    };
    const zeroPlant = makePlant({
        rows: [zeroRow],
        mountingType: null,
        forecastUnavailableReason: "export_limit_zero",
        inverterCapacityMw: 2.5,
    });
    await mockLayoutSettings(page, { plantData: zeroPlant, role: "admin" });
    const zeroWrites: Record<string, unknown>[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        zeroWrites.push(body);
        return route.fulfill({ json: zeroPlant });
    });
    await page.goto(settingsPath);
    const capacity = sectionByHeading(page, "Capacity (DC / AC)");
    await capacity.getByRole("button", { name: /MWp/ }).click();
    await expect(capacity.locator('input[name="export_limit_mw"]')).toHaveCount(
        0,
    );
    await expect(capacity).toContainText("0 MW");
    await capacity
        .getByLabel("Panel power (DC, MWp)", { exact: true })
        .fill("3.2");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect(capacity.getByRole("status")).toHaveText("Saved.");
    expect(zeroWrites).toHaveLength(1);
    expect(zeroWrites[0]?.export_limit_mw).toBe(0);

    // Positive export limit cannot be cleared or zeroed in CapacityEditor.
    const positiveRow: LayoutRow = {
        entry: 1,
        first_day: "2025-10-01",
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        inverter_capacity_mw: null,
        inverter_station_count: null,
        state: "current",
        arrays: [assumedTrackerArray],
        stations: [],
        storage: emptyStorage,
        other_generation: emptyOtherGeneration,
        field_sources: {},
    };
    await mockLayoutSettings(page, {
        plantData: makePlant({
            rows: [positiveRow],
            mountingType: "tracking",
            forecastUnavailableReason: null,
        }),
        role: "admin",
    });
    const positiveWrites: Record<string, unknown>[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        positiveWrites.push(
            route.request().postDataJSON() as Record<string, unknown>,
        );
        return route.fulfill({ status: 400, json: {} });
    });
    await page.goto(settingsPath);
    await capacity.getByRole("button", { name: /MWp/ }).click();
    const limitInput = capacity.getByLabel("Grid export limit (AC, MW)", {
        exact: true,
    });
    await limitInput.fill("0");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect(limitInput.and(page.locator(":invalid"))).toHaveCount(1);
    expect(positiveWrites).toHaveLength(0);

    await limitInput.fill("");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect(limitInput.and(page.locator(":invalid"))).toHaveCount(1);
    expect(positiveWrites).toHaveLength(0);
});

test("only an own-site plant's grid limit can be cleared, and never set to zero", async ({
    page,
}) => {
    const limited = {
        reason: "export_limit_below_inverter_capacity" as const,
        rows: [{ ...declaredRoofRow, export_limit_mw: 10 }],
        measurementBasis: "ac_generation" as const,
    };
    await mockForecastNoticeSettings(page, { ...limited, ownSite: true });
    const writes: Record<string, unknown>[] = [];
    await page.route("**/plants/21/capacity/", (route) => {
        writes.push(route.request().postDataJSON() as Record<string, unknown>);
        return route.fulfill({ status: 400, json: {} });
    });
    await page.goto(settingsPath);
    const capacity = sectionByHeading(page, "Capacity (DC / AC)");
    await capacity.getByRole("button", { name: /MWp/ }).click();
    const limit = capacity.getByLabel("Grid export limit (AC, MW)");
    await limit.fill("0");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect(limit.and(page.locator(":invalid"))).toHaveCount(1);
    expect(writes).toHaveLength(0);

    await limit.fill("");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => writes).toHaveLength(1);
    expect(writes[0]?.export_limit_mw).toBeNull();

    await mockForecastNoticeSettings(page, { ...limited, ownSite: false });
    await page.goto(settingsPath);
    await capacity.getByRole("button", { name: /MWp/ }).click();
    await limit.fill("");
    await capacity.getByRole("button", { name: "Save", exact: true }).click();
    await expect(limit.and(page.locator(":invalid"))).toHaveCount(1);
    await expect(capacity.getByText(/^Enter it only if a device/)).toHaveCount(
        0,
    );
});

type ForecastUnavailableReason =
    | "unsupported_mounting"
    | "undeclared_array_direction"
    | "export_limit_below_inverter_capacity"
    | "missing_inverter_capacity"
    | "unsupported_site_equipment"
    | null;

async function mockForecastNoticeSettings(
    page: Page,
    {
        reason,
        rows,
        measurementBasis = "net_export",
        role = "admin",
        language = "en",
        suspended = false,
        supportVisitEditing,
        ownSite,
    }: {
        reason: ForecastUnavailableReason;
        rows: LayoutRow[];
        measurementBasis?: "net_export" | "ac_generation";
        role?: "admin" | "viewer";
        language?: "en" | "tr";
        suspended?: boolean;
        supportVisitEditing?: boolean;
        ownSite?: boolean;
    },
) {
    await page.unrouteAll({ behavior: "ignoreErrors" });
    const account = await mockApi(page);
    const isSupportVisit = supportVisitEditing !== undefined;
    account.current = accountWith({
        language_preference: language,
        ...(isSupportVisit
            ? { is_platform_account: true, can_admin: true }
            : {}),
    });
    const support = isSupportVisit
        ? {
              visit_id: 71,
              tenant_id: 1,
              workspace: "Sunfield Energy",
              ends_at: "2026-11-10T12:30:00Z",
              editing: supportVisitEditing,
          }
        : undefined;
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                ...(support ? { support } : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({
                    id: 1,
                    name: "Sunfield Energy",
                    role: isSupportVisit ? "admin" : role,
                }),
            ]),
        }),
    );
    const plantPayload = {
        id: plant.id,
        name: plant.name,
        region_id: plant.region_id,
        created_at: plant.created_at,
        current_configuration: {
            id: 31,
            revision: 1,
            created_at: plant.created_at,
            measurement_basis: measurementBasis,
            production_start: "2025-10-01",
            eic: "48W0000000001234",
        },
        parameters: {
            inverter_capacity_mw: rows[0]?.inverter_capacity_mw ?? null,
            measurement_basis: measurementBasis,
            mounting_type:
                rows[0]?.arrays.length === 1 &&
                rows[0]?.arrays[0]?.mount === "fixed"
                    ? "fixed"
                    : rows[0]?.arrays.length === 1 &&
                        rows[0]?.arrays[0]?.mount === "single_axis"
                      ? "tracking"
                      : null,
            forecast_reasons: reason
                ? [
                      reasonFor(
                          reason,
                          rows.find((r) => r.state === "current")?.first_day ??
                              rows[0]?.first_day ??
                              "2025-10-01",
                          { actor: "workspace_admin" },
                      ),
                  ]
                : [],
            production_start: "2025-10-01",
            eic: "48W0000000001234",
        },
        regime: ownSite ? ownSiteRegime : null,
        capacity: {
            revision: 3,
            rows,
        },
        parameters_revision: 1,
        forecast_interval_minutes: 60,
        display_units: plant.display_units,
    };
    const sitePayload = {
        ...region,
        status: suspended ? "suspended" : region.status,
        edit_blocked_reason: suspended ? "suspended" : null,
        plant: plantPayload,
        reminder: null,
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged([sitePayload]) }),
    );
}

const declaredRoofRow: LayoutRow = {
    entry: 1,
    first_day: "2025-10-01",
    export_limit_mw: 12,
    dc_capacity_mw: 14,
    inverter_capacity_mw: 12,
    inverter_station_count: null,
    state: "current",
    arrays: multiFaceArrays,
    stations: [],
    storage: emptyStorage,
    other_generation: emptyOtherGeneration,
    field_sources: {},
};

const forecastReasonCopy = {
    en: {
        unsupported_mounting:
            "Forecasts are not yet available for this panel mounting.",
        undeclared_array_direction:
            "Forecasts wait until Pyracast records the direction your fixed panels face.",
        export_limit_below_inverter_capacity:
            "Forecasts are not yet available while the grid export limit is below the inverter capacity. If no device applies this limit, clear it in Settings → Technical details.",
        missing_inverter_capacity:
            "Enter the inverter capacity in Settings → Technical details to get forecasts.",
        missing_inverter_capacity_readonly:
            "Forecasts wait until the workspace administrator enters the inverter capacity.",
        unsupported_site_equipment:
            "Forecasts are not yet available while storage or other generation shares this meter.",
        storageLabel: "Storage on site",
        otherGenLabel: "Other generation on site",
    },
    tr: {
        unsupported_mounting: "Bu panel montajı için henüz tahmin yapılmıyor.",
        undeclared_array_direction:
            "Sabit panellerinizin baktığı yön Pyracast tarafından kaydedilene kadar tahminler bekler.",
        export_limit_below_inverter_capacity:
            "Şebekeye veriş sınırı inverter gücünün altındayken henüz tahmin yapılmıyor. Bu sınırı uygulayan bir cihaz yoksa sınırı Ayarlar → Teknik bilgiler bölümünden silin.",
        missing_inverter_capacity:
            "Tahmin için Ayarlar → Teknik bilgiler bölümünden inverter gücünü girin.",
        missing_inverter_capacity_readonly:
            "Çalışma alanı yöneticisi inverter gücünü girene kadar tahminler bekler.",
        unsupported_site_equipment:
            "Bu ölçüm noktasında depolama veya başka üretim bulunurken henüz tahmin yapılmıyor.",
        storageLabel: "Sahada depolama",
        otherGenLabel: "Sahada başka üretim",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    test(`declared fixed roof shows no unavailability notice and hides unknown equipment rows (${language})`, async ({
        page,
    }) => {
        await mockForecastNoticeSettings(page, {
            reason: null,
            rows: [declaredRoofRow],
            role: "admin",
            language,
        });
        await page.goto(settingsPath);
        const copy = forecastReasonCopy[language];
        await expect(
            page.getByText("Forecasts are not yet available for fixed panels."),
        ).toHaveCount(0);
        await expect(page.getByText(copy.unsupported_mounting)).toHaveCount(0);
        await expect(
            page.getByText(copy.undeclared_array_direction),
        ).toHaveCount(0);
        await expect(page.getByText(copy.storageLabel)).toHaveCount(0);
        await expect(page.getByText(copy.otherGenLabel)).toHaveCount(0);
    });
}

for (const language of ["en", "tr"] as const) {
    test(`every forecast reason shows its named plain notice (${language})`, async ({
        page,
    }) => {
        const copy = forecastReasonCopy[language];
        const reasons: Exclude<ForecastUnavailableReason, null>[] = [
            "unsupported_mounting",
            "undeclared_array_direction",
            "export_limit_below_inverter_capacity",
            "missing_inverter_capacity",
            "unsupported_site_equipment",
        ];
        for (const reason of reasons) {
            const limited = reason === "export_limit_below_inverter_capacity";
            await mockForecastNoticeSettings(page, {
                reason,
                rows: [
                    {
                        ...declaredRoofRow,
                        export_limit_mw: limited ? 10 : 12,
                        inverter_capacity_mw:
                            reason === "missing_inverter_capacity" ? null : 12,
                    },
                ],
                measurementBasis:
                    limited || reason === "missing_inverter_capacity"
                        ? "ac_generation"
                        : "net_export",
                role: "admin",
                language,
            });
            await page.goto(settingsPath);
            const capacity = sectionByHeading(
                page,
                language === "tr"
                    ? "Kurulu güç (DC / AC)"
                    : "Capacity (DC / AC)",
            );
            const detailsPanel = sectionByHeading(
                page,
                language === "tr" ? "Teknik bilgiler" : "Technical details",
            );
            const layout = capacity.locator(".capacity-layout");
            const notice = layout.getByText(copy[reason], { exact: true });
            await expect(notice).toBeVisible();
            await expect(
                detailsPanel.getByText(copy[reason], { exact: true }),
            ).toHaveCount(0);
            const heading = layout.locator(".capacity-layout-heading");
            const noticeBeforeHeading = await notice.evaluate(
                (noticeNode, headingNode) =>
                    Boolean(
                        headingNode &&
                        noticeNode.compareDocumentPosition(headingNode) &
                            Node.DOCUMENT_POSITION_FOLLOWING,
                    ),
                await heading.elementHandle(),
            );
            expect(noticeBeforeHeading).toBe(true);
            await expect(
                page.getByText(
                    "Forecasts are not yet available for fixed panels.",
                ),
            ).toHaveCount(0);
        }
    });
}

for (const language of ["en", "tr"] as const) {
    test(`missing inverter capacity wording follows role on active, suspended, member and support views (${language})`, async ({
        page,
    }) => {
        const copy = forecastReasonCopy[language];
        const missingAcRow: LayoutRow = {
            ...declaredRoofRow,
            inverter_capacity_mw: null,
        };
        const cases: {
            label: string;
            role: "admin" | "viewer";
            suspended: boolean;
            supportVisitEditing?: boolean;
            expected: string;
            forbidden: string;
        }[] = [
            {
                label: "workspace admin on active plant",
                role: "admin",
                suspended: false,
                expected: copy.missing_inverter_capacity,
                forbidden: copy.missing_inverter_capacity_readonly,
            },
            {
                label: "workspace admin on suspended plant",
                role: "admin",
                suspended: true,
                expected: copy.missing_inverter_capacity,
                forbidden: copy.missing_inverter_capacity_readonly,
            },
            {
                label: "workspace member",
                role: "viewer",
                suspended: false,
                expected: copy.missing_inverter_capacity_readonly,
                forbidden: copy.missing_inverter_capacity,
            },
            {
                label: "read-only support visit",
                role: "admin",
                suspended: false,
                supportVisitEditing: false,
                expected: copy.missing_inverter_capacity_readonly,
                forbidden: copy.missing_inverter_capacity,
            },
            {
                label: "active-editing support visit",
                role: "admin",
                suspended: false,
                supportVisitEditing: true,
                expected: copy.missing_inverter_capacity,
                forbidden: copy.missing_inverter_capacity_readonly,
            },
        ];

        for (const scenario of cases) {
            await mockForecastNoticeSettings(page, {
                reason: "missing_inverter_capacity",
                rows: [missingAcRow],
                measurementBasis: "ac_generation",
                role: scenario.role,
                language,
                suspended: scenario.suspended,
                supportVisitEditing: scenario.supportVisitEditing,
            });
            await page.goto(settingsPath);
            await expect(
                page.getByText(scenario.expected, { exact: true }),
                scenario.label,
            ).toBeVisible();
            await expect(
                page.getByText(scenario.forbidden, { exact: true }),
                scenario.label,
            ).toHaveCount(0);
        }
    });
}

test("multi-array layout keeps variable-decimal DC power across licensed and unlicensed tiers", async ({
    page,
}) => {
    const cases: {
        label: string;
        dcCapacityMw: number;
        shares: [string, string];
        displayUnits: typeof plant.display_units;
        expected: [string, string];
        forbidden: string[];
    }[] = [
        {
            label: "licensed 3 MWp",
            dcCapacityMw: 3,
            shares: ["0.600000", "0.400000"],
            displayUnits: licensed1MwUnits,
            expected: ["1.8\u00a0MWp", "1.2\u00a0MWp"],
            forbidden: ["1.800\u00a0MWp", "1.200\u00a0MWp"],
        },
        {
            label: "licensed 12.346 MWp",
            dcCapacityMw: 12.346,
            shares: ["0.500000", "0.500000"],
            displayUnits: licensed100MwUnits,
            expected: ["6.173\u00a0MWp", "6.173\u00a0MWp"],
            forbidden: ["6.17\u00a0MWp"],
        },
        {
            label: "unlicensed 800 kWp",
            dcCapacityMw: 0.8,
            shares: ["0.333333", "0.666667"],
            displayUnits: unlicensed800KwUnits,
            expected: ["267\u00a0kWp", "533\u00a0kWp"],
            forbidden: ["266.67\u00a0kWp", "533.33\u00a0kWp"],
        },
    ];

    for (const scenario of cases) {
        const row: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: null,
            dc_capacity_mw: scenario.dcCapacityMw,
            inverter_capacity_mw: scenario.dcCapacityMw,
            inverter_station_count: null,
            state: "current",
            arrays: [
                { ...multiFaceArrays[0]!, dc_share: scenario.shares[0] },
                { ...multiFaceArrays[1]!, dc_share: scenario.shares[1] },
            ],
            stations: [],
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockLayoutSettings(page, {
            plantData: makePlant({
                rows: [row],
                mountingType: null,
                inverterCapacityMw: scenario.dcCapacityMw,
                displayUnits: scenario.displayUnits,
            }),
            role: "admin",
            language: "en",
        });
        await page.goto(settingsPath);
        const capacity = sectionByHeading(page, "Capacity (DC / AC)");
        for (const text of scenario.expected) {
            await expect(capacity, scenario.label).toContainText(text);
        }
        for (const text of scenario.forbidden) {
            await expect(capacity, scenario.label).not.toContainText(text);
        }
    }
});
