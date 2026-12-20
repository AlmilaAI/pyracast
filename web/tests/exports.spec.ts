import { reasonFor } from "./support/workspace";
import { expect, test } from "@playwright/test";
import { readFile } from "node:fs/promises";
import Papa from "papaparse";
import {
    csvDocument,
    csvFilename,
    plantFilename,
    readable,
    type CsvExport,
} from "../src/lib/csv";
import {
    forecastExport,
    type ForecastRow,
    outagesExport,
    plantExport,
    productionExport,
    retrospectiveExport,
} from "../src/lib/exports";
import type { Language } from "../src/i18n/language";
import { fileTexts } from "./support/production-csv";
import { test as browserTest } from "./support/test";
import {
    defaultDisplayUnits,
    defaultRowLayout,
    unlicensed800KwUnits,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import {
    methodDate,
    mockPublishedForecast,
    mockRetrospectiveForecast,
    plantPath,
    retrospectiveDate,
} from "./support/forecast-series";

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

for (const language of ["en", "tr"] as const) {
    browserTest(
        `the past estimate CSV has a distinct name and column in ${language}`,
        async ({ page }) => {
            const tr = language === "tr";
            await mockRetrospectiveForecast(page, language, "viewer", [
                10,
                null,
                12,
            ]);
            await page.goto(`${plantPath}/forecast/?date=${retrospectiveDate}`);
            const button = page.getByRole("button", {
                name: tr ? "CSV indir" : "Download CSV",
                exact: true,
            });
            const empty = page.getByText(
                tr
                    ? "Bu gün için tahmin verisi yok."
                    : "No forecast data for this day.",
                { exact: true },
            );
            const hourly = page.getByRole("table", {
                name: tr ? "Saatlik değerler" : "Hourly values",
            });
            await expect(hourly.or(empty)).toBeVisible();
            expect(
                await button.count(),
                "The loaded past day must offer the estimate CSV",
            ).toBe(1);
            await page
                .getByRole("checkbox", {
                    name: tr ? "Tüm günü göster" : "Show full day",
                })
                .check();
            await expect(hourly.getByRole("row")).toHaveCount(6);
            const [file] = await Promise.all([
                page.waitForEvent("download"),
                button.click(),
            ]);
            const rows = Papa.parse<string[]>(
                await readFile(await file.path(), "utf8"),
                { skipEmptyLines: true },
            ).data;
            expect(rows[0]).toEqual(
                tr
                    ? [
                          "Çalışma alanı",
                          "Santral",
                          "Başlangıç",
                          "Bitiş",
                          "Model tahmini (MWh)",
                          "Ortalama güç (MW)",
                          "Panel kurulu gücü (MWp)",
                          "Güç sınırı (MW)",
                          "Sınır kaynağı",
                          "Ölçüm noktası",
                          "Geçmiş başlangıcı",
                          "Geçmiş sonu",
                          "Ölçümlü geçmiş günü",
                          "Ayarlar varsayıldı",
                      ]
                    : [
                          "Workspace",
                          "Plant",
                          "Start",
                          "End",
                          "Model forecast (MWh)",
                          "Average power (MW)",
                          "Panel capacity (MWp)",
                          "Power limit (MW)",
                          "Limit basis",
                          "Meter point",
                          "History from",
                          "History through",
                          "Measured history days",
                          "Settings assumed",
                      ],
            );
            expect(rows).toHaveLength(4);
            expect(rows[1]!.slice(4)).toEqual([
                "10",
                "10",
                ...Array(8).fill(""),
            ]);
            expect(rows[2]!.slice(4)).toEqual(Array(10).fill(""));
            expect(file.suggestedFilename()).toBe(
                `pyracast-w1-sunfield-energy-p11-east-array-${retrospectiveDate}-${tr ? "model-tahmini" : "model-forecast"}.csv`,
            );
        },
    );
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    browserTest(
        `the published forecast download is named for its update time in ${language}`,
        async ({ page }) => {
            await mockPublishedForecast(page, language);
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            const downloaded = page.waitForEvent("download");
            await page
                .getByRole("button", {
                    name: tr ? "CSV indir" : "Download CSV",
                    exact: true,
                })
                .click();
            const file = await downloaded;
            const rows = Papa.parse<string[]>(
                await readFile(await file.path(), "utf8"),
                { skipEmptyLines: true },
            ).data;
            expect(rows).toEqual([
                tr
                    ? [
                          "Çalışma alanı",
                          "Santral",
                          "Başlangıç",
                          "Bitiş",
                          "Tahmin (MWh)",
                          "Ortalama güç (MW)",
                          "Panel kurulu gücü (MWp)",
                          "Güç sınırı (MW)",
                          "Sınır kaynağı",
                          "Ölçüm noktası",
                          "Geçmiş başlangıcı",
                          "Geçmiş sonu",
                          "Ölçümlü geçmiş günü",
                      ]
                    : [
                          "Workspace",
                          "Plant",
                          "Start",
                          "End",
                          "Forecast (MWh)",
                          "Average power (MW)",
                          "Panel capacity (MWp)",
                          "Power limit (MW)",
                          "Limit basis",
                          "Meter point",
                          "History from",
                          "History through",
                          "Measured history days",
                      ],
                [
                    "Sunfield Energy (#1)",
                    "East array (#11)",
                    "2026-11-11T09:00:00+03:00",
                    "2026-11-11T10:00:00+03:00",
                    "12",
                    "12",
                    ...Array(7).fill(""),
                ],
            ]);
            expect(file.suggestedFilename()).toBe(
                `pyracast-w1-sunfield-energy-p11-east-array-2026-11-11-20261110T0900-${tr ? "uretim" : "generation"}.csv`,
            );
        },
    );
}

function written(file: CsvExport, language: Language = "en") {
    const { header, rows } = readable(file, fileTexts(language));
    return csvDocument(header, rows);
}

function lines(file: CsvExport, language: Language = "en") {
    return written(file, language)
        .replace(/^\uFEFF/, "")
        .split("\r\n");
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
    expected_return_on: null,
    effect: "stations_out",
    stations_out: [10, 12],
    available_dc_mw: null,
    declared_configuration_id: 31,
    status: "active",
    created_at: "2026-11-11T12:00:00Z",
    updated_at: "2026-11-11T12:00:00Z",
};

test("every export names the plant safely in its file name", () => {
    expect(csvFilename("production", plant.name, "2026-11-10")).toBe(
        "production-Doğu- array-2026-11-10.csv",
    );
    expect(csvFilename("outages", ' ..con<>|?*"/\\ ')).toBe("outages-con.csv");
});

test("a long run of spaces, dots and hyphens is trimmed only at the name edges", () => {
    const run = " .-\t".repeat(12_500);
    expect(csvFilename("outages", `${run}plant${run}`, run)).toBe(
        "outages-plant.csv",
    );
    expect(csvFilename("outages", `${run}plant${run}x`)).toBe(
        `outages-plant${" .--".repeat(12_500)}x`.slice(0, 150) + ".csv",
    );
});

test("a plant file name shortens the plant and keeps every date and the kind", () => {
    const dates = Array.from({ length: 10 }, (_, day) => `2026-11-1${day}`);
    const name = plantFilename("Alpha ".repeat(40), "generation", ...dates);
    expect(name).toHaveLength(154);
    expect(name).toBe(
        `pyracast-alpha-alpha-alpha-al-${dates.join("-")}-generation.csv`,
    );
});

test("a plant file name whose dates and kind leave no room for the plant is refused", () => {
    const dates = Array.from({ length: 13 }, (_, day) => `2026-11-${day + 10}`);
    expect(() => plantFilename("Alpha", "generation", ...dates)).toThrow(
        "The file kind and dates leave no room for the plant.",
    );
});

test("cells quote text, double quotes and never start a spreadsheet formula", () => {
    const [header, row] = csvDocument(
        ["a", "b", "c", "d", "e", "f", "g"],
        [["=1+1", "\u200b@x", "\t-cmd", "-2.5", "a,b", 'say "hi"', null]],
    )
        .replace(/^\uFEFF/, "")
        .split("\r\n");
    expect(header).toBe('"a","b","c","d","e","f","g"');
    expect(row).toBe(
        `"'=1+1","'\u200b@x","'\t-cmd","-2.5","a,b","say ""hi""",`,
    );
});

test("a long run of leading invisible characters still ends in the formula check", () => {
    const padding = " \t\u200B".repeat(50_000);
    const lines = csvDocument(
        ["a"],
        [[`${padding}=1+1`], [`${padding}text`], [padding]],
    )
        .replace(/^\uFEFF/, "")
        .split("\r\n");
    expect(lines.slice(1, 4)).toEqual([
        `"'${padding}=1+1"`,
        `"${padding}text"`,
        `"${padding}"`,
    ]);
});

test("only a formula character after invisible ones is neutralised", () => {
    const lines = csvDocument(["a"], [[" \u00ad+x"], ["x=1"], ["\u00a0@"]])
        .replace(/^\ufeff/, "")
        .split("\r\n");
    expect(lines.slice(1, 4)).toEqual([`"' \u00ad+x"`, '"x=1"', `"'\u00a0@"`]);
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
        "pyracast-dogu-array-2026-11-10-actual-production.csv",
    );
    expect(lines(file)).toEqual([
        '"Start","End","Actual (MWh)","Status","Source"',
        '"2026-11-10T08:00:00+03:00","2026-11-10T08:30:00+03:00",0.5,"Normal","meter"',
        '"2026-11-10T09:00:00+03:00","2026-11-10T09:30:00+03:00",0.25,"Normal","UEVM"',
        '"2026-11-10T09:30:00+03:00","2026-11-10T10:00:00+03:00",0.125,"Normal","Real-time"',
        "",
    ]);
    expect(lines(file, "tr")).toEqual([
        '"Başlangıç","Bitiş","Gerçekleşen (MWh)","Durum","Kaynak"',
        '"2026-11-10T08:00:00+03:00","2026-11-10T08:30:00+03:00",0.5,"Normal","meter"',
        '"2026-11-10T09:00:00+03:00","2026-11-10T09:30:00+03:00",0.25,"Normal","UEVM"',
        '"2026-11-10T09:30:00+03:00","2026-11-10T10:00:00+03:00",0.125,"Normal","Gerçek zamanlı"',
        "",
    ]);
    expect(written(file).startsWith("\uFEFF")).toBe(true);
});

