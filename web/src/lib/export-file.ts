import type { Language } from "@/i18n/language";
import type { components } from "./schema";
import type { Vocabulary } from "./vocabulary";

export const XLSX =
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

export type ExportUnits = Pick<
    components["schemas"]["DisplayUnitsOutput"],
    "energy" | "power" | "dc_power" | "ac_power"
>;

export type ColumnKind =
    "day" | "time" | "moment" | "number" | "text" | "value";

export type ExportSheetName =
    | "forecast"
    | "model_forecast"
    | "production"
    | "outages"
    | "technical_details"
    | "all_plants";

const COLUMN_UNITS = {
    plant: null,
    date: null,
    start: null,
    end: null,
    setting: null,
    about_item: null,
    value: null,
    forecast_mwh: "energy",
    model_forecast_mwh: "energy",
    power_mw: "power",
    outage_over_mwh: "energy",
    outage_goes_on_mwh: "energy",
    no_outage_mwh: "energy",
    power_outage_over_mw: "power",
    power_outage_goes_on_mw: "power",
    power_no_outage_mw: "power",
    actual_mwh: null,
    actual_kwh: null,
    status: null,
    source: null,
    type: null,
    title: null,
    effect: null,
    stations_out: null,
    panels_in_service_mw: "dc_power",
    grid_limit_mw: "ac_power",
    notes: null,
    latitude: null,
    longitude: null,
    time_zone: null,
    panel_capacity_mwp: "dc_power",
    inverter_capacity_mw: "ac_power",
    export_limit_mw: "power",
    meter_point: null,
    mounting: null,
    production_start: null,
    eic: null,
    all_plants_mwh: "energy",
    all_plants_provisional_mwh: "energy",
    all_plants_previous_mwh: "energy",
    all_plants_provisional_previous_mwh: "energy",
} as const satisfies Record<string, keyof ExportUnits | null>;

export type ExportColumn = keyof typeof COLUMN_UNITS;

export function columnUnit(
    column: ExportColumn,
    units: ExportUnits,
): string | null {
    const unit = COLUMN_UNITS[column];
    return unit && units[unit];
}

const FACT_UNITS = {
    plant: null,
    workspace: null,
    date: null,
    time_zone: null,
    made_at: null,
    day_total: "energy",
    day_total_outage_over: "energy",
    day_total_outage_goes_on: "energy",
    day_total_no_outage: "energy",
    all_plants_total: "energy",
    all_plants_provisional_total: "energy",
    all_plants_previous_total: "energy",
    all_plants_provisional_previous_total: "energy",
    note: null,
} as const satisfies Record<string, keyof ExportUnits | null>;

export type ExportFactKey = keyof typeof FACT_UNITS;

export function factUnit(
    fact: ExportFactKey,
    units: ExportUnits,
): string | null {
    const unit = FACT_UNITS[fact];
    return unit && units[unit];
}

export type ExportWord =
    | "mixed"
    | "settlement"
    | "provisional"
    | "manual"
    | "uploaded"
    | "net_export"
    | "ac_generation"
    | "fixed"
    | "tracking"
    | "dual_axis"
    | "other"
    | "multiple_arrays"
    | "no_forecast"
    | "unreadable_forecast"
    | "retrospective_note"
    | "turkiye_time";

type Group = keyof Vocabulary;
type Label = { [G in Group]: { group: G; value: Vocabulary[G] } }[Group];

export type ExportText =
    | { kind: "word"; word: ExportWord }
    | { kind: "column"; column: ExportColumn }
    | ({ kind: "label" } & Label);

// A number without decimals is a recorded figure and shows exactly as it was entered.
export type SheetCell =
    | string
    | null
    | { kind: "number"; value: number; decimals?: number }
    | { kind: "day"; day: string }
    | { kind: "time"; clock: string; offset: string | null }
    | { kind: "moment"; wall: string; offset: string | null };

export type ExportCell = SheetCell | ExportText;

export type ExportBasis = components["schemas"]["MeasurementBasisEnum"];

// A plant's name heads its column of energy; a mixed-basis file also names its meter point.
export type ExportHeader =
    | ExportColumn
    | { plant: string; basis?: ExportBasis }
    | { basis: ExportBasis; column: ExportColumn };

type ExportFactLabel =
    | ExportFactKey
    | { plant: string; basis?: ExportBasis }
    | { basis: ExportBasis; column: ExportColumn };
export type ExportFact = readonly [label: ExportFactLabel, value: ExportCell];

export type ExportFile = {
    filename: string;
    sheet: ExportSheetName;
    columns: readonly ColumnKind[];
    header: readonly ExportHeader[];
    rows: readonly (readonly ExportCell[])[];
    units: ExportUnits;
    facts?: readonly ExportFact[];
    lastIntervalEnd?: number;
};

