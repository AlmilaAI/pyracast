import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import {
    exportFilename,
    plantFilename,
    readable,
    type ExportFile,
    type SheetCell,
} from "../src/lib/export-file";
import {
    forecastExportFilename,
    outagesExport,
    plantExport,
    productionExport,
    retrospectiveExport,
} from "../src/lib/exports";
import {
    plantsForecastExport,
    type PlantHours,
} from "../src/lib/plants-forecast-export";
import { conformance } from "../src/lib/workbook-conformance";
import { forecastHours } from "../src/features/forecast/day-forecast";
import type { Forecast } from "../src/lib/api";
import type { Language } from "../src/i18n/language";
import type { components } from "../src/lib/schema";
import { fileTexts } from "./support/export-texts";
import {
    methodDate,
    mockPublishedForecast,
    mockRetrospectiveForecast,
    plantPath,
    retrospectiveDate,
    retrospectiveForecast,
} from "./support/forecast-series";
import { test as browserTest } from "./support/test";
import { downloadedRows } from "./support/workbook";
import {
    defaultDisplayUnits,
    defaultRowLayout,
    reasonFor,
    unlicensed800KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];

const plant = {
    id: 21,
    tenantId: 1,
    workspaceName: "Delta",
    regionId: 11,
    name: "Doğu: array",
    timezone: "Europe/Istanbul",
    displayUnits: defaultDisplayUnits,
};
const roof = { ...plant, displayUnits: unlicensed800KwUnits };

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const button = { name: tr ? "Excel indir" : "Download Excel", exact: true };
    browserTest(
        `the past estimate file has a distinct name and column in ${language}`,
        async ({ page }) => {
            await mockRetrospectiveForecast(page, language, "viewer", [
                10,
                null,
                12,
            ]);
            await page.goto(`${plantPath}/forecast/?date=${retrospectiveDate}`);
            const [file] = await Promise.all([
                page.waitForEvent("download"),
                page.getByRole("button", button).click(),
            ]);
            const [header, ...rows] = await downloadedRows(file);
            expect(header).toEqual(
                tr
                    ? ["Tarih", "Başlangıç", "Bitiş", "Model tahmini (MWh)"]
                    : ["Date", "Start", "End", "Model forecast (MWh)"],
            );
            expect(rows.map((row) => row[3] ?? null)).toEqual([10, null, 12]);
            expect(file.suggestedFilename()).toBe(
                `pyracast-w1-sunfield-energy-p11-east-array-${retrospectiveDate}-${tr ? "model-tahmini" : "model-forecast"}.xlsx`,
            );
        },
    );

    browserTest(
        `the published forecast download requests the server workbook in ${language}`,
        async ({ page }) => {
            await mockPublishedForecast(page, language);
            const seen: { search: string; lang: string | null }[] = [];
            await page.route("**/plants/*/forecast/export/**", (route) => {
                seen.push({
                    search: new URL(route.request().url()).search,
                    lang: route.request().headers()["accept-language"] ?? null,
                });
                return route.fulfill({
                    status: 200,
                    contentType:
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    body: "forecast-workbook",
                });
            });
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            const [file] = await Promise.all([
                page.waitForEvent("download"),
                page.getByRole("button", button).click(),
            ]);
            expect(seen).toEqual([
                {
                    search: `?date=${methodDate}&resolution_minutes=60`,
                    lang: language,
                },
            ]);
            expect(file.suggestedFilename()).toBe(
                `pyracast-w1-sunfield-energy-p11-east-array-2026-11-11-20261110T0900-${tr ? "uretim" : "generation"}.xlsx`,
            );
        },
    );
}