test("a row saved as normal reads Normal while a recorded outage covers it, entered or from the provider", () => {
    const file = productionExport(
        plant,
        "2026-11-10",
        [
            interval(
                "2026-11-10T05:00:00Z",
                "2026-11-10T06:00:00Z",
                1,
                "manual",
                {
                    quality: "outage",
                },
            ),
            interval(
                "2026-11-10T06:00:00Z",
                "2026-11-10T07:00:00Z",
                2,
                "settlement_injection",
                { quality: "outage" },
            ),
        ],
        "actual-production",
    );
    expect(lines(file).slice(1, 3)).toEqual([
        '"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",1,"Normal","meter"',
        '"2026-11-10T09:00:00+03:00","2026-11-10T10:00:00+03:00",2,"Normal","UEVM"',
    ]);
    expect(lines(file, "tr").slice(1, 3)).toEqual([
        '"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",1,"Normal","meter"',
        '"2026-11-10T09:00:00+03:00","2026-11-10T10:00:00+03:00",2,"Normal","UEVM"',
    ]);
});

for (const [language, curtailed] of [
    ["en", "Production curtailed"],
    ["tr", "Üretim kısıldı"],
] as const)
    test(`a downloaded production file in ${language} keeps local boundaries when a value and a status are corrected`, () => {
        const file = productionExport(
            plant,
            "2026-11-10",
            [
                interval("2026-11-10T05:00:00Z", "2026-11-10T05:30:00Z", 0.5),
                interval(
                    "2026-11-10T05:30:00Z",
                    "2026-11-10T06:00:00Z",
                    0.25,
                    "settlement_injection",
                    { quality: "outage" },
                ),
            ],
            "actual-production",
        );
        const [header, first, second] = written(file, language).split("\r\n");
        const corrected = [
            header,
            first,
            second!
                .replace(",0.25,", ",0.375,")
                .replace('"Normal"', `"${curtailed}"`),
        ].join("\r\n");
        expect(Papa.parse<string[]>(corrected).data.slice(1, 3)).toEqual([
            [
                "2026-11-10T08:00:00+03:00",
                "2026-11-10T08:30:00+03:00",
                "0.5",
                "Normal",
                "meter",
            ],
            [
                "2026-11-10T08:30:00+03:00",
                "2026-11-10T09:00:00+03:00",
                "0.375",
                curtailed,
                "UEVM",
            ],
        ]);
    });