export type ExportTexts = {
    language: Language;
    sheet: (sheet: ExportSheetName | "about") => string;
    column: (column: ExportColumn, units: ExportUnits) => string;
    fact: (label: ExportFactKey, units: ExportUnits) => string;
    text: (text: ExportText, units: ExportUnits) => string;
};

type SheetFact = readonly [label: string, value: SheetCell];

type SheetFacts = {
    name: string;
    header: readonly [label: string, value: string];
    rows: readonly SheetFact[];
    credits?: { language: Language; lastIntervalEnd: number | undefined };
};

export type Sheet = {
    name: string;
    columns: readonly ColumnKind[];
    header: readonly string[];
    rows: readonly (readonly SheetCell[])[];
    facts?: SheetFacts;
};

function isExportText(cell: ExportCell): cell is ExportText {
    return (
        typeof cell === "object" &&
        cell !== null &&
        (cell.kind === "word" ||
            cell.kind === "label" ||
            cell.kind === "column")
    );
}

function basisText(
    basis: ExportBasis,
    units: ExportUnits,
    texts: ExportTexts,
): string {
    return texts.text({ kind: "word", word: basis }, units);
}

function formatHeader(
    header: ExportHeader,
    units: ExportUnits,
    texts: ExportTexts,
): string {
    if (typeof header === "string") return texts.column(header, units);
    if ("plant" in header) {
        return header.basis
            ? `${header.plant} · ${basisText(header.basis, units, texts)} (${units.energy})`
            : `${header.plant} (${units.energy})`;
    }
    return `${basisText(header.basis, units, texts)} · ${texts.column(header.column, units)}`;
}

function formatFactLabel(
    label: ExportFactLabel,
    units: ExportUnits,
    texts: ExportTexts,
): string {
    if (typeof label === "string") return texts.fact(label, units);
    return formatHeader(label, units, texts);
}

export function readable(file: ExportFile, texts: ExportTexts): Sheet {
    const value = (cell: ExportCell): SheetCell =>
        isExportText(cell) ? texts.text(cell, file.units) : cell;
    const rows: SheetFact[] = (file.facts ?? []).map(([label, cell]) => [
        formatFactLabel(label, file.units, texts),
        value(cell),
    ]);
    const forecast =
        file.sheet === "model_forecast" ||
        file.sheet === "all_plants" ||
        file.sheet === "forecast";
    const facts: SheetFacts | undefined =
        rows.length || forecast
            ? {
                  name: texts.sheet("about"),
                  header: [
                      texts.column("about_item", file.units),
                      texts.column("value", file.units),
                  ],
                  rows,
                  ...(forecast
                      ? {
                            credits: {
                                language: texts.language,
                                lastIntervalEnd: file.lastIntervalEnd,
                            },
                        }
                      : {}),
              }
            : undefined;
    return {
        name: texts.sheet(file.sheet),
        columns: file.columns,
        header: file.header.map((column) =>
            formatHeader(column, file.units, texts),
        ),
        rows: file.rows.map((row) => row.map(value)),
        ...(facts ? { facts } : {}),
    };
}

const NAME_EDGE = /^[\s.-]$/u;

function trimNameEdges(part: string): string {
    let start = 0;
    let end = part.length;
    while (start < end && NAME_EDGE.test(part.charAt(start))) start += 1;
    while (end > start && NAME_EDGE.test(part.charAt(end - 1))) end -= 1;
    return part.slice(start, end);
}

const NAME_LIMIT = 150;

// Windows refuses these characters and trailing dots or spaces in file names; plant names keep their letters.
export function exportFilename(...parts: string[]): string {
    const safe = parts
        .map((part) => trimNameEdges(part.replace(/[<>:"/\\|?*\p{Cc}]/gu, "-")))
        .filter(Boolean);
    return `${safe.join("-").slice(0, NAME_LIMIT)}.xlsx`;
}

function asciiSlug(name: string): string {
    return name
        .toLocaleLowerCase("tr")
        .replaceAll("ı", "i")
        .normalize("NFKD")
        .replace(/\p{M}/gu, "")
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-|-$/g, "");
}

// `pyracast-{plant}-{dates}-{kind}.xlsx` in ASCII; only the plant slug gives way to the name limit.
export function plantFilename(
    plant: string,
    kind: string,
    ...dates: string[]
): string {
    const tail = [...dates, kind].filter(Boolean).join("-");
    const room = NAME_LIMIT - `pyracast--${tail}`.length;
    const slug = asciiSlug(plant).slice(0, Math.max(room, 0)).replace(/-$/, "");
    const name = slug || "plant";
    if (name.length > room)
        throw new Error("The file kind and dates leave no room for the plant.");
    return exportFilename("pyracast", name, tail);
}