browserTest(
    "a failed forecast workbook download says so and leaves the button usable",
    async ({ page }) => {
        await mockPublishedForecast(page, "en");
        await page.route("**/plants/*/forecast/export/**", (route) =>
            route.fulfill({ status: 500, json: { code: "internal_error" } }),
        );
        await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
        const button = page.getByRole("button", {
            name: "Download Excel",
            exact: true,
        });
        await expect(button).toBeEnabled();
        await button.click();
        await expect(
            page.getByText(
                "Excel download failed. Reload the page and try again.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(button).toBeEnabled();
    },
);

browserTest(
    "a stale forecast workbook download returns 409, refreshes the page, and succeeds on retry",
    async ({ page }) => {
        const firstStamp = "1111111111111111";
        const secondStamp = "2222222222222222";
        await mockPublishedForecast(page, "en");
        let forecastReads = 0;
        await page.route("**/api/tenants/**/plants/*/forecast/?*", (route) => {
            forecastReads += 1;
            const refreshed = forecastReads > 1;
            const total = refreshed ? 80 : 100;
            return route.fulfill({
                status: 200,
                json: {
                    ...{
                        tenant_id: 1,
                        workspace_name: "Sunfield Energy",
                        region_id: 11,
                        plant_id: 21,
                        plant_name: "East array",
                        date: methodDate,
                        timezone: "Europe/Istanbul",
                        as_of: "2026-11-10T06:15:00Z",
                        configuration_id: 1,
                        freshness: "fresh",
                        stale_reason: null,
                        unavailable_reason: null,
                        forecast_basis: null,
                        assumed_state: null,
                        provisional_record_days: null,
                        production_by_upload: false,
                        has_confirmed_file: false,
                        old_production_day: null,
                        forecasts_off_since: null,
                        last_mail: null,
                        readings_unavailable: false,
                        forecast_update: {
                            state: "none",
                            updated_at: null,
                            late: false,
                        },
                        refresh_state: "none",
                        forecast_reasons: [],
                        issue: {
                            slot_at: "2026-11-10T06:00:00Z",
                            issued_at: "2026-11-10T06:15:00Z",
                        },
                        selection: {
                            mode: "auto",
                            rule: "latest",
                            forecast_id: refreshed ? 2 : 1,
                            options: [],
                        },
                        outage_scenario: null,
                        other_figure: null,
                        retrospective: null,
                        figure_stamp: refreshed ? secondStamp : firstStamp,
                        result: {
                            complete: true,
                            energy_mwh: total,
                            resolution_minutes: 60,
                            intervals: [
                                {
                                    start: "2026-11-11T06:00:00Z",
                                    end: "2026-11-11T07:00:00Z",
                                    mean_power_mw: total,
                                    energy_mwh: total,
                                    complete: true,
                                },
                            ],
                        },
                    },
                },
            });
        });
        const exportStamps: (string | null)[] = [];
        await page.route("**/plants/*/forecast/export/**", (route) => {
            const stamp = new URL(route.request().url()).searchParams.get(
                "expected_stamp",
            );
            exportStamps.push(stamp);
            if (stamp !== secondStamp) {
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "conflict",
                        message: "Something changed in the meantime.",
                    },
                });
            }
            return route.fulfill({
                status: 200,
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: "fresh-workbook",
            });
        });
        await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
        await expect(page.getByText("100.000\u00a0MWh")).toBeVisible();
        const button = page.getByRole("button", {
            name: "Download Excel",
            exact: true,
        });
        let downloadCount = 0;
        page.on("download", () => {
            downloadCount += 1;
        });
        await button.click();
        await expect(
            page.getByText(
                "The forecast changed. The page was updated — download again.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.getByText("80.000\u00a0MWh")).toBeVisible();
        expect(downloadCount).toBe(0);
        const [file] = await Promise.all([
            page.waitForEvent("download"),
            button.click(),
        ]);
        expect(file.suggestedFilename()).toContain(methodDate);
        expect(exportStamps).toEqual([firstStamp, secondStamp]);
    },
);

browserTest(
    "the forecast workbook download forwards the quarter-hour resolution, manual selection and current stamp",
    async ({ page }) => {
        await mockPublishedForecast(page, "en");
        await page.route("**/api/tenants/**/plants/*/forecast/?*", (route) =>
            route.fulfill({
                status: 200,
                json: {
                    tenant_id: 1,
                    workspace_name: "Sunfield Energy",
                    region_id: 11,
                    plant_id: 21,
                    plant_name: "East array",
                    date: methodDate,
                    timezone: "Europe/Istanbul",
                    as_of: "2026-11-10T06:15:00Z",
                    configuration_id: 1,
                    freshness: "fresh",
                    stale_reason: null,
                    unavailable_reason: null,
                    forecast_basis: null,
                    assumed_state: null,
                    provisional_record_days: null,
                    production_by_upload: false,
                    has_confirmed_file: false,
                    old_production_day: null,
                    forecasts_off_since: null,
                    last_mail: null,
                    readings_unavailable: false,
                    forecast_update: {
                        state: "updated",
                        updated_at: "2026-11-10T07:00:00Z",
                        late: false,
                    },
                    refresh_state: "none",
                    forecast_reasons: [],
                    issue: {
                        slot_at: "2026-11-10T06:00:00Z",
                        issued_at: "2026-11-10T06:15:00Z",
                    },
                    selection: {
                        mode: "manual",
                        rule: null,
                        forecast_id: 7,
                        options: [
                            {
                                forecast_id: 7,
                                fetched_at: "2026-11-10T06:15:00Z",
                                slot_at: "2026-11-10T06:00:00Z",
                            },
                        ],
                    },
                    outage_scenario: null,
                    other_figure: null,
                    retrospective: null,
                    figure_stamp: "3333333333333333",
                    result: {
                        complete: true,
                        energy_mwh: 12,
                        resolution_minutes: 15,
                        intervals: [
                            {
                                start: "2026-11-11T06:00:00Z",
                                end: "2026-11-11T06:15:00Z",
                                mean_power_mw: 48,
                                energy_mwh: 12,
                                complete: true,
                            },
                        ],
                    },
                },
            }),
        );
        const queries: string[] = [];
        await page.route("**/plants/*/forecast/export/**", (route) => {
            queries.push(new URL(route.request().url()).search);
            return route.fulfill({
                status: 200,
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers: {
                    "Content-Disposition":
                        'attachment; filename="pyracast-quarter-forecast.xlsx"',
                },
                body: "quarter-workbook",
            });
        });
        await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
        const [file] = await Promise.all([
            page.waitForEvent("download"),
            page
                .getByRole("button", { name: "Download Excel", exact: true })
                .click(),
        ]);
        expect(file.suggestedFilename()).toBe("pyracast-quarter-forecast.xlsx");
        expect(queries).toEqual([
            `?date=${methodDate}&resolution_minutes=15&forecast_id=7&expected_stamp=3333333333333333`,
        ]);
    },
);

function shown(cell: SheetCell): string | number | null {
    if (cell === null || typeof cell === "string") return cell;
    if (cell.kind === "number") return cell.value;
    if (cell.kind === "day") return cell.day;
    if (cell.kind === "time") return cell.clock + (cell.offset ?? "");
    return cell.wall.slice(0, 16).replace("T", " ") + (cell.offset ?? "");
}

function lines(file: ExportFile, language: Language = "en") {
    const { header, rows } = readable(file, fileTexts(language));
    return [header, ...rows.map((row) => row.map(shown))];
}

function column(file: ExportFile, index: number) {
    return lines(file)
        .slice(1)
        .map((row) => row[index]);
}

function decimals(file: ExportFile, index: number) {
    return file.rows.map((row) => {
        const cell = row[index];
        return typeof cell === "object" && cell?.kind === "number"
            ? cell.decimals
            : null;
    });
}

const interval = (
    starts_at: string,
    ends_at: string,
    energy_mwh: number | null,
    source_kind = "manual",
    shown: { quality?: string; source?: string } = {},
): Schemas["ProductionIntervalOutput"] => {
    const entered = energy_mwh !== null && source_kind === "manual";
    const source = shown.source ?? "meter";
    return {
        starts_at,
        ends_at,
        observation: entered
            ? {
                  id: 5,
                  configuration_id: 31,
                  measurement_basis: "net_export" as const,
                  starts_at,
                  ends_at,
                  energy_mwh,
                  quality: "valid",
                  source,
                  created_at: ends_at,
                  supersedes_id: null,
                  is_reverted: false,
              }
            : null,
        other_basis_observations: [],
        revision_id: entered ? 5 : null,
        effective:
            energy_mwh === null
                ? null
                : {
                      energy_mwh,
                      quality: shown.quality ?? "valid",
                      source: entered ? source : source_kind,
                      source_kind,
                      provisional: source_kind === "realtime_generation",
                      aggregated: false,
                  },
        revert_effective: null,
        provider_originals: [
            {
                starts_at,
                ends_at,
                energy_mwh: entered ? 9 : (energy_mwh ?? 9),
                quality: "valid",
                source_kind: entered ? "realtime_generation" : source_kind,
                provisional: false,
            },
        ],
        can_edit: true,
        can_revert: entered,
        edit_unavailable_reason: null,
        can_propose: false,
        can_propose_revert: false,
        proposal_unavailable_reason: null,
        pending_request_id: null,
    };
};

const outage: Schemas["IncidentOutput"] = {
    id: 51,
    revision: 2,
    kind: "inverter",
    title: '=HYPERLINK("x"), "quoted"',
    notes: "line one\nline two",
    starts_at: "2026-11-11T08:00:00Z",
    ends_at: null,
    planned: false,
    ended_from_production: false,
    effect: "stations_out",
    stations_out: [10, 12],
    available_dc_mw: null,
    grid_limit_mw: null,
    declared_configuration_id: 31,
    status: "active",
    created_at: "2026-11-11T12:00:00Z",
    updated_at: "2026-11-11T12:00:00Z",
};

test("every export names the plant safely in its file name", () => {
    expect(exportFilename("production", plant.name, "2026-11-10")).toBe(
        "production-Doğu- array-2026-11-10.xlsx",
    );
    expect(exportFilename("outages", ' ..con<>|?*"/\\ ')).toBe(
        "outages-con.xlsx",
    );
});

test("a long run of spaces, dots and hyphens is trimmed only at the name edges", () => {
    const run = " .-\t".repeat(12_500);
    expect(exportFilename("outages", `${run}plant${run}`, run)).toBe(
        "outages-plant.xlsx",
    );
    expect(exportFilename("outages", `${run}plant${run}x`)).toBe(
        `outages-plant${" .--".repeat(12_500)}x`.slice(0, 150) + ".xlsx",
    );
});

test("a plant file name shortens the plant and keeps every date and the kind", () => {
    const dates = Array.from({ length: 10 }, (_, day) => `2026-11-1${day}`);
    const name = plantFilename("Alpha ".repeat(40), "generation", ...dates);
    expect(name).toHaveLength(155);
    expect(name).toBe(
        `pyracast-alpha-alpha-alpha-al-${dates.join("-")}-generation.xlsx`,
    );
});

test("a plant file name whose dates and kind leave no room for the plant is refused", () => {
    const dates = Array.from({ length: 13 }, (_, day) => `2026-11-${day + 10}`);
    expect(() => plantFilename("Alpha", "generation", ...dates)).toThrow(
        "The file kind and dates leave no room for the plant.",
    );
});

test("the production file names its columns, saved statuses and sources in the reader's language, one row per recorded interval in plant time", () => {
    const file = productionExport(
        plant,
        "2026-11-10",
        [
            interval("2026-11-10T05:00:00Z", "2026-11-10T05:30:00Z", 0.5),
            interval("2026-11-10T05:30:00Z", "2026-11-10T06:00:00Z", null),
            interval(
                "2026-11-10T06:00:00Z",
                "2026-11-10T06:30:00Z",
                0.25,
                "settlement_injection",
                { quality: "outage" },
            ),
            interval(
                "2026-11-10T06:30:00Z",
                "2026-11-10T07:00:00Z",
                0.125,
                "realtime_generation",
            ),
        ],
        "actual-production",
    );
    expect(file.filename).toBe(
        "pyracast-dogu-array-2026-11-10-actual-production.xlsx",
    );
    expect(lines(file)).toEqual([
        ["Start", "End", "Actual (MWh)", "Status", "Source"],
        [
            "2026-11-10 08:00",
            "2026-11-10 08:30",
            0.5,
            "Normal",
            "Uploaded file",
        ],
        ["2026-11-10 09:00", "2026-11-10 09:30", 0.25, "Normal", "UEVM"],
        [
            "2026-11-10 09:30",
            "2026-11-10 10:00",
            0.125,
            "Normal",
            "Provisional",
        ],
    ]);
    const [header, , , last] = lines(file, "tr");
    expect(header).toEqual([
        "Başlangıç",
        "Bitiş",
        "Gerçekleşen (MWh)",
        "Durum",
        "Kaynak",
    ]);
    expect(last?.slice(3)).toEqual(["Normal", "Geçici"]);
});

test("entered values keep the source they were saved with", () => {
    const rows = ["operator", "meter", "UEVM"].map((source, hour) =>
        interval(
            `2026-11-10T0${hour + 5}:00:00Z`,
            `2026-11-10T0${hour + 6}:00:00Z`,
            1,
            "manual",
            { source },
        ),
    );
    const file = productionExport(plant, "2026-11-10", rows, "production");
    expect(
        lines(file)
            .slice(1)
            .map((row) => row[4]),
    ).toEqual(["Typed in", "Uploaded file", "UEVM"]);
});

test("an hour of half hours with different statuses is marked as mixed in both languages", () => {
    const row = interval("2026-11-10T05:00:00Z", "2026-11-10T06:00:00Z", 0.75);
    const file = productionExport(
        plant,
        "2026-11-10",
        [
            {
                ...row,
                observation: null,
                effective: {
                    energy_mwh: 0.75,
                    quality: "mixed",
                    source: "multiple_manual",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: true,
                },
            },
        ],
        "actual-production",
    );
    expect(lines(file)[1]?.slice(2)).toEqual([
        0.75,
        "Different statuses",
        "Typed in",
    ]);
    expect(lines(file, "tr")[1]?.slice(2)).toEqual([
        0.75,
        "Farklı durumlar",
        "Elle girilen",
    ]);
});

test("production keeps the stored precision and shows the plant's decimals", () => {
    const energies = [
        3.6470474999999998,
        0.0317925,
        0.0010045,
        0.0010044999999999998,
        0,
        -0,
        0.0001 + 0.0002,
    ];
    const rows = energies.map((energy, hour) =>
        interval(
            `2026-11-09T0${hour}:00:00Z`,
            `2026-11-09T0${hour + 1}:00:00Z`,
            energy,
        ),
    );
    const small = productionExport(roof, "2026-11-09", rows, "production");
    expect(lines(small)[0]?.[2]).toBe("Actual (kWh)");
    expect(lines(small, "tr")[0]?.[2]).toBe("Gerçekleşen (kWh)");
    expect(column(small, 2)).toEqual([
        3647.047, 31.793, 1.005, 1.004, 0, 0, 0.3,
    ]);
    expect(new Set(decimals(small, 2))).toEqual(new Set([0]));
    const large = productionExport(plant, "2026-11-09", rows, "production");
    expect(column(large, 2)).toEqual([
        3.647047, 0.031793, 0.001005, 0.001004, 0, 0, 0.0003,
    ]);
    expect(new Set(decimals(large, 2))).toEqual(new Set([3]));
});

test("a clock change keeps every interval in order and names the offset where the clock alone is unclear", () => {
    const day = (first: string, hours: number) =>
        column(
            productionExport(
                { ...plant, timezone: "Europe/Berlin" },
                "day",
                Array.from({ length: hours }, (_, hour) => {
                    const start = Date.parse(first) + hour * 3_600_000;
                    return interval(
                        new Date(start).toISOString(),
                        new Date(start + 3_600_000).toISOString(),
                        1,
                    );
                }),
                "production",
            ),
            0,
        );
    expect(day("2026-10-25T00:00:00Z", 3)).toEqual([
        "2026-10-25 02:00+02:00",
        "2026-10-25 02:00+01:00",
        "2026-10-25 03:00",
    ]);
    expect(day("2026-03-29T00:00:00Z", 2)).toEqual([
        "2026-03-29 01:00+01:00",
        "2026-03-29 03:00",
    ]);
});

test("the outage file names its columns, types, effects and states as the screen does", () => {
    const panels: Schemas["IncidentOutput"] = {
        ...outage,
        title: "Panels",
        notes: "",
        effect: "reduced_capacity",
        stations_out: [],
        available_dc_mw: 120.5,
    };
    const file = outagesExport(plant, [outage, panels], "outages");
    expect(file.filename).toBe("pyracast-dogu-array-outages.xlsx");
    expect(lines(file)).toEqual([
        [
            "Title",
            "Reason",
            "Status",
            "Start",
            "End",
            "Effect",
            "Stations out",
            "Panel capacity still in service (MWp)",
            "Grid limit (MW AC)",
            "Notes",
        ],
        [
            '=HYPERLINK("x"), "quoted"',
            "Inverter",
            "Ongoing",
            "2026-11-11 11:00",
            null,
            "Inverter stations out",
            "10, 12",
            null,
            null,
            "line one\nline two",
        ],
        [
            "Panels",
            "Inverter",
            "Ongoing",
            "2026-11-11 11:00",
            null,
            "Some panels out",
            null,
            120.5,
            null,
            "",
        ],
    ]);
    const [header, first] = lines(file, "tr");
    expect(header).toEqual([
        "Başlık",
        "Neden",
        "Durum",
        "Başlangıç",
        "Bitiş",
        "Etki",
        "Devre dışı istasyonlar",
        "Devrede kalan panel gücü (MWp)",
        "Şebeke sınırı (MW AC)",
        "Notlar",
    ]);
    expect(first?.slice(1, 3)).toEqual(["İnverter", "Devam ediyor"]);
    expect(first?.[5]).toBe("İnverter istasyonları devre dışı");
});

test("every plant file keeps its dates and kind when the plant name is long or has no ASCII letter", () => {
    const long = { ...plant, name: "Ç".repeat(200) };
    const names = [
        productionExport(long, "2026-11-10", [], "gerceklesen-uretim"),
        outagesExport(long, [], "kesintiler"),
        plantExport(
            long,
            { latitude: 0, longitude: 0 },
            null,
            { revision: 1, rows: [] },
            "teknik-bilgiler",
        ),
    ].map((file) => file.filename);
    expect(names.map((name) => name.length)).toEqual([155, 155, 155]);
    expect(names.map((name) => name.replace(/^pyracast-c+-/, ""))).toEqual([
        "2026-11-10-gerceklesen-uretim.xlsx",
        "kesintiler.xlsx",
        "teknik-bilgiler.xlsx",
    ]);
    expect(
        productionExport(
            { ...plant, name: "東京" },
            "2026-11-10",
            [],
            "actual-production",
        ).filename,
    ).toBe("pyracast-plant-2026-11-10-actual-production.xlsx");
});

const forecastRow = {
    start: "2026-11-12T08:00:00Z",
    end: "2026-11-12T09:00:00Z",
    mean_power_mw: 2,
    energy_mwh: 2,
    quality_flags: ["clipped", "estimated"],
    other_mean_power_mw: 0,
    other_energy_mwh: 0,
};

test("a quarter-hour retrospective forecast adds the average power and rounds half away from zero", () => {
    const quarter = {
        ...forecastRow,
        end: "2026-11-12T08:15:00Z",
        energy_mwh: 0.30875,
        mean_power_mw: 1.235,
    };
    const past = retrospectiveExport(
        plant,
        retrospectiveDate,
        [{ ...quarter, start: quarter.start }],
        "model-forecast",
        15,
    );
    expect(lines(past)).toEqual([
        ["Date", "Start", "End", "Model forecast (MWh)", "Average power (MW)"],
        ["2026-11-12", "11:00", "11:15", 0.309, 1.24],
    ]);
    expect(decimals(past, 3)).toEqual([3]);
    expect(decimals(past, 4)).toEqual([2]);
    const small = retrospectiveExport(
        roof,
        retrospectiveDate,
        [{ ...quarter, energy_mwh: 0.031125, mean_power_mw: 0.1245 }],
        "model-forecast",
        15,
    );
    expect(lines(small)).toEqual([
        ["Date", "Start", "End", "Model forecast (kWh)", "Average power (kW)"],
        ["2026-11-12", "11:00", "11:15", 31, 125],
    ]);
});

test("forecast file names keep the date and kind for the longest plant name and name a plant without ASCII letters", () => {
    const longest = "Güneş ".repeat(34).slice(0, 200);
    const file = (name: string) =>
        forecastExportFilename({ ...plant, name }, "2026-11-14", "generation");
    const generation = file(longest);
    expect(generation).toMatch(
        /^pyracast-w1-delta-p11-gunes-gunes-gunes-gunes-2026-11-14-generation\.xlsx$/,
    );
    expect(generation).toHaveLength(72);
    expect(file("東京")).toBe(
        "pyracast-w1-delta-p11-plant-2026-11-14-generation.xlsx",
    );
});

const HOUR = 3_600_000;

function dayOf(
    date: string,
    [first, last]: [string, string],
    timezone: string,
    { minutes = 60, sun }: { minutes?: number; sun?: [string, string] } = {},
) {
    const starts = Date.parse(first);
    const step = minutes * 60_000;
    return {
        date,
        timezone,
        result: {
            complete: true,
            energy_mwh: 0,
            resolution_minutes: minutes,
            daylight: sun && {
                status: "normal",
                windows: [{ start: sun[0], end: sun[1] }],
            },
            intervals: Array.from(
                { length: (Date.parse(last) - starts) / step },
                (_, index) => ({
                    start: new Date(starts + index * step).toISOString(),
                    end: new Date(starts + (index + 1) * step).toISOString(),
                    energy_mwh: 0.0004,
                }),
            ),
        },
    } as unknown as Forecast;
}

test("the file of all plants holds the hours in which one of them has sun, by the hour for a quarter-hour plant too", () => {
    const day: [string, string] = [
        "2026-11-11T21:00:00Z",
        "2026-11-12T21:00:00Z",
    ];
    const file = plantsForecastExport(
        plant,
        "2026-11-12",
        [
            {
                name: "Quarter",
                displayUnits: roof.displayUnits,
                measurementBasis: "net_export",
                hours: forecastHours(
                    dayOf("2026-11-12", day, plant.timezone, {
                        minutes: 15,
                        sun: ["2026-11-12T05:10:00Z", "2026-11-12T06:10:00Z"],
                    }),
                ),
            },
            {
                name: "Hourly",
                displayUnits: roof.displayUnits,
                measurementBasis: "net_export",
                hours: forecastHours(
                    dayOf("2026-11-12", day, plant.timezone, {
                        sun: ["2026-11-12T06:30:00Z", "2026-11-12T07:30:00Z"],
                    }),
                ),
            },
        ],
        "all-plants",
    );
    expect(file.filename).toBe("pyracast-w1-delta-2026-11-12-all-plants.xlsx");
    expect(lines(file, "tr")).toEqual([
        [
            "Tarih",
            "Başlangıç",
            "Bitiş",
            "Quarter (kWh)",
            "Hourly (kWh)",
            "Toplam (kWh)",
        ],
        ["2026-11-12", "08:00", "09:00", 2, 0, 2],
        ["2026-11-12", "09:00", "10:00", 2, 0, 2],
        ["2026-11-12", "10:00", "11:00", 2, 0, 2],
    ]);
});

test("the file of all plants has no first or last hour that is 0 at every plant, but keeps one that an outage brings to 0", () => {
    const hour = (index: number, energy: number | null, without = energy) => ({
        start: `2026-11-12T0${4 + index}:00:00Z`,
        end: `2026-11-12T0${5 + index}:00:00Z`,
        energy_mwh: energy,
        without_outage_mwh: without,
        sunlit: true,
    });
    const starts = (...plants: PlantHours["hours"][]) =>
        lines(
            plantsForecastExport(
                plant,
                "2026-11-12",
                plants.map((hours, index) => ({
                    name: `Plant ${index}`,
                    displayUnits: plant.displayUnits,
                    measurementBasis: "net_export" as const,
                    hours,
                })),
                "all-plants",
            ),
        )
            .slice(1)
            .map(([, start]) => String(start).slice(-5));
    const small = [0, 0.0004, 2, 0.0001, 0].map((energy, index) =>
        hour(index, energy),
    );
    expect(starts(small, small)).toEqual(["09:00"]);
    expect(starts(small, "no_forecast", "unreadable_forecast")).toEqual([
        "09:00",
    ]);
    const zero = [0, 1, 2, 3, 4].map((index) => hour(index, 0));
    expect(starts(small, zero.with(1, hour(1, 0, 1)))).toEqual([
        "08:00",
        "09:00",
    ]);
    expect(starts(small, zero.with(3, hour(3, null)))).toEqual([
        "09:00",
        "10:00",
    ]);
    expect(starts(zero, zero)).toHaveLength(5);
});

test("the hours of a stopped plant say what it would have made without the outage", () => {
    const day: [string, string] = [
        "2026-11-12T08:00:00Z",
        "2026-11-12T09:00:00Z",
    ];
    const forecast = dayOf("2026-11-12", day, plant.timezone, { minutes: 15 });
    const stopped = {
        ...forecast,
        outage_scenario: {
            result: {
                intervals: forecast.result!.intervals!.map((row) => ({
                    ...row,
                    energy_mwh: 0,
                })),
            },
        },
    } as unknown as Forecast;
    const [running] = forecastHours(forecast);
    expect(running).toMatchObject({
        energy_mwh: 0.0016,
        without_outage_mwh: 0.0016,
    });
    expect(forecastHours(stopped)).toEqual([{ ...running, energy_mwh: 0 }]);
});

for (const [date, day, hours] of [
    ["2026-03-29", ["2026-03-28T23:00:00Z", "2026-03-29T22:00:00Z"], 23],
    ["2026-10-25", ["2026-10-24T22:00:00Z", "2026-10-25T23:00:00Z"], 25],
] as const)
    test(`the file of all plants has ${hours} hours on the clock change of ${date}`, () => {
        const timezone = "Europe/Berlin";
        const forecast = forecastHours(dayOf(date, [...day], timezone));
        const file = plantsForecastExport(
            { ...plant, timezone },
            date,
            [0, 1].map((index) => ({
                name: `Plant ${index}`,
                displayUnits: plant.displayUnits,
                measurementBasis: "net_export" as const,
                hours: forecast,
            })),
            "all-plants",
        );
        expect(file.rows).toHaveLength(hours);
        expect(Date.parse(day[1]) - Date.parse(day[0])).toBe(hours * HOUR);
        const starts = file.rows.map(([, start]) => JSON.stringify(start));
        expect(new Set(starts).size).toBe(hours);
    });

test("the technical details file names the location and technical details as the screens do", () => {
    const file = plantExport(
        {
            ...plant,
            market_code: {
                code: "48W0000000001234",
                registered_name: "",
            },
        },
        { latitude: 36.9, longitude: 30.7 },
        {
            inverter_capacity_mw: 4,
            measurement_basis: "net_export",
            mounting_type: "fixed",
            forecast_reasons: [
                reasonFor("undeclared_array_direction", "2025-10-01"),
            ],
            production_start: "2025-10-01",
        },
        {
            revision: 1,
            rows: [
                {
                    ...defaultRowLayout,
                    entry: 1,
                    first_day: "2025-10-01",
                    state: "current",
                    dc_capacity_mw: 5,
                    export_limit_mw: 4,
                    inverter_station_count: null,
                },
            ],
        },
        "technical-details",
    );
    expect(file.filename).toBe("pyracast-dogu-array-technical-details.xlsx");
    expect(lines(file)).toEqual([
        ["Field", "Value"],
        ["Plant", "Doğu: array"],
        ["Latitude (°)", 36.9],
        ["Longitude (°)", 30.7],
        ["Time zone", "Türkiye time (UTC+3)"],
        ["Panel power (DC, MWp)", 5],
        ["Inverter capacity (MW AC)", 4],
        ["Grid export limit (MW)", 4],
        ["Meter point", "Energy delivered to the grid"],
        ["Mounting", "Fixed"],
        ["Production start date", "2025-10-01"],
        ["EIC code", "48W0000000001234"],
    ]);
    const trRows = lines(file, "tr");
    expect(trRows.map(([field]) => field)).toEqual([
        "Alan",
        "Santral",
        "Enlem (°)",
        "Boylam (°)",
        "Saat dilimi",
        "Panel gücü (DC, MWp)",
        "İnverter gücü (MW AC)",
        "Şebekeye veriş sınırı (MW)",
        "Ölçüm noktası",
        "Montaj",
        "Üretime başlama tarihi",
        "EIC kodu",
    ]);
    expect(trRows[4]).toEqual(["Saat dilimi", "Türkiye saati (UTC+3)"]);
    expect(trRows.slice(8, 10).map(([, value]) => value)).toEqual([
        "Şebekeye verilen enerji",
        "Sabit",
    ]);
});

test("a plant whose technical details are not saved yet leaves them empty", () => {
    const file = plantExport(
        plant,
        { latitude: 36.9, longitude: 30.7 },
        null,
        { revision: 1, rows: [] },
        "technical-details",
    );
    expect(
        lines(file)
            .slice(5)
            .map(([, value]) => value),
    ).toEqual(Array(7).fill(null));
});

test("an unlicensed plant's technical details are in kWp, kW AC and kW", () => {
    const details = plantExport(
        roof,
        { latitude: 36.9, longitude: 30.7 },
        {
            inverter_capacity_mw: 0.7,
            measurement_basis: "ac_generation",
            mounting_type: "fixed",
            forecast_reasons: [],
            production_start: "2025-10-01",
        },
        {
            revision: 1,
            rows: [
                {
                    ...defaultRowLayout,
                    entry: 1,
                    first_day: "2025-10-01",
                    state: "current",
                    dc_capacity_mw: 0.8,
                    export_limit_mw: 0.6,
                    inverter_capacity_mw: 0.7,
                    inverter_station_count: null,
                },
            ],
        },
        "technical-details",
    );
    expect(lines(details).slice(5, 9)).toEqual([
        ["Panel power (DC, kWp)", 800],
        ["Inverter capacity (kW AC)", 700],
        ["Grid export limit (kW)", 600],
        ["Meter point", "Inverter output"],
    ]);
});

test("About keeps polar-night zero, customer time zones and exact all-plants totals", () => {
    const polar = retrospectiveExport(
        plant,
        "2026-12-21",
        [],
        "model-forecast",
        60,
        {
            complete: true,
            dayTotalMwh: 0,
        },
    );
    expect(readable(polar, fileTexts("en")).facts?.rows.slice(0, 4)).toEqual([
        ["Plant", "Doğu: array"],
        ["Date", { kind: "day", day: "2026-12-21" }],
        ["Daily total (MWh)", { kind: "number", value: 0, decimals: 2 }],
        ["Time zone", "Türkiye time (UTC+3)"],
    ]);

    const berlinPlant = plantExport(
        { ...plant, timezone: "Europe/Berlin" },
        { latitude: 52.5, longitude: 13.4 },
        null,
        { revision: 1, rows: [] },
        "technical-details",
    );
    expect(lines(berlinPlant)[4]).toEqual(["Time zone", "UTC+1 / UTC+2"]);

    const hour = (energy: number | null, without = energy) => [
        {
            start: "2026-08-06T05:00:00Z",
            end: "2026-08-06T06:00:00Z",
            energy_mwh: energy,
            without_outage_mwh: without,
            sunlit: true,
        },
    ];
    const combined = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "Doğu",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: hour(10),
                dayTotalMwh: 10.005,
            },
            {
                name: "Çatı",
                displayUnits: unlicensed800KwUnits,
                measurementBasis: "net_export",
                hours: hour(0.123),
                dayTotalMwh: 0.123,
            },
        ],
        "all-plants",
    );
    expect(readable(combined, fileTexts("en")).facts?.rows.slice(3)).toEqual([
        ["Doğu (MWh)", { kind: "number", value: 10.01, decimals: 2 }],
        ["Çatı (MWh)", { kind: "number", value: 0.123, decimals: 3 }],
        [
            "All plants total (MWh)",
            { kind: "number", value: 10.128, decimals: 3 },
        ],
    ]);

    const edgeGap = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "Doğu",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: hour(null, 0),
                dayTotalMwh: null,
            },
            {
                name: "Kuzey",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: hour(2, 2),
                dayTotalMwh: 2,
            },
        ],
        "all-plants",
    );
    expect(edgeGap.rows).toHaveLength(1);
    expect(readable(edgeGap, fileTexts("en")).facts?.rows.slice(3)).toEqual([
        ["Kuzey (MWh)", { kind: "number", value: 2, decimals: 2 }],
    ]);
});