test("a saved source that starts like a formula is guarded in the downloaded file in either language", () => {
    const sources = [
        "+meter",
        "=meter",
        "-meter",
        "@meter",
        `+${"m".repeat(199)}`,
        "'+meter",
    ];
    const file = productionExport(
        plant,
        "2026-11-10",
        sources.map((source, hour) =>
            interval(
                `2026-11-10T0${hour}:00:00Z`,
                `2026-11-10T0${hour + 1}:00:00Z`,
                1,
                "manual",
                { source },
            ),
        ),
        "actual-production",
    );
    for (const language of ["en", "tr"] as const) {
        const rows = lines(file, language);
        expect(rows[1]).toBe(
            `"2026-11-10T03:00:00+03:00","2026-11-10T04:00:00+03:00",1,"Normal","'+meter"`,
        );
        expect(rows[6]).toBe(
            `"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",1,"Normal","''+meter"`,
        );
        expect(
            Papa.parse<string[]>(written(file, language), {
                skipEmptyLines: true,
            })
                .data.slice(1)
                .map((row) => row.at(-1)),
        ).toEqual(sources.map((value) => "'" + value));
    }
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
    expect(lines(file)[1]).toBe(
        '"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",0.75,"Different statuses","Entered"',
    );
    expect(lines(file, "tr")[1]).toBe(
        '"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",0.75,"Farklı durumlar","Girilen"',
    );
});

test("an empty list gives the header and no fabricated row", () => {
    for (const file of [
        productionExport(plant, "2026-11-10", [], "actual-production"),
        outagesExport(plant, [], "outages"),
    ])
        expect(lines(file)).toHaveLength(2);
});

test("the outage file names its columns, types, effects and states as the screen does and keeps typed text inert", () => {
    const panels: Schemas["IncidentOutput"] = {
        ...outage,
        title: "Panels",
        notes: "",
        effect: "reduced_capacity",
        stations_out: [],
        available_dc_mw: 120.5,
    };
    const file = outagesExport(plant, [outage, panels], "outages");
    expect(file.filename).toBe("pyracast-dogu-array-outages.csv");
    expect(lines(file).slice(0, 3)).toEqual([
        '"Plant","Title","Type","Status","Start","End","Effect","Stations out","Panel capacity still in service (MWp)","Notes"',
        `"Doğu: array","'=HYPERLINK(""x""), ""quoted""","Inverter","Ongoing","2026-11-11T11:00:00+03:00",,"Inverter stations out","10 12",,"line one\nline two"`,
        `"Doğu: array","Panels","Inverter","Ongoing","2026-11-11T11:00:00+03:00",,"Less panel capacity in service",,120.5,""`,
    ]);
    expect(lines(file, "tr").slice(0, 3)).toEqual([
        '"Santral","Başlık","Tür","Durum","Başlangıç","Bitiş","Etki","Devre dışı istasyonlar","Devrede kalan panel gücü (MWp)","Notlar"',
        `"Doğu: array","'=HYPERLINK(""x""), ""quoted""","İnverter","Devam ediyor","2026-11-11T11:00:00+03:00",,"İnverter istasyonları devre dışı","10 12",,"line one\nline two"`,
        `"Doğu: array","Panels","İnverter","Devam ediyor","2026-11-11T11:00:00+03:00",,"Devrede daha az panel gücü",,120.5,""`,
    ]);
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
    expect(names.map((name) => name.length)).toEqual([154, 154, 154]);
    expect(names.map((name) => name.replace(/^pyracast-c+-/, ""))).toEqual([
        "2026-11-10-gerceklesen-uretim.csv",
        "kesintiler.csv",
        "teknik-bilgiler.csv",
    ]);
    expect(
        productionExport(
            { ...plant, name: "東京" },
            "2026-11-10",
            [],
            "actual-production",
        ).filename,
    ).toBe("pyracast-plant-2026-11-10-actual-production.csv");
});

const forecastRow = {
    start: "2026-11-12T08:00:00Z",
    end: "2026-11-12T09:00:00Z",
    mean_power_mw: 2,
    energy_mwh: 2,
    quality_flags: ["clipped", "estimated"],
    affected_mean_power_mw: 0,
    affected_energy_mwh: 0,
    affected_quality_flags: [],
};

