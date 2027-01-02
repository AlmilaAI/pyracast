import { readFile, writeFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import { strFromU8, unzipSync } from "fflate";
import type { Language } from "../src/i18n/language";
import { readable, type ExportFile, type Sheet } from "../src/lib/export-file";
import {
    outagesExport,
    plantExport,
    productionExport,
    retrospectiveExport,
    type ForecastRow,
    type HourEnergy,
} from "../src/lib/exports";
import { plantsForecastExport } from "../src/lib/plants-forecast-export";
import type { components } from "../src/lib/schema";
import { workbookBlob } from "../src/lib/workbook";
import { fileTexts } from "./support/export-texts";
import { sheetRows } from "./support/workbook";
import {
    defaultDisplayUnits,
    defaultRowLayout,
    unlicensed800KwUnits,
} from "./support/workspace";

import { exampleSheet } from "../src/features/public-site/home/sheet";
import { homeCopy } from "../src/features/public-site/home-copy";
import { costSheet } from "../src/features/public-site/instruments/deviation/sheet";
import {
    assumedPlant,
    calculate,
} from "../src/features/public-site/instruments/deviation/model";
import { readBundle } from "../src/lib/content/store";
import type { PriceRow } from "../src/lib/market-month";

type Schemas = components["schemas"];
type Day = {
    timezone: string;
    minutes: number;
    unit: "MWh" | "kWh";
    first: string;
    readings: ({
        energy_mwh: number;
        quality: string;
        source: string;
    } | null)[];
};

const samples = "../tests/fixtures/browser_exports";
const plant = {
    id: 21,
    tenantId: 1,
    workspaceName: "Delta",
    regionId: 11,
    name: "Doğu",
    timezone: "Europe/Istanbul",
    displayUnits: defaultDisplayUnits,
};

const parts = (bytes: Uint8Array) =>
    Object.fromEntries(
        Object.entries(unzipSync(bytes)).map(([name, part]) => [
            name,
            strFromU8(part),
        ]),
    );

// tests/test_browser_exports.py and tests/test_excel_standard.py read the saved samples; `--update-snapshots` renews them.
async function expectSample(
    file: ExportFile,
    language: Language,
    name: string,
    sheet?: number | string,
) {
    const blob = await workbookBlob(readable(file, fileTexts(language)));
    const bytes = Buffer.from(await blob.arrayBuffer());
    const sample = `${samples}/${name}-${language}.xlsx`;
    if (test.info().config.updateSnapshots === "all")
        await writeFile(sample, bytes);
    expect(parts(bytes)).toEqual(parts(await readFile(sample)));
    return sheetRows(bytes, sheet);
}

function production(day: Day): ExportFile {
    const at = (index: number) =>
        new Date(
            Date.parse(day.first) + index * day.minutes * 60_000,
        ).toISOString();
    const intervals = day.readings.map((reading, index) => {
        const bounds = { starts_at: at(index), ends_at: at(index + 1) };
        return {
            ...bounds,
            observation: reading && { ...bounds, ...reading },
            effective: reading && {
                ...reading,
                source_kind: "manual",
                provisional: false,
                aggregated: false,
            },
            provider_originals: [],
        } as unknown as Schemas["ProductionIntervalOutput"];
    });
    return productionExport(
        {
            ...plant,
            timezone: day.timezone,
            displayUnits:
                day.unit === "kWh" ? unlicensed800KwUnits : defaultDisplayUnits,
        },
        day.first.slice(0, 10),
        intervals,
        "production",
    );
}

for (const name of ["hourly", "quarter", "clock-change"])
    for (const language of ["en", "tr"] as const)
        test(`the ${name} production file is the sample the upload reads in ${language}`, async () => {
            const days: Record<string, Day> = JSON.parse(
                await readFile(`${samples}/production.json`, "utf8"),
            );
            const day = days[name]!;
            const uploaded = fileTexts(language).text(
                { kind: "word", word: "uploaded" },
                plant.displayUnits,
            );
            const rows = await expectSample(
                production(day),
                language,
                `production-${name}`,
            );
            expect(rows.slice(1).map((row) => row[4])).toEqual(
                day.readings.flatMap((reading) =>
                    reading
                        ? reading.source === "meter"
                            ? uploaded
                            : reading.source
                        : [],
                ),
            );
        });

const hourlyCurve = [
    [5, 0.425],
    [6, 2.85],
    [7, 6.412],
    [8, 9.78],
    [9, 12.145],
    [10, 13.02],
    [11, 12.31],
    [12, 10.44],
    [13, 7.125],
    [14, 3.38],
    [15, 0.615],
] as const;

const hourlyForecastRows: ForecastRow[] = hourlyCurve.map(
    ([utcHour, energy]) => ({
        start: `2026-08-06T${String(utcHour).padStart(2, "0")}:00:00Z`,
        end: `2026-08-06T${String(utcHour + 1).padStart(2, "0")}:00:00Z`,
        energy_mwh: energy,
        mean_power_mw: energy,
    }),
);

for (const language of ["tr", "en"] as const) {
    test(`the past-weather forecast sample records its model forecast and note in ${language}`, async () => {
        const file = retrospectiveExport(
            plant,
            "2026-08-06",
            hourlyForecastRows.map((row) => ({
                start: row.start,
                end: row.end,
                energy_mwh: row.energy_mwh ?? null,
                mean_power_mw: row.mean_power_mw ?? null,
                quality_flags: [],
            })),
            language === "tr" ? "model-tahmini" : "model-forecast",
            60,
        );
        const rows = await expectSample(file, language, "retrospective");
        expect(rows[0]).toEqual(
            language === "tr"
                ? ["Tarih", "Başlangıç", "Bitiş", "Model tahmini (MWh)"]
                : ["Date", "Start", "End", "Model forecast (MWh)"],
        );
        const about = await expectSample(file, language, "retrospective", 2);
        expect(about.at(-1)?.[0]).toBe(language === "tr" ? "Not" : "Note");
        expect(about.at(-1)?.[1]).toBe(
            language === "tr"
                ? "Modelimiz o gün çalışsaydı ne tahmin ederdi? Bir gün önceki hava tahminleriyle hesaplandı."
                : "What would our model have forecast that day? Calculated with the previous day's weather forecasts.",
        );
    });

    test(`the all-plants sample lists plant hours and totals in About in ${language}`, async () => {
        const makeHours = (factor: number): HourEnergy[] =>
            hourlyCurve.map(([utcHour, energy]) => ({
                start: `2026-08-06T${String(utcHour).padStart(2, "0")}:00:00Z`,
                end: `2026-08-06T${String(utcHour + 1).padStart(2, "0")}:00:00Z`,
                energy_mwh: Number((energy * factor).toFixed(3)),
                without_outage_mwh: Number((energy * factor).toFixed(3)),
                sunlit: true,
            }));
        const file = plantsForecastExport(
            plant,
            "2026-08-06",
            [
                {
                    name: "Doğu",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: "net_export",
                    hours: makeHours(1),
                },
                {
                    name: "Kuzey",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: "net_export",
                    hours: makeHours(0.6),
                },
                {
                    name: "Çatı",
                    displayUnits: unlicensed800KwUnits,
                    measurementBasis: "net_export",
                    hours: makeHours(0.05),
                },
            ],
            language === "tr" ? "tum-santraller" : "all-plants",
        );
        file.notice = language === "tr" ? "3/3 santral" : "3/3 plants";
        const rows = await expectSample(file, language, "all-plants");
        expect(rows[1]?.[0]).toBe(file.notice);
        expect(rows[0]).toEqual(
            language === "tr"
                ? [
                      "Tarih",
                      "Başlangıç",
                      "Bitiş",
                      "Doğu (MWh)",
                      "Kuzey (MWh)",
                      "Çatı (MWh)",
                      "Toplam (MWh)",
                  ]
                : [
                      "Date",
                      "Start",
                      "End",
                      "Doğu (MWh)",
                      "Kuzey (MWh)",
                      "Çatı (MWh)",
                      "Total (MWh)",
                  ],
        );
        const about = await expectSample(file, language, "all-plants", 2);
        expect(about.map((row) => row[0])).toEqual(
            language === "tr"
                ? [
                      "Bilgi",
                      file.notice,
                      "Çalışma alanı",
                      "Tarih",
                      "Saat dilimi",
                      "Doğu (MWh)",
                      "Kuzey (MWh)",
                      "Çatı (MWh)",
                      "Tüm santraller toplamı (MWh)",
                  ]
                : [
                      "Detail",
                      file.notice,
                      "Workspace",
                      "Date",
                      "Time zone",
                      "Doğu (MWh)",
                      "Kuzey (MWh)",
                      "Çatı (MWh)",
                      "All plants total (MWh)",
                  ],
        );
    });

    test(`typed outage text stays text and an open end stays empty in ${language}`, async () => {
        const outage = {
            kind: "inverter",
            starts_at: "2026-08-06T08:00:00Z",
            ends_at: null,
            effect: "reduced_capacity",
            stations_out: [],
            available_dc_mw: 120.5,
            status: "active",
        };
        const titles = ["=1+1", "+90 555", "-panel", "@SUM(A1)"];
        const rows = await expectSample(
            outagesExport(
                plant,
                titles.map((title, index) => ({
                    ...outage,
                    ...(index >= 2
                        ? {
                              kind: "grid",
                              effect: "grid_limit",
                              available_dc_mw: null,
                              grid_limit_mw: index === 2 ? 0 : 24.999,
                          }
                        : { grid_limit_mw: null }),
                    title,
                    ends_at: index === 1 ? "2026-08-06T12:30:00Z" : null,
                    notes: index ? "" : '=HYPERLINK("x")\nline two',
                })) as unknown as Schemas["IncidentOutput"][],
                language === "tr" ? "kesintiler" : "outages",
            ),
            language,
            "outages",
        );
        expect(rows.slice(1).map((row) => row[0])).toEqual(titles);
        expect(rows[1]?.[4]).toBeNull();
        expect(rows.slice(1).map((row) => row[8])).toEqual([
            null,
            null,
            0,
            24.999,
        ]);
        expect(rows[1]?.[9]).toBe('=HYPERLINK("x")\nline two');
    });

    test(`the plant settings sample lists name and value under each other in ${language}`, async () => {
        const file = plantExport(
            {
                ...plant,
                market_code: {
                    code: "40W0000000123456",
                    registered_name: "",
                },
            },
            { latitude: 37.8715, longitude: 32.4846 },
            {
                inverter_capacity_mw: 14,
                measurement_basis: "net_export",
                mounting_type: "fixed",
                forecast_reasons: [],
                production_start: "2024-06-01",
            },
            {
                revision: 1,
                rows: [
                    {
                        ...defaultRowLayout,
                        entry: 1,
                        first_day: "2024-06-01",
                        state: "current",
                        dc_capacity_mw: 16.5,
                        inverter_capacity_mw: 14,
                        export_limit_mw: 13.5,
                        inverter_station_count: null,
                    },
                ],
            },
            language === "tr" ? "teknik-bilgiler" : "technical-details",
        );
        const rows = await expectSample(file, language, "settings");
        expect(rows[0]).toEqual(
            language === "tr" ? ["Alan", "Değer"] : ["Field", "Value"],
        );
        expect(rows[1]).toEqual([
            language === "tr" ? "Santral" : "Plant",
            "Doğu",
        ]);
        expect(rows[10]).toEqual([
            language === "tr"
                ? "Üretime başlama tarihi"
                : "Production start date",
            "2024-06-01",
        ]);
    });
}

test("a column is wide enough for a whole coordinate and a grouped number, within 8 to 40", async () => {
    const blob = await workbookBlob({
        name: "Check",
        columns: ["number", "number"],
        header: ["a", "b"],
        rows: [
            [
                { kind: "number", value: -122.419416 },
                { kind: "number", value: 1234567.125, decimals: 3 },
            ],
        ],
    });
    const sheet = Object.values(
        parts(Buffer.from(await blob.arrayBuffer())),
    ).find((part) => part.includes("<sheetData>"));
    const widths = [...sheet!.matchAll(/<col [^>]*width="([\d.]+)"/g)].map(
        (match) => Number(match[1]),
    );
    expect(widths).toHaveLength(2);
    expect(widths[0]).toBeGreaterThan("-122.419416".length);
    expect(widths[1]).toBeGreaterThan("1,234,567.125".length);
    for (const width of widths) {
        expect(width).toBeGreaterThanOrEqual(8);
        expect(width).toBeLessThanOrEqual(40);
    }
});

test("a file names its font, its Normal style, its print setup and only the pane it has", async () => {
    const blob = await workbookBlob({
        name: "Forecast",
        columns: ["text"],
        header: ["a"],
        rows: [["b"]],
    });
    const files = parts(new Uint8Array(await blob.arrayBuffer()));
    const sheet = files["xl/worksheets/sheet1.xml"]!;
    const styles = files["xl/styles.xml"]!;
    const book = files["xl/workbook.xml"]!;
    expect(sheet).toContain(
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft"',
    );
    expect(sheet).not.toContain("xSplit");
    expect(sheet).toContain('<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>');
    expect(sheet).toContain('paperSize="9"');
    expect(sheet).toContain('fitToWidth="1" fitToHeight="0"');
    expect(book).toContain('name="_xlnm.Print_Titles" localSheetId="0"');
    expect(book).toContain("&apos;Forecast&apos;!$1:$1");
    expect(styles).toContain('<cellStyle name="Normal"');
    expect(styles).not.toContain("theme=");
    const fonts = [...styles.matchAll(/<font>(.*?)<\/font>/g)].map((font) =>
        [...font[1]!.matchAll(/<(\w+)/g)].map((part) => part[1]),
    );
    expect(fonts).toEqual([
        ["sz", "name", "family"],
        ["b", "sz", "color", "name", "family"],
    ]);
});

const baseSheet = (override: Partial<Sheet>): Sheet => ({
    name: "Sheet",
    columns: ["text"],
    header: ["Col"],
    rows: [["ok"]],
    ...override,
});

for (const [label, broken] of [
    [
        "NaN",
        baseSheet({
            columns: ["number"],
            rows: [[{ kind: "number", value: Number.NaN }]],
        }),
    ],
    [
        "Infinity",
        baseSheet({
            columns: ["number"],
            rows: [[{ kind: "number", value: Number.POSITIVE_INFINITY }]],
        }),
    ],
    [
        "negative Infinity",
        baseSheet({
            columns: ["number"],
            rows: [[{ kind: "number", value: Number.NEGATIVE_INFINITY }]],
        }),
    ],
    [
        "invalid day",
        baseSheet({
            columns: ["day"],
            rows: [[{ kind: "day", day: "2026-02-30" }]],
        }),
    ],
    [
        "invalid time",
        baseSheet({
            columns: ["time"],
            rows: [[{ kind: "time", clock: "25:00", offset: null }]],
        }),
    ],
    [
        "invalid moment",
        baseSheet({
            columns: ["moment"],
            rows: [
                [{ kind: "moment", wall: "2026-02-30T10:00:00", offset: null }],
            ],
        }),
    ],
    [
        "text over 32,767 characters",
        baseSheet({ rows: [["a".repeat(32_768)]] }),
    ],
    ["sheet name over 31 characters", baseSheet({ name: "x".repeat(32) })],
    ["sheet name with slash", baseSheet({ name: "A/B" })],
] as const)
    test(`the writer refuses ${label} before writing`, () => {
        expect(() => workbookBlob(broken)).toThrow();
    });

test("the writer handles an empty day, a 200-char plant name and 300 outages", async () => {
    const empty = await workbookBlob(
        readable(
            retrospectiveExport(plant, "2026-12-21", [], "model-forecast", 60, {
                complete: true,
                dayTotalMwh: 0,
            }),
            fileTexts("en"),
        ),
    );
    expect(await sheetRows(Buffer.from(await empty.arrayBuffer()))).toEqual([
        ["Date", "Start", "End", "Model forecast (MWh)"],
    ]);

    const longName = "A".repeat(200);
    const longBook = await workbookBlob(
        readable(
            plantsForecastExport(
                plant,
                "2026-08-06",
                [
                    {
                        name: longName,
                        displayUnits: defaultDisplayUnits,
                        measurementBasis: "net_export",
                        hours: [
                            {
                                start: "2026-08-06T05:00:00Z",
                                end: "2026-08-06T06:00:00Z",
                                energy_mwh: 1,
                                without_outage_mwh: 1,
                                sunlit: true,
                            },
                        ],
                    },
                ],
                "all-plants",
            ),
            fileTexts("en"),
        ),
    );
    expect(
        (await sheetRows(Buffer.from(await longBook.arrayBuffer())))[0]?.[3],
    ).toBe(`${longName} (MWh)`);

    const manyOutages = Array.from({ length: 300 }, (_, i) => ({
        kind: "inverter",
        title: `Outage ${i + 1}`,
        notes: "",
        starts_at: "2026-08-06T08:00:00Z",
        ends_at: "2026-08-06T09:00:00Z",
        effect: "reduced_capacity",
        stations_out: [],
        available_dc_mw: null,
        status: "resolved",
    })) as unknown as Schemas["IncidentOutput"][];
    const outagesBlob = await workbookBlob(
        readable(outagesExport(plant, manyOutages, "outages"), fileTexts("en")),
    );
    expect(
        await sheetRows(Buffer.from(await outagesBlob.arrayBuffer())),
    ).toHaveLength(301);
});

test("the writer accepts text of exactly 32,767 characters", async () => {
    const blob = await workbookBlob(
        baseSheet({ rows: [["a".repeat(32_767)]] }),
    );
    expect(blob.size).toBeGreaterThan(0);
});

for (const language of ["en", "tr"] as const) {
    test(`a mixed-basis all-plants workbook writes separate basis totals in ${language}`, async () => {
        const tr = language === "tr";
        const hour = (energy: number): HourEnergy[] => [
            {
                start: "2026-08-06T05:00:00Z",
                end: "2026-08-06T06:00:00Z",
                energy_mwh: energy,
                without_outage_mwh: energy,
                sunlit: true,
            },
        ];
        const file = plantsForecastExport(
            plant,
            "2026-08-06",
            [
                {
                    name: "Doğu",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: "net_export",
                    hours: hour(6),
                    dayTotalMwh: 6,
                },
                {
                    name: "Çatı",
                    displayUnits: defaultDisplayUnits,
                    measurementBasis: "ac_generation",
                    hours: hour(4),
                    dayTotalMwh: 4,
                },
            ],
            tr ? "tum-santraller" : "all-plants",
        );
        const blob = await workbookBlob(readable(file, fileTexts(language)));
        const bytes = Buffer.from(await blob.arrayBuffer());
        const rows = await sheetRows(bytes);
        expect(rows[0]).toEqual(
            tr
                ? [
                      "Tarih",
                      "Başlangıç",
                      "Bitiş",
                      "Doğu · Şebekeye verilen enerji (MWh)",
                      "Çatı · İnverter çıkışındaki üretim (MWh)",
                      "Şebekeye verilen enerji · Toplam (MWh)",
                      "İnverter çıkışındaki üretim · Toplam (MWh)",
                  ]
                : [
                      "Date",
                      "Start",
                      "End",
                      "Doğu · Energy delivered to the grid (MWh)",
                      "Çatı · Inverter output (MWh)",
                      "Energy delivered to the grid · Total (MWh)",
                      "Inverter output · Total (MWh)",
                  ],
        );
        expect(rows[1]?.slice(3)).toEqual([6, 4, 6, 4]);
        const about = await sheetRows(bytes, 2);
        expect(about.slice(4)).toEqual(
            tr
                ? [
                      ["Doğu · Şebekeye verilen enerji (MWh)", 6],
                      ["Çatı · İnverter çıkışındaki üretim (MWh)", 4],
                      ["Şebekeye verilen enerji · Toplam (MWh)", 6],
                      ["İnverter çıkışındaki üretim · Toplam (MWh)", 4],
                  ]
                : [
                      ["Doğu · Energy delivered to the grid (MWh)", 6],
                      ["Çatı · Inverter output (MWh)", 4],
                      ["Energy delivered to the grid · Total (MWh)", 6],
                      ["Inverter output · Total (MWh)", 4],
                  ],
        );
    });
}

for (const language of ["en", "tr"] as const)
    test(`deviation workbook round trip ${language}`, async () => {
        const rows = Array<PriceRow>(744).fill(["1000", "1000", "deficit"]);
        rows[1] = ["1000", null, "balanced"];
        const result = calculate(
            {
                month: "2027-01",
                settled: false,
                checked: "2027-02-01T01:00:00Z",
                rows,
                rules: readBundle().ruleData.rules,
            },
            assumedPlant,
            new Map([
                [0, ["2", "3", "1"]],
                [1, ["2", "2", "1"]],
            ]),
        );
        const bytes = Buffer.from(
            await (
                await workbookBlob(costSheet(result, language))
            ).arrayBuffer(),
        );
        const sample = `${samples}/deviation-${language}.xlsx`;
        if (test.info().config.updateSnapshots === "all")
            await writeFile(sample, bytes);
        expect(parts(bytes)).toEqual(parts(await readFile(sample)));
        const hours = await sheetRows(bytes);
        expect(hours[0]).toEqual(
            language === "tr"
                ? [
                      "Tarih",
                      "Saat",
                      "Satış (MWh)",
                      "KGÜP (MWh)",
                      "Üretim (MWh)",
                      "Satıştan sapma (TL)",
                      "Plandan sapma (TL)",
                      "Toplam (TL)",
                      "Eksik",
                  ]
                : [
                      "Date",
                      "Hour",
                      "Sale (MWh)",
                      "KGÜP (MWh)",
                      "Output (MWh)",
                      "Deviation from sale (TL)",
                      "Deviation from plan (TL)",
                      "Total (TL)",
                      "Missing",
                  ],
        );
        expect(hours[1]!.slice(2, 8)).toEqual([2, 3, 1, 60, 88, 148]);
        expect(hours[2]!.slice(5)).toEqual([
            null,
            null,
            null,
            language === "tr" ? "SMF yayımlanmadı" : "SMF not published",
        ]);
        const facts = await sheetRows(bytes, 2);
        expect(
            facts.flatMap(([label, value]) =>
                value === 148 ? [String(label).split(" · ")[0]] : [],
            ),
        ).toEqual(["2027-01", "2027-01-01"]);
        expect(facts.flat()).not.toContain(
            language === "tr" ? "Kural" : "Rule",
        );
    });

for (const language of ["tr", "en"] as const)
    test(`the home page's example workbook lists the daylight hours in ${language}`, async () => {
        const kwh = Array.from({ length: 24 }, (_, hour) =>
            hour === 8 ? 773 : hour === 9 ? 4400 : 0,
        );
        // The third hour of light is stopped by the outage.
        const daylight = kwh.map((_, hour) => hour >= 8 && hour <= 10);
        const bytes = Buffer.from(
            await (
                await workbookBlob(
                    exampleSheet(
                        homeCopy[language].home.sheet,
                        "2027-01-03",
                        kwh,
                        daylight,
                        "10:00–11:00",
                    ),
                )
            ).arrayBuffer(),
        );
        const sample = `${samples}/home-example-${language}.xlsx`;
        if (test.info().config.updateSnapshots === "all")
            await writeFile(sample, bytes);
        expect(parts(bytes)).toEqual(parts(await readFile(sample)));
        expect((await sheetRows(bytes)).slice(2)).toEqual([
            ["2027-01-03", "08:00", "09:00", 0.773],
            ["2027-01-03", "09:00", "10:00", 4.4],
            ["2027-01-03", "10:00", "11:00", 0],
        ]);
        const facts = (await sheetRows(bytes, 2)).map(([, value]) => value);
        expect(facts).toContain("10:00–11:00");
        expect(facts.at(-1)).toBe(5.173);
    });