const singleHour = (energy: number | null, without = energy) => [
    {
        start: "2026-08-06T05:00:00Z",
        end: "2026-08-06T06:00:00Z",
        energy_mwh: energy,
        without_outage_mwh: without,
        sunlit: true,
    },
];

test("mixed measurement bases keep separate totals in EN and TR and never sum net_export with ac_generation", () => {
    const mixed = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "East",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: singleHour(6),
                dayTotalMwh: 6,
            },
            {
                name: "Roof",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "ac_generation",
                hours: singleHour(4),
                dayTotalMwh: 4,
            },
        ],
        "all-plants",
    );
    expect(lines(mixed, "en")).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof · Inverter output (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total (MWh)",
        ],
        ["2026-08-06", "08:00", "09:00", 6, 4, 6, 4],
    ]);
    expect(readable(mixed, fileTexts("en")).facts?.rows.slice(3)).toEqual([
        [
            "East · Energy delivered to the grid (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Roof · Inverter output (MWh)",
            { kind: "number", value: 4, decimals: 2 },
        ],
        [
            "Energy delivered to the grid · Total (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Inverter output · Total (MWh)",
            { kind: "number", value: 4, decimals: 2 },
        ],
    ]);
    expect(lines(mixed, "tr")).toEqual([
        [
            "Tarih",
            "Başlangıç",
            "Bitiş",
            "East · Şebekeye verilen enerji (MWh)",
            "Roof · İnverter çıkışındaki üretim (MWh)",
            "Şebekeye verilen enerji · Toplam (MWh)",
            "İnverter çıkışındaki üretim · Toplam (MWh)",
        ],
        ["2026-08-06", "08:00", "09:00", 6, 4, 6, 4],
    ]);
    expect(readable(mixed, fileTexts("tr")).facts?.rows.slice(3)).toEqual([
        [
            "East · Şebekeye verilen enerji (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Roof · İnverter çıkışındaki üretim (MWh)",
            { kind: "number", value: 4, decimals: 2 },
        ],
        [
            "Şebekeye verilen enerji · Toplam (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "İnverter çıkışındaki üretim · Toplam (MWh)",
            { kind: "number", value: 4, decimals: 2 },
        ],
    ]);
});