test("the generation file names its columns as the values table does, without quality flags", () => {
    const forecast = { date: "2026-11-12" };
    const file = forecastExport(plant, forecast, [forecastRow], {
        scenario: null,
        file: "generation",
    });
    expect(file.filename).toBe(
        "pyracast-w1-delta-p11-dogu-array-2026-11-12-generation.csv",
    );
    expect
        .soft(lines(file).slice(0, 2))
        .toEqual([
            '"Workspace","Plant","Start","End","Forecast (MWh)","Average power (MW)","Panel capacity (MWp)","Power limit (MW)","Limit basis","Meter point","History from","History through","Measured history days"',
            '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,2,,,,,,,',
        ]);
    const turkish = forecastExport(plant, forecast, [forecastRow], {
        scenario: null,
        file: "uretim",
    });
    expect(turkish.filename).toBe(
        "pyracast-w1-delta-p11-dogu-array-2026-11-12-uretim.csv",
    );
    expect(lines(turkish, "tr").slice(0, 2)).toEqual([
        '"Çalışma alanı","Santral","Başlangıç","Bitiş","Tahmin (MWh)","Ortalama güç (MW)","Panel kurulu gücü (MWp)","Güç sınırı (MW)","Sınır kaynağı","Ölçüm noktası","Geçmiş başlangıcı","Geçmiş sonu","Ölçümlü geçmiş günü"',
        '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,2,,,,,,,',
    ]);
});

function forecastLines(
    language: Language,
    forecast: { date: string },
    rows: readonly ForecastRow[],
    scenario: "estimated" | "unknown_impact",
) {
    const file = forecastExport(plant, forecast, rows, {
        scenario,
        file: language === "en" ? "generation" : "uretim",
    });
    return lines(file, language);
}

test("the generation file with an outage of unknown effect holds both figures with and without it", () => {
    const outageFile = (language: Language) =>
        forecastLines(
            language,
            { date: "2026-11-12" },
            [forecastRow],
            "unknown_impact",
        ).slice(0, 2);
    expect
        .soft(outageFile("en"))
        .toEqual([
            '"Workspace","Plant","Start","End","Without outage (MWh)","With outage (MWh)","Average power without outage (MW)","Average power with outage (MW)","Panel capacity (MWp)","Power limit (MW)","Limit basis","Meter point","History from","History through","Measured history days"',
            '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,0,2,0,,,,,,,',
        ]);
    expect(outageFile("tr")).toEqual([
        '"Çalışma alanı","Santral","Başlangıç","Bitiş","Kesinti olmadan (MWh)","Kesinti dahil (MWh)","Kesinti olmadan ortalama güç (MW)","Kesinti dahil ortalama güç (MW)","Panel kurulu gücü (MWp)","Güç sınırı (MW)","Sınır kaynağı","Ölçüm noktası","Geçmiş başlangıcı","Geçmiş sonu","Ölçümlü geçmiş günü"',
        '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,0,2,0,,,,,,,',
    ]);
});

test("the generation file with a declared full outage names the full outage in its columns", () => {
    const outageFile = (language: Language) =>
        forecastLines(
            language,
            { date: "2026-11-12" },
            [forecastRow],
            "estimated",
        ).slice(0, 2);
    expect
        .soft(outageFile("en"))
        .toEqual([
            '"Workspace","Plant","Start","End","Without full outage (MWh)","With full outage (MWh)","Average power without full outage (MW)","Average power with full outage (MW)","Panel capacity (MWp)","Power limit (MW)","Limit basis","Meter point","History from","History through","Measured history days"',
            '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,0,2,0,,,,,,,',
        ]);
    expect(outageFile("tr")).toEqual([
        '"Çalışma alanı","Santral","Başlangıç","Bitiş","Tam kesinti olmadan (MWh)","Tam kesinti dahil (MWh)","Tam kesinti olmadan ortalama güç (MW)","Tam kesinti dahil ortalama güç (MW)","Panel kurulu gücü (MWp)","Güç sınırı (MW)","Sınır kaynağı","Ölçüm noktası","Geçmiş başlangıcı","Geçmiş sonu","Ölçümlü geçmiş günü"',
        '"Delta (#1)","Doğu: array (#11)","2026-11-12T11:00:00+03:00","2026-11-12T12:00:00+03:00",2,0,2,0,,,,,,,',
    ]);
});

