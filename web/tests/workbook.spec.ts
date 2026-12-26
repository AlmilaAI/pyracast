import { readFile, writeFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";
import { strFromU8, unzipSync } from "fflate";
import type { Language } from "../src/i18n/language";
import { readable, type ExportFile } from "../src/lib/export-file";
import {
    forecastExport,
    outagesExport,
    productionExport,
} from "../src/lib/exports";
import type { components } from "../src/lib/schema";
import { workbookBlob } from "../src/lib/workbook";
import { fileTexts } from "./support/export-texts";
import { sheetRows } from "./support/workbook";
import { defaultDisplayUnits, unlicensed800KwUnits } from "./support/workspace";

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

// tests/test_browser_exports.py reads the saved samples through the upload; `--update-snapshots` renews them.
async function expectSample(
    file: ExportFile,
    language: Language,
    name: string,
) {
    const blob = await workbookBlob(readable(file, fileTexts(language)));
    const bytes = Buffer.from(await blob.arrayBuffer());
    const sample = `${samples}/${name}-${language}.xlsx`;
    if (test.info().config.updateSnapshots === "all")
        await writeFile(sample, bytes);
    expect(parts(bytes)).toEqual(parts(await readFile(sample)));
    return sheetRows(bytes);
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
            const uploaded = fileTexts(language).text({
                kind: "word",
                word: "uploaded",
            });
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

test("typed outage text stays text and an open end stays empty", async () => {
    const outage = {
        kind: "inverter",
        starts_at: "2026-11-11T08:00:00Z",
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
                title,
                notes: index ? "" : '=HYPERLINK("x")\nline two',
            })) as unknown as Schemas["IncidentOutput"][],
            "kesintiler",
        ),
        "tr",
        "outages",
    );
    expect(rows.slice(1).map((row) => row[0])).toEqual(titles);
    expect(rows[1]?.[4]).toBeNull();
    expect(rows[1]?.[8]).toBe('=HYPERLINK("x")\nline two');
});

test("a quarter-hour forecast file keeps its numbers and leaves a missing one empty", async () => {
    const rows = await expectSample(
        forecastExport(
            plant,
            "2026-11-11",
            [
                {
                    start: "2026-11-11T08:00:00Z",
                    end: "2026-11-11T08:15:00Z",
                    energy_mwh: 632.125,
                    mean_power_mw: 2528.5,
                },
                {
                    start: "2026-11-11T08:15:00Z",
                    end: "2026-11-11T08:30:00Z",
                    energy_mwh: null,
                    mean_power_mw: null,
                },
            ],
            { scenario: null, file: "uretim", resolutionMinutes: 15 },
        ),
        "tr",
        "forecast-quarter",
    );
    expect(rows).toEqual([
        ["Başlangıç", "Bitiş", "Tahmin (MWh)", "Ortalama güç (MW)"],
        ["2026-11-11 11:00", "2026-11-11 11:15", 632.125, 2528.5],
        ["2026-11-11 11:15", "2026-11-11 11:30", null, null],
    ]);
});

test("a column is wide enough for a whole coordinate and a grouped number", async () => {
    const blob = await workbookBlob({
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
});

test("a file names its font, its Normal style and only the pane it has", async () => {
    const blob = await workbookBlob({ header: ["a"], rows: [["b"]] });
    const files = parts(new Uint8Array(await blob.arrayBuffer()));
    const sheet = files["xl/worksheets/sheet1.xml"]!;
    const styles = files["xl/styles.xml"]!;
    expect(sheet).toContain(
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft"',
    );
    expect(sheet).not.toContain("xSplit");
    expect(files["xl/workbook.xml"]).not.toContain("<definedNames/>");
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