test("mixed measurement bases stay separate when one basis is zero", () => {
    const withZero = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "East",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: singleHour(6),
                dayTotalMwh: 6,
            },
            {
                name: "Roof",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "ac_generation",
                hours: singleHour(0),
                dayTotalMwh: 0,
            },
        ],
        "all-plants",
    );
    expect(lines(withZero, "en")).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof · Inverter output (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total (MWh)",
        ],
        ["2026-08-06", "08:00", "09:00", 6, 0, 6, 0],
    ]);
    expect(readable(withZero, fileTexts("en")).facts?.rows.slice(3)).toEqual([
        [
            "East · Energy delivered to the grid (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Roof · Inverter output (MWh)",
            { kind: "number", value: 0, decimals: 2 },
        ],
        [
            "Energy delivered to the grid · Total (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Inverter output · Total (MWh)",
            { kind: "number", value: 0, decimals: 2 },
        ],
    ]);
});

test("single-basis portfolios keep the single combined total column and About fact", () => {
    for (const basis of ["net_export", "ac_generation"] as const) {
        const single = plantsForecastExport(
            plant,
            "2026-08-06",
            [
                {
                    name: "East",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: basis,
                    hours: singleHour(6),
                    dayTotalMwh: 6,
                },
                {
                    name: "West",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: basis,
                    hours: singleHour(4),
                    dayTotalMwh: 4,
                },
            ],
            "all-plants",
        );
        expect(lines(single, "en")).toEqual([
            ["Date", "Start", "End", "East (MWh)", "West (MWh)", "Total (MWh)"],
            ["2026-08-06", "08:00", "09:00", 6, 4, 10],
        ]);
        expect(readable(single, fileTexts("en")).facts?.rows.slice(3)).toEqual([
            ["East (MWh)", { kind: "number", value: 6, decimals: 2 }],
            ["West (MWh)", { kind: "number", value: 4, decimals: 2 }],
            [
                "All plants total (MWh)",
                { kind: "number", value: 10, decimals: 2 },
            ],
        ]);
    }
});

