import {
    exportFilename,
    plantFilename,
    type ColumnKind,
    type ExportCell,
    type ExportColumn,
    type ExportFact,
    type ExportFactKey,
    type ExportFile,
    type ExportHeader,
    type ExportSheetName,
    type ExportText,
    type ExportUnits,
    type ExportWord,
} from "./export-file";
import {
    roundedEnergy,
    scaleDecimal,
    storageEnergyDecimals,
    type UnitScale,
} from "./format/number";
import { exportStem, type ReportIdentity } from "./identity";
import {
    daysZoneLabel,
    plantMoment,
    plantTimestamp,
    zoneLabel,
} from "./format/time";
import { productionSource, qualityOf } from "./production";
import type { components } from "./schema";
import type { Vocabulary } from "./vocabulary";

type Schemas = components["schemas"];
export type DisplayUnits = Schemas["DisplayUnitsOutput"];
export type Column<Row> = readonly [
    name: ExportHeader,
    kind: ColumnKind,
    value: (row: Row) => ExportCell,
];

export type PlantRef = ReportIdentity & {
    id: number;
    timezone: string;
    displayUnits: DisplayUnits;
};

export type ForecastRow = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    other_mean_power_mw?: number | null;
    other_energy_mwh?: number | null;
};

export type HourEnergy = {
    start: string;
    end: string;
    energy_mwh: number | null;
    without_outage_mwh: number | null;
    sunlit: boolean;
};

const MARKET_TIMEZONE = "Europe/Istanbul";
const YEAR_PROBES = [
    new Date(Date.UTC(2026, 0, 1)),
    new Date(Date.UTC(2026, 6, 1)),
];

export const word = (word: ExportWord): ExportText => ({ kind: "word", word });
const columnWord = (column: ExportColumn): ExportText => ({
    kind: "column",
    column,
});
const labelCell = <G extends keyof Vocabulary>(
    group: G,
    value: Vocabulary[G],
): ExportText => ({ kind: "label", group, value }) as ExportText;

const recordedCell = (
    value: number | null | undefined,
    scale: UnitScale = 1,
): ExportCell =>
    value == null
        ? null
        : { kind: "number", value: scaleDecimal(value, scale) };

export const measuredCell = (
    value: number | null | undefined,
    scale: UnitScale,
    roundTo: number,
    decimals = roundTo,
): ExportCell =>
    value == null
        ? null
        : {
              kind: "number",
              value: roundedEnergy(value, scale, roundTo),
              decimals,
          };

export function timeZoneCell(
    timeZone: string,
    {
        date,
        instants,
    }: {
        date?: string;
        instants?: readonly (string | null | undefined)[];
    } = {},
): ExportCell {
    if (timeZone === MARKET_TIMEZONE) return word("turkiye_time");
    if (date) return daysZoneLabel(timeZone, [date, date]);
    const probes = (instants ?? [])
        .map((v) => (v ? new Date(v) : null))
        .filter((d): d is Date => d !== null && Number.isFinite(d.getTime()));
    return [
        ...new Set(
            (probes.length ? probes : YEAR_PROBES).map((at) =>
                zoneLabel(timeZone, at),
            ),
        ),
    ].join(" / ");
}

export function table<Row>(
    filename: string,
    sheet: ExportSheetName,
    columns: readonly Column<Row>[],
    rows: readonly Row[],
    units: ExportUnits,
    facts?: readonly ExportFact[],
): ExportFile {
    return {
        filename,
        sheet,
        columns: columns.map(([, kind]) => kind),
        header: columns.map(([name]) => name),
        rows: rows.map((row) => columns.map(([, , value]) => value(row))),
        units,
        ...(facts?.length ? { facts } : {}),
    };
}

// A time names its offset where the clock alone is unclear: in a repeated hour or across a clock change.
function offsetMoment(tz: string, at: string | null, other: string | null) {
    const shown = plantMoment(at, tz);
    if (!shown) return null;
    const across = plantMoment(other, tz)?.offset ?? shown.offset;
    return {
        wall: shown.wall,
        offset: shown.repeated || across !== shown.offset ? shown.offset : null,
    };
}

function momentColumns<Row>(
    { timezone }: Pick<PlantRef, "timezone">,
    start: (row: Row) => string | null,
    end: (row: Row) => string | null,
): Column<Row>[] {
    const cell = (a: string | null, b: string | null): ExportCell => {
        const shown = offsetMoment(timezone, a, b);
        return shown && { kind: "moment", ...shown };
    };
    return [
        ["start", "moment", (row) => cell(start(row), end(row))],
        ["end", "moment", (row) => cell(end(row), start(row))],
    ];
}

