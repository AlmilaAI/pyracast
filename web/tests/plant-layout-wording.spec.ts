import { reasonFor } from "./support/workspace";
import type { components } from "../src/lib/schema";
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

type Schemas = components["schemas"];
type LayoutArray = Schemas["CapacityArrayOutput"];
type LayoutStation = Schemas["CapacityStationOutput"];
type LayoutRow = Schemas["CapacityRowOutput"];

const settingsPath = "/app/w/1/plants/11/settings/?view=configuration";

const emptyStorage: LayoutRow["storage"] = {
    present: null,
    power_mw: null,
    energy_mwh: null,
    coupling: null,
    charges_from_grid: null,
    in_licence: null,
    in_market_unit: null,
};

const emptyOtherGeneration: LayoutRow["other_generation"] = {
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

const angledMultiArrays: LayoutArray[] = [
    {
        position: 1,
        dc_share: "0.600000",
        placement: "roof",
        mount: "fixed",
        tilt: 15,
        azimuth: 200,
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
        azimuth: 210,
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

const stationsWithAc: LayoutStation[] = [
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

const stationsWithoutAc: LayoutStation[] = [
    {
        number: 1,
        name: "North roof",
        ac_capacity_mw: null,
        inverter_make: "SMA",
        field_sources: {},
    },
    {
        number: 2,
        name: "South roof",
        ac_capacity_mw: null,
        inverter_make: "Sungrow",
        field_sources: {},
    },
];

function makePlant({
    rows,
    mountingType,
    forecastUnavailableReason = null,
    inverterCapacityMw = null,
}: {
    rows: LayoutRow[];
    mountingType: "fixed" | "tracking" | null;
    forecastUnavailableReason?: Parameters<typeof reasonFor>[0] | null;
    inverterCapacityMw?: number | null;
}) {
    return {
        ...plant,
        parameters: {
            inverter_capacity_mw: inverterCapacityMw,
            measurement_basis: "net_export" as const,
            mounting_type: mountingType,
            forecast_reasons: forecastUnavailableReason
                ? [
                      reasonFor(
                          forecastUnavailableReason,
                          rows.find((r) => r.state === "current")?.first_day ??
                              rows[0]?.first_day ??
                              "2025-10-01",
                          {},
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
    };
}

async function mockSettings(
    page: Page,
    {
        plantData,
        role = "admin",
        language = "en",
    }: {
        plantData: ReturnType<typeof makePlant>;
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

function sectionByHeading(page: Page, heading: string) {
    return page.locator("section").filter({
        has: page.getByRole("heading", { name: heading, exact: true }),
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`single tracker layout uses plain mounting-first line, GCR percent, axis words, plain AC label and contact note (${language})`, async ({
        page,
    }) => {
        const trackerRow: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: 100,
            dc_capacity_mw: 130.48,
            inverter_capacity_mw: 100,
            inverter_station_count: null,
            state: "current",
            arrays: [assumedTrackerArray],
            stations: [],
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [trackerRow],
                mountingType: "tracking",
                forecastUnavailableReason: null,
                inverterCapacityMw: 100,
            }),
            role: "viewer",
            language,
        });
        await page.goto(settingsPath);

        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        const layout = capacity.locator(".capacity-layout");

        await expect(layout.locator(".capacity-layout-heading")).toHaveText(
            tr ? "Panel grupları" : "Arrays",
        );
        await expect(layout.locator(".capacity-layout-group li")).toHaveText([
            tr
                ? "Arazide (varsayılan), tek eksenli takip"
                : "On the ground (assumed), single-axis tracking",
        ]);
        expect(await layout.textContent()).not.toContain("100%");
        expect(await layout.textContent()).not.toContain("%100");

        const acEntry = layout.locator("dl div").filter({
            has: page.locator("dt").filter({
                hasText: new RegExp(
                    `^${tr ? "İnverter gücü" : "Inverter capacity"}$`,
                ),
            }),
        });
        await expect(acEntry.locator("dt + dd")).toHaveText("100\u00a0MW AC");
        expect(await layout.textContent()).not.toContain(
            tr ? "Beyan edilen" : "Declared",
        );

        await expect(layout.locator(".capacity-layout-note")).toHaveText(
            tr
                ? "Varsayılan değerler farklıysa bize yazın: info@pyracast.app"
                : "If an assumed value is wrong, write to us: info@pyracast.app",
        );

        const disclosure = layout.locator("details");
        await disclosure.locator("summary").click();
        const axisEntry = disclosure.locator("dl div").filter({
            has: page.locator("dt").filter({
                hasText: new RegExp(`^${tr ? "Eksen" : "Axis"}$`),
            }),
        });
        await expect(axisEntry.locator("dt + dd")).toHaveText(
            tr ? "kuzey-güney (varsayılan)" : "north-south (assumed)",
        );
        const gcrEntry = disclosure.locator("dl div").filter({
            has: page.locator("dt").filter({
                hasText: new RegExp(
                    `^${tr ? "Zemin kaplama oranı" : "Ground coverage ratio"}$`,
                ),
            }),
        });
        await expect(gcrEntry.locator("dt + dd")).toHaveText(
            tr ? "%45 (varsayılan)" : "45% (assumed)",
        );
        expect(await disclosure.textContent()).not.toContain(
            tr ? "Sıra aralığı" : "Row spacing",
        );
        expect(await disclosure.textContent()).not.toContain("180°");
    });

    test(`multi-array layout puts forecast notice at head of layout and shows groups, DC power, tilt and compass wording without derived (${language})`, async ({
        page,
    }) => {
        const multiRow: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: 0,
            dc_capacity_mw: 3,
            inverter_capacity_mw: 2.5,
            inverter_station_count: 2,
            state: "current",
            arrays: angledMultiArrays,
            stations: stationsWithAc,
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [multiRow],
                mountingType: null,
                forecastUnavailableReason: "export_limit_zero",
                inverterCapacityMw: 2.5,
            }),
            role: "admin",
            language,
        });
        await page.goto(settingsPath);

        const detailsPanel = sectionByHeading(
            page,
            tr ? "Teknik bilgiler" : "Technical details",
        );
        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        const layout = capacity.locator(".capacity-layout");
        const noticeText = tr
            ? "Şebekeye veriş sınırı sıfır olan santraller için tahmin yapılmıyor."
            : "No forecast is made for plants with a grid export limit of zero.";

        await expect(layout).toBeVisible();
        await expect(
            detailsPanel.getByText(noticeText, { exact: true }),
        ).toHaveCount(0);
        const notice = layout.getByText(noticeText, { exact: true });
        await expect(notice).toBeVisible();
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

        await expect(layout.locator(".capacity-layout-group li")).toHaveText([
            tr
                ? "Grup 1 · Çatıda, sabit · 1,8\u00a0MWp · %60 · eğim 15° · güneye dönük, 20° batıya"
                : "Array 1 · On a roof, fixed · 1.8\u00a0MWp · 60% · tilt 15° · facing south, 20° toward west",
            tr
                ? "Grup 2 · Çatıda, sabit · 1,2\u00a0MWp · %40 · eğim 15° · güneybatıya dönük, 15° güneye"
                : "Array 2 · On a roof, fixed · 1.2\u00a0MWp · 40% · tilt 15° · facing southwest, 15° toward south",
        ]);

        const pageText = (await page.locator("main").textContent()) ?? "";
        expect(pageText).not.toContain(tr ? "(hesaplanan)" : "(derived)");
        expect(pageText).not.toContain("200°");
        expect(pageText).not.toContain("210°");
    });

    test(`read-only export limit in CapacityEditor explains it is set by Pyracast (${language})`, async ({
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
            arrays: angledMultiArrays,
            stations: stationsWithAc,
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [zeroExportRow],
                mountingType: null,
                forecastUnavailableReason: "export_limit_zero",
                inverterCapacityMw: 2.5,
            }),
            role: "admin",
            language,
        });
        await page.goto(settingsPath);

        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        await capacity.getByRole("button", { name: /MWp/ }).click();
        await expect(
            capacity.getByText(
                tr
                    ? "Pyracast belirledi. Değişmesi gerekiyorsa Pyracast'e yazın: info@pyracast.app"
                    : "Set by Pyracast. If it should change, write to Pyracast: info@pyracast.app",
                { exact: true },
            ),
        ).toBeVisible();
    });

    test(`station AC clearing hint appears beside AC total and station count only when stations hold AC values (${language})`, async ({
        page,
    }) => {
        const hintText = tr
            ? "Bu değeri değiştirirseniz istasyonların AC değerleri silinir."
            : "Saving a different value clears the stations' AC values.";

        const withAcRow: LayoutRow = {
            entry: 1,
            first_day: "2025-10-01",
            export_limit_mw: 2,
            dc_capacity_mw: 3,
            inverter_capacity_mw: 2.5,
            inverter_station_count: 2,
            state: "current",
            arrays: angledMultiArrays,
            stations: stationsWithAc,
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [withAcRow],
                mountingType: null,
                forecastUnavailableReason: null,
                inverterCapacityMw: 2.5,
            }),
            role: "admin",
            language,
        });
        await page.goto(settingsPath);

        const detailsPanel = sectionByHeading(
            page,
            tr ? "Teknik bilgiler" : "Technical details",
        );
        const capacity = sectionByHeading(
            page,
            tr ? "Kurulu güç (DC / AC)" : "Capacity (DC / AC)",
        );
        const acInput = detailsPanel.getByLabel(
            tr
                ? "İnverter gücü (MW AC, isteğe bağlı)"
                : "Inverter capacity (MW AC, optional)",
            { exact: true },
        );
        await expect(acInput).toHaveAccessibleDescription(hintText);

        await capacity.getByRole("button", { name: /MWp/ }).click();
        const stationInput = capacity.getByLabel(
            tr
                ? "İnverter istasyonu sayısı (isteğe bağlı)"
                : "Number of inverter stations (optional)",
            { exact: true },
        );
        await expect(stationInput).toHaveAccessibleDescription(hintText);

        await capacity
            .getByRole("button", {
                name: tr ? "Vazgeç" : "Cancel",
                exact: true,
            })
            .click();
        await capacity
            .getByRole("button", {
                name: tr ? "Değişiklik ekle" : "Add a change",
                exact: true,
            })
            .click();
        await expect(stationInput).toHaveAccessibleDescription("");

        const withoutAcRow: LayoutRow = {
            ...withAcRow,
            stations: stationsWithoutAc,
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [withoutAcRow],
                mountingType: null,
                forecastUnavailableReason: null,
                inverterCapacityMw: 2.5,
            }),
            role: "admin",
            language,
        });
        await page.goto(settingsPath);

        await expect(capacity.locator(".capacity-layout")).toBeVisible();
        await expect(acInput).toHaveAccessibleDescription("");
        await capacity.getByRole("button", { name: /MWp/ }).click();
        await expect(stationInput).toHaveAccessibleDescription("");
    });

    test(`no row in force labels the empty layout line and omits "this layout" from the forecast notice (${language})`, async ({
        page,
    }) => {
        const plannedOnlyRow: LayoutRow = {
            entry: 2,
            first_day: "2027-01-01",
            export_limit_mw: 0,
            dc_capacity_mw: 12,
            inverter_capacity_mw: 10,
            inverter_station_count: null,
            state: "planned",
            arrays: [assumedTrackerArray],
            stations: [],
            storage: emptyStorage,
            other_generation: emptyOtherGeneration,
            field_sources: {},
        };
        await mockSettings(page, {
            plantData: makePlant({
                rows: [plannedOnlyRow],
                mountingType: null,
                forecastUnavailableReason: "export_limit_zero",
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
        const layout = capacity.locator(".capacity-layout");
        const emptyLine = layout.getByText(
            tr
                ? "Panel düzeni: henüz belirlenmedi"
                : "Panel layout: not set yet",
            { exact: true },
        );
        const notice = capacity.getByText(
            tr
                ? "Şebekeye veriş sınırı sıfır olan santraller için tahmin yapılmıyor."
                : "No forecast is made for plants with a grid export limit of zero.",
            { exact: true },
        );
        await expect(emptyLine).toBeVisible();
        await expect(notice).toBeVisible();
        await expect(
            capacity.locator(
                ".capacity-row + .capacity-layout-forecast-notice",
            ),
        ).toHaveText(
            tr
                ? "Şebekeye veriş sınırı sıfır olan santraller için tahmin yapılmıyor."
                : "No forecast is made for plants with a grid export limit of zero.",
        );
        const noticeBeforeEmpty = await notice.evaluate(
            (noticeNode, emptyNode) =>
                Boolean(
                    emptyNode &&
                    noticeNode.compareDocumentPosition(emptyNode) &
                        Node.DOCUMENT_POSITION_FOLLOWING,
                ),
            await emptyLine.elementHandle(),
        );
        expect(noticeBeforeEmpty).toBe(true);
        const mainText = (await page.locator("main").textContent()) ?? "";
        expect(mainText).not.toContain(tr ? "Bu düzen" : "this layout");
    });
}