test("in mixed-basis exports a suspended plant blanks only its own basis total and markers apply per basis", () => {
    const partialMixed = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "Depot · provisional forecast",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "ac_generation",
                hours: singleHour(3),
                dayTotalMwh: 3,
                provisional: true,
            },
            {
                name: "East",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: singleHour(6),
                dayTotalMwh: 6,
            },
            {
                name: "Roof · previous forecast",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "ac_generation",
                hours: singleHour(4),
                dayTotalMwh: 4,
                previous: true,
            },
            {
                name: "Suspended",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: "no_forecast",
                dayTotalMwh: null,
            },
        ],
        "all-plants",
    );
    expect(lines(partialMixed, "en")).toEqual([
        [
            "Date",
            "Start",
            "End",
            "Depot · provisional forecast · Inverter output (MWh)",
            "East · Energy delivered to the grid (MWh)",
            "Roof · previous forecast · Inverter output (MWh)",
            "Suspended · Energy delivered to the grid (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total · includes provisional and previous forecasts (MWh)",
        ],
        ["2026-08-06", "08:00", "09:00", 3, 6, 4, "No forecast", null, 7],
    ]);
    expect(
        readable(partialMixed, fileTexts("en")).facts?.rows.slice(3),
    ).toEqual([
        [
            "Depot · provisional forecast · Inverter output (MWh)",
            { kind: "number", value: 3, decimals: 2 },
        ],
        [
            "East · Energy delivered to the grid (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        [
            "Roof · previous forecast · Inverter output (MWh)",
            { kind: "number", value: 4, decimals: 2 },
        ],
        [
            "Inverter output · Total · includes provisional and previous forecasts (MWh)",
            { kind: "number", value: 7, decimals: 2 },
        ],
    ]);
});