// Day files split Date, Start and End so the table fits a phone screen without scrolling.
export function dayTimeColumns<Row>(
    { timezone }: Pick<PlantRef, "timezone">,
    start: (row: Row) => string | null,
    end: (row: Row) => string | null,
): Column<Row>[] {
    const clock = (a: string | null, b: string | null): ExportCell => {
        const shown = offsetMoment(timezone, a, b);
        return (
            shown && {
                kind: "time",
                clock: shown.wall.slice(11, 16),
                offset: shown.offset,
            }
        );
    };
    return [
        [
            "date",
            "day",
            (row) => {
                const shown = plantMoment(start(row), timezone);
                return shown && { kind: "day", day: shown.wall.slice(0, 10) };
            },
        ],
        ["start", "time", (row) => clock(start(row), end(row))],
        ["end", "time", (row) => clock(end(row), start(row))],
    ];
}

export function dayTotalOf(
    values: readonly (number | null | undefined)[],
    complete = true,
    given?: number | null,
): number | null {
    if (!complete || values.some((v) => v == null || !Number.isFinite(v)))
        return null;
    if (given != null && Number.isFinite(given)) return given;
    return values.length ? values.reduce<number>((s, v) => s + v!, 0) : null;
}

const totalFact = (
    label: ExportFactKey,
    total: number | null,
    { scale, summary_decimals }: DisplayUnits,
): ExportFact[] =>
    total === null
        ? []
        : [[label, measuredCell(total, scale, summary_decimals)]];

// The stored sources the file reader names itself; a source named in an uploaded file stays as it is.
const SOURCE_WORDS: Readonly<Record<string, ExportWord>> = {
    meter: "uploaded",
    operator: "manual",
};

type ProductionRow = {
    interval: Schemas["ProductionIntervalOutput"];
    value: Schemas["ProductionValueOutput"];
};

export function productionExport(
    plant: PlantRef,
    date: string,
    intervals: readonly Schemas["ProductionIntervalOutput"][],
    kind: string,
): ExportFile {
    const { displayUnits } = plant;
    return table<ProductionRow>(
        plantFilename(plant.name, kind, date),
        "production",
        [
            ...momentColumns<ProductionRow>(
                plant,
                (row) => row.interval.starts_at,
                (row) => row.interval.ends_at,
            ),
            [
                displayUnits.energy === "kWh" ? "actual_kwh" : "actual_mwh",
                "number",
                // The cell keeps the stored precision, so a file uploaded back changes nothing.
                (row) =>
                    measuredCell(
                        row.value.energy_mwh,
                        displayUnits.scale,
                        storageEnergyDecimals(displayUnits.scale),
                        displayUnits.hourly_decimals,
                    ),
            ],
            [
                "status",
                "text",
                ({ interval, value }) => {
                    if (value.quality === "mixed") return word("mixed");
                    const saved =
                        interval.observation?.quality ??
                        interval.provider_originals.find(
                            (o) => o.source_kind === value.source_kind,
                        )?.quality ??
                        value.quality;
                    return labelCell("ObservationQuality", qualityOf(saved));
                },
            ],
            [
                "source",
                "text",
                ({ interval }) => {
                    const stored = interval.observation?.source;
                    if (stored === undefined)
                        return word(productionSource(interval));
                    const named = SOURCE_WORDS[stored];
                    return named ? word(named) : stored;
                },
            ],
        ],
        intervals.flatMap((interval) =>
            interval.effective ? [{ interval, value: interval.effective }] : [],
        ),
        displayUnits,
    );
}

export function outagesExport(
    plant: PlantRef,
    outages: readonly Schemas["IncidentOutput"][],
    kind: string,
): ExportFile {
    type Row = Schemas["IncidentOutput"];
    const { displayUnits } = plant;
    return table<Row>(
        plantFilename(plant.name, kind),
        "outages",
        [
            ["title", "text", (row) => row.title],
            ["type", "text", (row) => labelCell("IncidentKind", row.kind)],
            [
                "status",
                "text",
                (row) => labelCell("IncidentStatus", row.status),
            ],
            ...momentColumns<Row>(
                plant,
                (row) => row.starts_at,
                (row) => row.ends_at,
            ),
            ["effect", "text", (row) => labelCell("OutageEffect", row.effect)],
            [
                "stations_out",
                "text",
                (row) => row.stations_out.join(", ") || null,
            ],
            [
                "panels_in_service_mw",
                "number",
                (row) => recordedCell(row.available_dc_mw, displayUnits.scale),
            ],
            [
                "grid_limit_mw",
                "number",
                (row) => recordedCell(row.grid_limit_mw, displayUnits.scale),
            ],
            ["notes", "text", (row) => row.notes],
        ],
        outages,
        displayUnits,
        [
            ["plant", plant.name],
            [
                "time_zone",
                timeZoneCell(plant.timezone, {
                    instants: outages.flatMap((r) => [r.starts_at, r.ends_at]),
                }),
            ],
        ],
    );
}

const energyCol = <Row>(
    name: ExportColumn,
    get: (row: Row) => number | null | undefined,
    { scale, hourly_decimals }: DisplayUnits,
): Column<Row> => [
    name,
    "number",
    (row) => measuredCell(get(row), scale, hourly_decimals),
];