test("forecast file names keep the date and kind for the longest plant name and name a plant without ASCII letters", () => {
    const longest = "Güneş ".repeat(34).slice(0, 200);
    const file = (name: string) =>
        forecastExport({ ...plant, name }, { date: "2026-11-14" }, [], {
            scenario: null,
            file: "generation",
        }).filename;
    const generation = file(longest);
    expect(generation).toMatch(
        /^pyracast-w1-delta-p11-gunes-gunes-gunes-gunes-2026-11-14-generation\.csv$/,
    );
    expect(generation).toHaveLength(71);
    expect(file("東京")).toBe(
        "pyracast-w1-delta-p11-plant-2026-11-14-generation.csv",
    );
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
    expect(file.filename).toBe("pyracast-dogu-array-technical-details.csv");
    expect(lines(file).slice(0, 2)).toEqual([
        '"Plant","Latitude (°)","Longitude (°)","Time zone","Panel capacity (MWp)","Inverter capacity (MW AC)","Grid export limit (MW)","Meter point","Mounting","Production start date","EIC code"',
        '"Doğu: array",36.9,30.7,"Europe/Istanbul",5,4,4,"Energy delivered to the grid","Fixed","2025-10-01","48W0000000001234"',
    ]);
    expect(lines(file, "tr").slice(0, 2)).toEqual([
        '"Santral","Enlem (°)","Boylam (°)","Saat dilimi","Panel kurulu gücü (MWp)","İnverter gücü (MW AC)","Şebekeye veriş sınırı (MW)","Ölçüm noktası","Montaj","Üretime başlama tarihi","EIC kodu"',
        '"Doğu: array",36.9,30.7,"Europe/Istanbul",5,4,4,"Şebekeye verilen enerji","Sabit","2025-10-01","48W0000000001234"',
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
    expect(lines(file)[1]).toBe(
        '"Doğu: array",36.9,30.7,"Europe/Istanbul",,,,,,,',
    );
});

test("an unlicensed plant exports scaled kWh, kW, kWp and kW AC headers and values", () => {
    const roof = {
        ...plant,
        displayUnits: unlicensed800KwUnits,
    };
    const prod = productionExport(
        roof,
        "2026-11-10",
        [interval("2026-11-10T05:00:00Z", "2026-11-10T06:00:00Z", 0.456)],
        "actual-production",
    );
    expect(lines(prod).slice(0, 2)).toEqual([
        '"Start","End","Actual (kWh)","Status","Source"',
        '"2026-11-10T08:00:00+03:00","2026-11-10T09:00:00+03:00",456,"Normal","meter"',
    ]);
    expect(lines(prod, "tr")[0]).toBe(
        '"Başlangıç","Bitiş","Gerçekleşen (kWh)","Durum","Kaynak"',
    );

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
    expect(lines(details).slice(0, 2)).toEqual([
        '"Plant","Latitude (°)","Longitude (°)","Time zone","Panel capacity (kWp)","Inverter capacity (kW AC)","Grid export limit (kW)","Meter point","Mounting","Production start date","EIC code"',
        '"Doğu: array",36.9,30.7,"Europe/Istanbul",800,700,600,"Inverter output","Fixed","2025-10-01",',
    ]);
});

test("both forecast downloads distinguish equal and unsafe names across languages", async () => {
    const vectors: string[][] = JSON.parse(
        await readFile(
            "../tests/fixtures/report_identity_vectors.json",
            "utf8",
        ),
    );
    const { retrospectiveExport } = await import("../src/lib/exports");
    const { retrospectiveForecast } = await import("./support/forecast-series");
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
        const forecast_basis = {
            panel_capacity_mwp: 90,
            limit_mw: 70,
            limit_kind: "export_limit" as const,
            measurement_basis: "net_export" as const,
            history_from: "2025-01-01",
            history_through: "2026-10-31",
            meter_days: 28,
            simulated: false,
            configuration_assumed: null,
        };
        const live = forecastExport(
            ref,
            { date: methodDate, forecast_basis },
            [forecastRow],
            { file: "generation", scenario: null },
        );
        expect(live.filename).toBe(`${stem}-${methodDate}-generation.csv`);
        const past = retrospectiveExport(
            ref,
            retrospectiveDate,
            retrospectiveForecast(retrospectiveDate, 60).retrospective
                .intervals,
            "model-forecast",
            { ...forecast_basis, simulated: true, configuration_assumed: true },
        );
        expect(past.filename).toBe(
            `${stem}-${retrospectiveDate}-model-forecast.csv`,
        );
        for (const file of [live, past]) {
            for (const language of ["en", "tr"] as const) {
                const csv = written(file, language);
                expect(csv.startsWith("\ufeff")).toBe(true);
                const [head, values] = Papa.parse<string[]>(csv).data;
                expect(head).toContain(
                    language === "tr" ? "Çalışma alanı" : "Workspace",
                );
                expect(head).toContain(
                    language === "tr" ? "Güç sınırı (MW)" : "Power limit (MW)",
                );
                expect(values).toEqual(
                    expect.arrayContaining([
                        "90",
                        "70",
                        "28",
                        "2025-01-01",
                        "2026-10-31",
                    ]),
                );
                if (ref.workspaceName === "=1+1")
                    expect(values).toContain(`'=1+1 (#${key})`);
                if (ref.name === "Ova🌞GES")
                    expect(values).toContain(`Ova🌞GES (#${ref.regionId})`);
            }
        }
    }
});

test("a small forecast uses local fallback names and scales its limit and panels", () => {
    const file = forecastExport(
        {
            ...plant,
            workspaceName: "\u202e",
            name: "\u0001",
            displayUnits: unlicensed800KwUnits,
        },
        {
            date: methodDate,
            forecast_basis: {
                panel_capacity_mwp: 0.8,
                limit_mw: 0.6,
                limit_kind: "inverter_capacity",
                measurement_basis: "ac_generation",
                history_from: null,
                history_through: null,
                meter_days: null,
                simulated: false,
                configuration_assumed: null,
            },
        },
        [forecastRow],
        { scenario: null, file: "uretim" },
    );
    const [header, row] = Papa.parse<string[]>(written(file, "tr")).data;
    expect(header).toContain("Güç sınırı (kW)");
    expect(row?.slice(0, 2)).toEqual(["Çalışma alanı (#1)", "Santral (#11)"]);
    expect(row?.slice(-7)).toEqual([
        "800",
        "600",
        "İnverter gücü",
        "İnverter çıkışındaki üretim",
        "",
        "",
        "",
    ]);
});

test("forecast CSV labels keep words separate across whitespace controls", () => {
    const file = forecastExport(
        { ...plant, workspaceName: "West\tPark", name: "North\nplant" },
        { date: methodDate },
        [forecastRow],
        { file: "generation", scenario: null },
    );
    expect(file.filename).toContain("w1-west-park-p11-north-plant");
    const [, row] = Papa.parse<string[]>(written(file, "en")).data;
    expect(row?.slice(0, 2)).toEqual(["West Park (#1)", "North plant (#11)"]);
});

test("CSVs write unquoted shortest decimal energy at storage scale for production and display scale for forecasts", () => {
    const small5KwUnits = {
        ...unlicensed800KwUnits,
        summary_step: 0.01,
        hourly_step: 0.01,
        summary_decimals: 2,
        hourly_decimals: 2,
    };
    const makeInterval = (
        hour: number,
        energy: number,
    ): Schemas["ProductionIntervalOutput"] => ({
        starts_at: `2026-11-09T${String(hour).padStart(2, "0")}:00:00Z`,
        ends_at: `2026-11-09T${String(hour + 1).padStart(2, "0")}:00:00Z`,
        effective: {
            energy_mwh: energy,
            quality: "valid",
            source: "manual",
            source_kind: "manual",
            provisional: false,
            aggregated: false,
        },
        observation: {
            id: hour,
            configuration_id: 1,
            measurement_basis: "net_export",
            starts_at: `2026-11-09T${String(hour).padStart(2, "0")}:00:00Z`,
            ends_at: `2026-11-09T${String(hour + 1).padStart(2, "0")}:00:00Z`,
            energy_mwh: energy,
            quality: "valid",
            source: "manual",
            created_at: "2026-11-09T12:00:00Z",
            supersedes_id: null,
            is_reverted: false,
        },
        provider_originals: [],
        other_basis_observations: [],
        revision_id: hour,
        can_edit: true,
        can_revert: false,
        can_propose: false,
        can_propose_revert: false,
        edit_unavailable_reason: null,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective: null,
    });
    const energyCells = (csv: string, column: number) =>
        Papa.parse<string[]>(csv, { skipEmptyLines: true })
            .data.slice(1)
            .map((row) => row[column]!);

    const kwhProduction = written(
        productionExport(
            { ...plant, displayUnits: unlicensed800KwUnits },
            "2026-11-09",
            [
                makeInterval(8, 3.6470474999999998),
                makeInterval(9, 0.0317925),
                makeInterval(10, 0.123456),
                makeInterval(11, 0.0010045),
                makeInterval(12, 0.0010044999999999998),
                makeInterval(13, 0.632),
                makeInterval(14, 0.6325),
                makeInterval(15, 0),
                makeInterval(16, -0),
                makeInterval(17, 0.0001 + 0.0002),
                makeInterval(18, 1),
            ],
            "production",
        ),
        "tr",
    );
    const kwhCells = energyCells(kwhProduction, 2);
    expect(kwhCells).toEqual([
        "3647.047",
        "31.793",
        "123.456",
        "1.005",
        "1.004",
        "632",
        "632.5",
        "0",
        "0",
        "0.3",
        "1000",
    ]);
    for (const token of [
        ",3647.047,",
        ",632,",
        ",632.5,",
        ",0,",
        ",0.3,",
        ",1000,",
    ]) {
        expect(kwhProduction).toContain(token);
    }
    // Non-3-decimal rows never gain a Turkish-thousands pattern (^\d{1,3}\.\d{3}$) through zero padding.
    for (const cell of kwhCells.slice(5)) {
        expect(cell).not.toMatch(/^\d{1,3}\.\d{3}$/);
        expect(cell).not.toMatch(/[eE]/);
    }

    const mwhProduction = written(
        productionExport(
            plant,
            "2026-11-09",
            [
                makeInterval(8, 0.5),
                makeInterval(9, 0.25),
                makeInterval(10, 0.125),
                makeInterval(11, 3.6470474999999998),
                makeInterval(12, 0),
                makeInterval(13, -0),
                makeInterval(14, 0.1 + 0.2),
                makeInterval(15, 1e-6),
                makeInterval(16, 2),
            ],
            "production",
        ),
        "en",
    );
    expect(energyCells(mwhProduction, 2)).toEqual([
        "0.5",
        "0.25",
        "0.125",
        "3.647047",
        "0",
        "0",
        "0.3",
        "0.000001",
        "2",
    ]);
    expect(mwhProduction).toContain(",0.5,");
    expect(mwhProduction).toContain(",0.3,");
    expect(mwhProduction).toContain(",0.000001,");
    expect(mwhProduction).toContain(",2,");

    const smallForecast = written(
        forecastExport(
            { ...plant, displayUnits: small5KwUnits },
            { date: methodDate },
            [
                {
                    start: "2026-11-11T08:00:00Z",
                    end: "2026-11-11T09:00:00Z",
                    energy_mwh: 0.0010049999999999998,
                    mean_power_mw: 0.0015,
                },
                {
                    start: "2026-11-11T09:00:00Z",
                    end: "2026-11-11T10:00:00Z",
                    energy_mwh: 0.0015,
                    mean_power_mw: 0.0015,
                },
                {
                    start: "2026-11-11T10:00:00Z",
                    end: "2026-11-11T11:00:00Z",
                    energy_mwh: 0.00125,
                    mean_power_mw: 0.00125,
                },
            ],
            { scenario: null, file: "forecast" },
        ),
        "en",
    );
    expect(energyCells(smallForecast, 4)).toEqual(["1", "1.5", "1.25"]);
    expect(smallForecast).toContain(",1,");
    expect(smallForecast).not.toContain(",1.005,");
    expect(smallForecast).not.toContain(",1.01,");

    const kwhForecast = written(
        forecastExport(
            { ...plant, displayUnits: unlicensed800KwUnits },
            { date: methodDate },
            [
                {
                    start: "2026-11-11T08:00:00Z",
                    end: "2026-11-11T09:00:00Z",
                    energy_mwh: 0.6424,
                    mean_power_mw: 0.6424,
                },
            ],
            { scenario: null, file: "forecast" },
        ),
        "en",
    );
    expect(kwhForecast).toContain(",642,642.4,");

    const mwhForecast = written(
        forecastExport(
            plant,
            { date: methodDate },
            [
                {
                    start: "2026-11-11T08:00:00Z",
                    end: "2026-11-11T09:00:00Z",
                    energy_mwh: 2,
                    mean_power_mw: 2,
                },
                {
                    start: "2026-11-11T09:00:00Z",
                    end: "2026-11-11T10:00:00Z",
                    energy_mwh: 1.5,
                    mean_power_mw: 1.5,
                },
                {
                    start: "2026-11-11T10:00:00Z",
                    end: "2026-11-11T11:00:00Z",
                    energy_mwh: 0,
                    mean_power_mw: 0,
                },
                {
                    start: "2026-11-11T11:00:00Z",
                    end: "2026-11-11T12:00:00Z",
                    energy_mwh: -0,
                    mean_power_mw: 0,
                },
                {
                    start: "2026-11-11T12:00:00Z",
                    end: "2026-11-11T13:00:00Z",
                    energy_mwh: 0.1 + 0.2,
                    mean_power_mw: 0.3,
                },
                {
                    start: "2026-11-11T13:00:00Z",
                    end: "2026-11-11T14:00:00Z",
                    energy_mwh: 1.2344,
                    mean_power_mw: 1.2344,
                },
            ],
            { scenario: null, file: "forecast" },
        ),
        "en",
    );
    const mwhForecastCells = energyCells(mwhForecast, 4);
    expect(mwhForecastCells).toEqual(["2", "1.5", "0", "0", "0.3", "1.234"]);
    expect(mwhForecast).toContain(",2,2,");
    for (const cell of mwhForecastCells.slice(0, 5)) {
        expect(cell).not.toMatch(/^\d{1,3}\.\d{3}$/);
    }

    const retro = written(
        retrospectiveExport(
            plant,
            retrospectiveDate,
            [
                {
                    start: "2026-11-08T08:00:00Z",
                    end: "2026-11-08T09:00:00Z",
                    energy_mwh: 10,
                    mean_power_mw: 10,
                },
                {
                    start: "2026-11-08T09:00:00Z",
                    end: "2026-11-08T10:00:00Z",
                    energy_mwh: 1.5,
                    mean_power_mw: 1.5,
                },
                {
                    start: "2026-11-08T10:00:00Z",
                    end: "2026-11-08T11:00:00Z",
                    energy_mwh: 0.1 + 0.2,
                    mean_power_mw: 0.3,
                },
            ],
            "model-forecast",
            null,
        ),
        "en",
    );
    expect(energyCells(retro, 4)).toEqual(["10", "1.5", "0.3"]);
    expect(retro).toContain(",10,10,");
});

test("quarter-hour forecast and retrospective CSV power rounds at summary_decimals without trailing zeros while hourly and fallback stay exact", () => {
    const rowValues = (csv: string, column: number) =>
        csv
            .replace(/^\uFEFF/, "")
            .trimEnd()
            .split("\r\n")
            .slice(1)
            .map((line) => line.split(",")[column]);

    // Licensed MW plant (scale 1, summary_decimals 2, hourly_decimals 3):
    // 0.309 MWh quarter -> 1.236 MW rounds to 1.24; 1.200 -> 1.2; 1.235 -> 1.24; -0 -> 0.
    const mwQuarterRows = [
        {
            start: "2026-11-11T08:00:00Z",
            end: "2026-11-11T08:15:00Z",
            energy_mwh: 0.309,
            mean_power_mw: 1.236,
            affected_energy_mwh: 0.1545,
            affected_mean_power_mw: 0.618,
        },
        {
            start: "2026-11-11T08:15:00Z",
            end: "2026-11-11T08:30:00Z",
            energy_mwh: 0.3,
            mean_power_mw: 1.2,
            affected_energy_mwh: 0.30875,
            affected_mean_power_mw: 1.235,
        },
        {
            start: "2026-11-11T08:30:00Z",
            end: "2026-11-11T08:45:00Z",
            energy_mwh: -0,
            mean_power_mw: -0,
            affected_energy_mwh: 0,
            affected_mean_power_mw: -0,
        },
    ];
    const mwNormal = written(
        forecastExport(plant, { date: methodDate }, mwQuarterRows, {
            scenario: null,
            file: "forecast",
            resolutionMinutes: 15,
        }),
        "en",
    );
    expect(rowValues(mwNormal, 4)).toEqual(["0.309", "0.3", "0"]);
    expect(rowValues(mwNormal, 5)).toEqual(["1.24", "1.2", "0"]);

    const mwOutage = written(
        forecastExport(plant, { date: methodDate }, mwQuarterRows, {
            scenario: "estimated",
            file: "forecast",
            resolutionMinutes: 15,
        }),
        "en",
    );
    expect(rowValues(mwOutage, 4)).toEqual(["0.309", "0.3", "0"]);
    expect(rowValues(mwOutage, 5)).toEqual(["0.155", "0.309", "0"]);
    expect(rowValues(mwOutage, 6)).toEqual(["1.24", "1.2", "0"]);
    expect(rowValues(mwOutage, 7)).toEqual(["0.62", "1.24", "0"]);

    const mwRetro = written(
        retrospectiveExport(
            plant,
            retrospectiveDate,
            mwQuarterRows.map(({ start, end, energy_mwh, mean_power_mw }) => ({
                start,
                end,
                energy_mwh,
                mean_power_mw,
            })),
            "model-forecast",
            null,
            15,
        ),
        "en",
    );
    expect(rowValues(mwRetro, 4)).toEqual(["0.309", "0.3", "0"]);
    expect(rowValues(mwRetro, 5)).toEqual(["1.24", "1.2", "0"]);

    // Unlicensed kW plant (800 kW: scale 1000, summary_decimals 0, hourly_decimals 0):
    // 0.1244 MW = 124.4 kW -> 124; 0.1245 MW = 124.5 kW -> 125.
    const kwPlant = { ...plant, displayUnits: unlicensed800KwUnits };
    const kwQuarterRows = [
        {
            start: "2026-11-11T08:00:00Z",
            end: "2026-11-11T08:15:00Z",
            energy_mwh: 0.0311,
            mean_power_mw: 0.1244,
            affected_energy_mwh: 0.0155625,
            affected_mean_power_mw: 0.06225,
        },
        {
            start: "2026-11-11T08:15:00Z",
            end: "2026-11-11T08:30:00Z",
            energy_mwh: 0.031125,
            mean_power_mw: 0.1245,
            affected_energy_mwh: 0.025,
            affected_mean_power_mw: 0.1,
        },
    ];
    const kwNormal = written(
        forecastExport(kwPlant, { date: methodDate }, kwQuarterRows, {
            scenario: null,
            file: "forecast",
            resolutionMinutes: 15,
        }),
        "en",
    );
    expect(rowValues(kwNormal, 5)).toEqual(["124", "125"]);

    const kwOutage = written(
        forecastExport(kwPlant, { date: methodDate }, kwQuarterRows, {
            scenario: "estimated",
            file: "forecast",
            resolutionMinutes: 15,
        }),
        "en",
    );
    expect(rowValues(kwOutage, 6)).toEqual(["124", "125"]);
    expect(rowValues(kwOutage, 7)).toEqual(["62", "100"]);

    const kwRetro = written(
        retrospectiveExport(
            kwPlant,
            retrospectiveDate,
            kwQuarterRows.map(({ start, end, energy_mwh, mean_power_mw }) => ({
                start,
                end,
                energy_mwh,
                mean_power_mw,
            })),
            "model-forecast",
            null,
            15,
        ),
        "en",
    );
    expect(rowValues(kwRetro, 5)).toEqual(["124", "125"]);

    // Hourly (resolutionMinutes: 60) and omitted resolution produce byte-identical unrounded power.
    const fallbackBytes = written(
        forecastExport(plant, { date: methodDate }, mwQuarterRows, {
            scenario: null,
            file: "forecast",
            resolutionMinutes: 60,
        }),
        "en",
    );
    const omittedBytes = written(
        forecastExport(plant, { date: methodDate }, mwQuarterRows, {
            scenario: null,
            file: "forecast",
        }),
        "en",
    );
    expect(fallbackBytes).toBe(omittedBytes);
    expect(rowValues(fallbackBytes, 5)).toEqual(["1.236", "1.2", "0"]);

    const fallbackRetro = written(
        retrospectiveExport(
            plant,
            retrospectiveDate,
            mwQuarterRows.map(({ start, end, energy_mwh, mean_power_mw }) => ({
                start,
                end,
                energy_mwh,
                mean_power_mw,
            })),
            "model-forecast",
            null,
            60,
        ),
        "en",
    );
    expect(rowValues(fallbackRetro, 5)).toEqual(["1.236", "1.2", "0"]);
});

test("exports native quarter-hour intervals at storage scale without gaps and preserves hourly output", () => {
    const quarterInterval = (
        starts_at: string,
        ends_at: string,
        energy: number | null,
    ): Schemas["ProductionIntervalOutput"] => ({
        starts_at,
        ends_at,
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
                      id: 1,
                      configuration_id: 1,
                      measurement_basis: "net_export",
                      starts_at,
                      ends_at,
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      created_at: "2026-11-09T12:00:00Z",
                      supersedes_id: null,
                      is_reverted: false,
                  },
        provider_originals: [],
        other_basis_observations: [],
        revision_id: energy == null ? null : 1,
        can_edit: true,
        can_revert: energy != null,
        can_propose: false,
        can_propose_revert: false,
        edit_unavailable_reason: null,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective: null,
    });

    const quarters = [
        quarterInterval(
            "2026-11-09T08:00:00Z",
            "2026-11-09T08:15:00Z",
            0.031793,
        ),
        quarterInterval("2026-11-09T08:15:00Z", "2026-11-09T08:30:00Z", 0.3125),
        quarterInterval("2026-11-09T08:30:00Z", "2026-11-09T08:45:00Z", null),
        quarterInterval("2026-11-09T08:45:00Z", "2026-11-09T09:00:00Z", 0.25),
    ];

    for (const [label, units, scale, expected] of [
        ["kWh", unlicensed800KwUnits, 1000, [31.793, 312.5, 250]],
        ["MWh", plant.displayUnits, 1, [0.031793, 0.3125, 0.25]],
    ] as const) {
        const text = written(
            productionExport(
                { ...plant, displayUnits: units },
                "2026-11-09",
                quarters,
                "actual-production",
            ),
            "tr",
        );
        const lines = text.trim().split("\r\n");
        expect(lines, label).toHaveLength(4);
        const parsedValues = lines.slice(1).map((line) => {
            const cells = line.split(",");
            expect(cells[2], label).toMatch(/^\d+(?:\.\d+)?$/);
            return Number(cells[2]);
        });
        expect(parsedValues, label).toEqual(expected);
        const expectedSum =
            expected.reduce((acc, v) => acc + Math.round(v * 1e6), 0) / 1e6;
        const actualSum =
            parsedValues.reduce((acc, v) => acc + Math.round(v * 1e6), 0) / 1e6;
        expect(actualSum, label).toBe(expectedSum);
        expect(scale).toBe(units.scale);
    }
});