test("unknown measurement bases are never summed with known bases or with each other", () => {
    const knownAndUnknown = plantsForecastExport(
        plant,
        "2026-08-06",
        [
            {
                name: "East",
                displayUnits: defaultDisplayUnits,
                measurementBasis: "net_export",
                hours: singleHour(6),
                dayTotalMwh: 6,
            },
            {
                name: "Unconfigured",
                displayUnits: defaultDisplayUnits,
                measurementBasis: null,
                hours: singleHour(4),
                dayTotalMwh: 4,
            },
        ],
        "all-plants",
    );
    expect(lines(knownAndUnknown, "en")).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Unconfigured (MWh)",
            "Total (MWh)",
        ],
        ["2026-08-06", "08:00", "09:00", 6, 4, null],
    ]);
    expect(
        readable(knownAndUnknown, fileTexts("en")).facts?.rows.slice(3),
    ).toEqual([
        [
            "East · Energy delivered to the grid (MWh)",
            { kind: "number", value: 6, decimals: 2 },
        ],
        ["Unconfigured (MWh)", { kind: "number", value: 4, decimals: 2 }],
    ]);

    for (const [firstBasis, secondBasis] of [
        [null, null],
        [null, undefined as unknown as null],
        [undefined as unknown as null, undefined as unknown as null],
    ] as const) {
        const allUnknown = plantsForecastExport(
            plant,
            "2026-08-06",
            [
                {
                    name: "East",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: firstBasis,
                    hours: singleHour(6),
                    dayTotalMwh: 6,
                },
                {
                    name: "Roof",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: secondBasis,
                    hours: singleHour(4),
                    dayTotalMwh: 4,
                },
            ],
            "all-plants",
        );
        expect(lines(allUnknown, "en")).toEqual([
            ["Date", "Start", "End", "East (MWh)", "Roof (MWh)", "Total (MWh)"],
            ["2026-08-06", "08:00", "09:00", 6, 4, null],
        ]);
        expect(
            readable(allUnknown, fileTexts("en")).facts?.rows.slice(3),
        ).toEqual([
            ["East (MWh)", { kind: "number", value: 6, decimals: 2 }],
            ["Roof (MWh)", { kind: "number", value: 4, decimals: 2 }],
        ]);
    }
});