// Over a whole hour the average power is the same figure as the energy.
const powerCol = <Row>(
    name: ExportColumn,
    get: (row: Row) => number | null | undefined,
    { scale, summary_decimals }: DisplayUnits,
    minutes: number | null | undefined,
): Column<Row>[] =>
    minutes === 15
        ? [
              [
                  name,
                  "number",
                  (row) => measuredCell(get(row), scale, summary_decimals),
              ],
          ]
        : [];

// ISO 8601 basic form on the plant's wall clock, such as 20261110T1700.
const fileTime = (value: string | undefined, timeZone: string) =>
    plantTimestamp(value, timeZone)?.slice(0, 16).replaceAll(/[-:]/g, "") ?? "";

const workspacePlantFilename = (
    plant: PlantRef,
    kind: string,
    ...dates: string[]
) => exportFilename(exportStem(plant), ...dates, kind);

export function forecastExportFilename(
    plant: PlantRef,
    date: string | undefined,
    file: string,
    madeAt?: string,
): string {
    return workspacePlantFilename(
        plant,
        file,
        date ?? "",
        fileTime(madeAt, plant.timezone),
    );
}

export function retrospectiveExport(
    plant: PlantRef,
    date: string,
    rows: readonly Schemas["RetrospectiveIntervalOutput"][],
    file: string,
    resolutionMinutes?: number | null,
    {
        complete = true,
        dayTotalMwh,
    }: { complete?: boolean; dayTotalMwh?: number | null } = {},
): ExportFile {
    type Row = Schemas["RetrospectiveIntervalOutput"];
    const { displayUnits } = plant;
    const total = dayTotalOf(
        rows.map((row) => row.energy_mwh),
        complete,
        dayTotalMwh,
    );
    const fileData = table<Row>(
        workspacePlantFilename(plant, file, date),
        "model_forecast",
        [
            ...dayTimeColumns<Row>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            energyCol(
                "model_forecast_mwh",
                (row) => row.energy_mwh,
                displayUnits,
            ),
            ...powerCol(
                "power_mw",
                (row: Row) => row.mean_power_mw,
                displayUnits,
                resolutionMinutes,
            ),
        ],
        rows,
        displayUnits,
        [
            ["plant", plant.name],
            ["date", { kind: "day", day: date }],
            ...totalFact("day_total", total, displayUnits),
            ["time_zone", timeZoneCell(plant.timezone, { date })],
            ["note", word("retrospective_note")],
        ],
    );
    return {
        ...fileData,
        lastIntervalEnd: Math.max(...rows.map((row) => Date.parse(row.end))),
    };
}

const MOUNT_WORDS: Readonly<Record<string, ExportWord>> = {
    single_axis: "tracking",
    fixed: "fixed",
    dual_axis: "dual_axis",
};

function mountingWord(
    settings: Schemas["PlantParametersOutput"] | null,
    current: Schemas["CapacityRowOutput"] | undefined,
): ExportCell {
    if (settings?.mounting_type) return word(settings.mounting_type);
    const arrays = current?.arrays;
    if (!arrays?.length) return null;
    return word(
        arrays.length > 1
            ? "multiple_arrays"
            : (MOUNT_WORDS[arrays[0]!.mount] ?? "other"),
    );
}

export function plantExport(
    plant: Pick<PlantRef, "id" | "name" | "timezone" | "displayUnits"> & {
        market_code?: Schemas["PlantOutput"]["market_code"];
    },
    location: Pick<Schemas["RegionOutput"], "latitude" | "longitude">,
    settings: Schemas["PlantParametersOutput"] | null,
    capacity: Schemas["CapacityOutput"],
    kind: string,
): ExportFile {
    const current = capacity.rows.find((row) => row.state === "current");
    const { displayUnits } = plant;
    const scaled = (value: number | null | undefined) =>
        recordedCell(value, displayUnits.scale);
    type SettingRow = readonly [field: ExportColumn, value: ExportCell];
    const settingsRows: SettingRow[] = [
        ["plant", plant.name],
        ["latitude", recordedCell(location.latitude)],
        ["longitude", recordedCell(location.longitude)],
        ["time_zone", timeZoneCell(plant.timezone)],
        ["panel_capacity_mwp", scaled(current?.dc_capacity_mw)],
        [
            "inverter_capacity_mw",
            scaled(
                current?.inverter_capacity_mw ?? settings?.inverter_capacity_mw,
            ),
        ],
        ["export_limit_mw", scaled(current?.export_limit_mw)],
        ["meter_point", settings && word(settings.measurement_basis)],
        ["mounting", mountingWord(settings, current)],
        [
            "production_start",
            settings?.production_start
                ? { kind: "day", day: settings.production_start }
                : null,
        ],
        ["eic", plant.market_code?.code || null],
    ];
    return table<SettingRow>(
        plantFilename(plant.name, kind),
        "technical_details",
        [
            ["setting", "text", ([field]) => columnWord(field)],
            ["value", "value", ([, value]) => value],
        ],
        settingsRows,
        displayUnits,
    );
}
