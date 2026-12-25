import type { components } from "./schema";
import type { Vocabulary } from "./vocabulary";

export const XLSX =
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

export type ExportUnits = Pick<
    components["schemas"]["DisplayUnitsOutput"],
    "energy" | "power" | "dc_power" | "ac_power"
>;

const COLUMN_UNITS = {
    plant: null,
    start: null,
    end: null,
    forecast_mwh: "energy",
    model_forecast_mwh: "energy",
    power_mw: "power",
    without_outage_mwh: "energy",
    with_outage_mwh: "energy",
    power_without_outage_mw: "power",
    power_with_outage_mw: "power",
    without_full_outage_mwh: "energy",
    with_full_outage_mwh: "energy",
    power_without_full_outage_mw: "power",
    power_with_full_outage_mw: "power",
    actual_mwh: null,
    actual_kwh: null,
    status: null,
    source: null,
    type: null,
    title: null,
    effect: null,
    stations_out: null,
    panels_in_service_mw: "dc_power",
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
} as const satisfies Record<string, keyof ExportUnits | null>;

export type ExportColumn = keyof typeof COLUMN_UNITS;

export function columnUnit(
    column: ExportColumn,
    units: ExportUnits,
): string | null {
    const unit = COLUMN_UNITS[column];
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
    | "unreadable_forecast";

type Group = keyof Vocabulary;
type Label = { [G in Group]: { group: G; value: Vocabulary[G] } }[Group];

export type ExportText =
    { kind: "word"; word: ExportWord } | ({ kind: "label" } & Label);

// A number without decimals is a recorded figure and shows exactly as it was entered.
export type SheetCell =
    | string
    | null
    | { kind: "number"; value: number; decimals?: number }
    | { kind: "day"; day: string }
    | { kind: "moment"; wall: string; offset: string | null };

export type ExportCell = SheetCell | ExportText;

// A plant's name heads its column of energy.
export type ExportHeader = ExportColumn | { plant: string };

export type ExportFile = {
    filename: string;
    header: readonly ExportHeader[];
    rows: readonly (readonly ExportCell[])[];
    units: ExportUnits;
};

export type ExportTexts = {
    column: (column: ExportColumn, units: ExportUnits) => string;
    text: (text: ExportText) => string;
};

export type Sheet = {
    header: readonly string[];
    rows: readonly (readonly SheetCell[])[];
};

export function readable(file: ExportFile, texts: ExportTexts): Sheet {
    const value = (cell: ExportCell): SheetCell =>
        typeof cell === "object" &&
        (cell?.kind === "word" || cell?.kind === "label")
            ? texts.text(cell)
            : cell;
    return {
        header: file.header.map((column) =>
            typeof column === "object"
                ? `${column.plant} (${file.units.energy})`
                : texts.column(column, file.units),
        ),
        rows: file.rows.map((row) => row.map(value)),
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