test("both forecast downloads name unsafe and equal names apart in the file name", async () => {
    const vectors: string[][] = JSON.parse(
        await readFile(
            "../tests/fixtures/report_identity_vectors.json",
            "utf8",
        ),
    );
    for (const [index, vector] of vectors.entries()) {
        const key = index + 1;
        const ref = {
            ...plant,
            tenantId: key,
            workspaceName: vector[0]!,
            regionId: key + 20,
            name: vector[1]!,
        };
        const stem = `pyracast-w${key}-${vector[2]}-p${key + 20}-${vector[3]}`;
        expect(forecastExportFilename(ref, methodDate, "generation")).toBe(
            `${stem}-${methodDate}-generation.xlsx`,
        );
        expect(
            retrospectiveExport(
                ref,
                retrospectiveDate,
                retrospectiveForecast(retrospectiveDate, 60).retrospective
                    .intervals,
                "model-forecast",
            ).filename,
        ).toBe(`${stem}-${retrospectiveDate}-model-forecast.xlsx`);
    }
});

test("workbook styles conformance orders font parts in linear time", () => {
    const transform = conformance.files.transform["xl/styles.xml"].transform;
    const input =
        '<styleSheet><fonts><font><family val="2"/><name val="A/B"/><color theme="1"/><sz val="11"/><b/><foo>skip</foo><></></font></fonts><cellXfs count="1"></cellXfs></styleSheet>';
    const output = transform(input);
    expect(output).toContain(
        '<font><b/><sz val="11"/><name val="A/B"/><family val="2"/></font>',
    );
    expect(output).not.toContain('theme="1"');

    const adversarial = `<styleSheet><fonts><font>${"<".repeat(100_000)}</font></fonts><cellXfs></cellXfs></styleSheet>`;
    const started = performance.now();
    expect(transform(adversarial)).toContain("<font></font>");
    expect(performance.now() - started).toBeLessThan(2000);
});
