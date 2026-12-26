import {
    exportFilename,
    plantFilename,
    type ColumnKind,
    type ExportCell,
    type ExportColumn,
    type ExportFact,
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
    unscaleDecimal,
    type UnitScale,
} from "./format/number";
import { exportStem, workspaceStem, type ReportIdentity } from "./identity";
import { plantMoment, plantTimestamp } from "./format/time";
import { productionSource, qualityOf } from "./production";
import type { components } from "./schema";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type Column<Row> = readonly [
    name: ExportHeader,
    kind: ColumnKind,
    value: (row: Row) => ExportCell,
];

export type PlantRef = ReportIdentity & {
    id: number;
    timezone: string;
    displayUnits: DisplayUnits;
};

function recordedCell(
    value: number | null | undefined,
    scale: UnitScale = 1,
): ExportCell {
    return value == null
        ? null
        : { kind: "number", value: scaleDecimal(value, scale) };
}

function measuredCell(
    value: number | null | undefined,
    scale: UnitScale,
    roundTo: number,
    decimals = roundTo,
): ExportCell {
    return value == null
        ? null
        : {
              kind: "number",
              value: roundedEnergy(value, scale, roundTo),
              decimals,
          };
}

export type ForecastRow = {
    start: string;
    end: string;
    mean_power_mw?: number | null;
    energy_mwh?: number | null;
    affected_mean_power_mw?: number | null;
    affected_energy_mwh?: number | null;
};

type RetrospectiveRow = Schemas["RetrospectiveIntervalOutput"];

function table<Row>(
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
        ...(facts && facts.length > 0 ? { facts } : {}),
    };
}

const word = (word: ExportWord): ExportText => ({ kind: "word", word });
const columnWord = (column: ExportColumn): ExportText => ({
    kind: "column",
    column,
});

// A time names its offset where the clock alone is unclear: in a repeated hour or across a clock change.
function momentColumns<Row>(
    plant: Pick<PlantRef, "timezone">,
    start: (row: Row) => string | null,
    end: (row: Row) => string | null,
): Column<Row>[] {
    const moment = (at: string | null, other: string | null): ExportCell => {
        const shown = plantMoment(at, plant.timezone);
        if (!shown) return null;
        const { wall, offset, repeated } = shown;
        const across = plantMoment(other, plant.timezone)?.offset ?? offset;
        return {
            kind: "moment",
            wall,
            offset: repeated || across !== offset ? offset : null,
        };
    };
    return [
        ["start", "moment", (row) => moment(start(row), end(row))],
        ["end", "moment", (row) => moment(end(row), start(row))],
    ];
}

// Day files split Date, Start and End so the table fits a phone screen without scrolling.
function dayTimeColumns<Row>(
    plant: Pick<PlantRef, "timezone">,
    start: (row: Row) => string | null,
    end: (row: Row) => string | null,
): Column<Row>[] {
    const clock = (at: string | null, other: string | null): ExportCell => {
        const shown = plantMoment(at, plant.timezone);
        if (!shown) return null;
        const { wall, offset, repeated } = shown;
        const across = plantMoment(other, plant.timezone)?.offset ?? offset;
        return {
            kind: "time",
            clock: wall.slice(11, 16),
            offset: repeated || across !== offset ? offset : null,
        };
    };
    return [
        [
            "date",
            "day",
            (row) => {
                const shown = plantMoment(start(row), plant.timezone);
                return shown
                    ? { kind: "day", day: shown.wall.slice(0, 10) }
                    : null;
            },
        ],
        ["start", "time", (row) => clock(start(row), end(row))],
        ["end", "time", (row) => clock(end(row), start(row))],
    ];
}

function sumComplete(
    values: readonly (number | null | undefined)[],
    complete = true,
): number | null {
    if (!complete || values.length === 0) return null;
    let total = 0;
    for (const value of values) {
        if (value == null || !Number.isFinite(value)) return null;
        total += value;
    }
    return total;
}

// The stored sources the file reader names itself; a source named in an uploaded file stays as it is.
const SOURCE_WORDS: Readonly<Record<string, ExportWord>> = {
    meter: "uploaded",
    operator: "manual",
};

type ProductionRow = {
    interval: Schemas["ProductionIntervalOutput"];
    value: Schemas["ProductionValueOutput"];
};

function savedQuality({ interval, value }: ProductionRow) {
    return (
        interval.observation?.quality ??
        interval.provider_originals.find(
            (original) => original.source_kind === value.source_kind,
        )?.quality ??
        value.quality
    );
}

export function productionExport(
    plant: PlantRef,
    date: string,
    intervals: readonly Schemas["ProductionIntervalOutput"][],
    kind: string,
): ExportFile {
    type Row = ProductionRow;
    const { displayUnits } = plant;
    return table<Row>(
        plantFilename(plant.name, kind, date),
        "production",
        [
            ...momentColumns<Row>(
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
                (row) =>
                    row.value.quality === "mixed"
                        ? word("mixed")
                        : {
                              kind: "label",
                              group: "ObservationQuality",
                              value: qualityOf(savedQuality(row)),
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
            [
                "type",
                "text",
                (row) => ({
                    kind: "label",
                    group: "IncidentKind",
                    value: row.kind,
                }),
            ],
            [
                "status",
                "text",
                (row) => ({
                    kind: "label",
                    group: "IncidentStatus",
                    value: row.status,
                }),
            ],
            ...momentColumns<Row>(
                plant,
                (row) => row.starts_at,
                (row) => row.ends_at,
            ),
            [
                "effect",
                "text",
                (row) => ({
                    kind: "label",
                    group: "OutageEffect",
                    value: row.effect,
                }),
            ],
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
            ["notes", "text", (row) => row.notes],
        ],
        outages,
        displayUnits,
        [
            ["plant", plant.name],
            ["time_zone", plant.timezone],
        ],
    );
}

function energyColumn<Row>(
    name: ExportColumn,
    energy: (row: Row) => number | null | undefined,
    { scale, hourly_decimals }: DisplayUnits,
): Column<Row> {
    return [
        name,
        "number",
        (row) => measuredCell(energy(row), scale, hourly_decimals),
    ];
}

// Over a whole hour the average power is the same figure as the energy.
function powerColumn<Row>(
    name: ExportColumn,
    power: (row: Row) => number | null | undefined,
    { scale, summary_decimals }: DisplayUnits,
    resolutionMinutes: number | null | undefined,
): Column<Row>[] {
    return resolutionMinutes === 15
        ? [
              [
                  name,
                  "number",
                  (row) => measuredCell(power(row), scale, summary_decimals),
              ],
          ]
        : [];
}

type ScenarioStatus = Schemas["OutageScenarioStatusEnum"];

// An estimated scenario holds only declared full outages, so its columns name the full outage.
function forecastValues(
    scenario: ScenarioStatus | null,
    units: DisplayUnits,
    resolutionMinutes: number | null | undefined,
): Column<ForecastRow>[] {
    const energy = (row: ForecastRow) => row.energy_mwh;
    const power = (row: ForecastRow) => row.mean_power_mw;
    if (!scenario)
        return [
            energyColumn("forecast_mwh", energy, units),
            ...powerColumn("power_mw", power, units, resolutionMinutes),
        ];
    const outage = scenario === "unknown_impact" ? "outage" : "full_outage";
    return [
        energyColumn(`without_${outage}_mwh`, energy, units),
        energyColumn(
            `with_${outage}_mwh`,
            (row) => row.affected_energy_mwh,
            units,
        ),
        ...powerColumn(
            `power_without_${outage}_mw`,
            power,
            units,
            resolutionMinutes,
        ),
        ...powerColumn(
            `power_with_${outage}_mw`,
            (row: ForecastRow) => row.affected_mean_power_mw,
            units,
            resolutionMinutes,
        ),
    ];
}

// ISO 8601 basic form on the plant's wall clock, such as 20261110T1700.
function fileTime(value: string | undefined, timeZone: string): string {
    return (
        plantTimestamp(value, timeZone)?.slice(0, 16).replaceAll(/[-:]/g, "") ??
        ""
    );
}

function workspacePlantFilename(
    plant: PlantRef,
    kind: string,
    ...dates: string[]
) {
    return exportFilename(exportStem(plant), ...dates, kind);
}

export function forecastExport(
    plant: PlantRef,
    date: string | undefined,
    rows: readonly ForecastRow[],
    {
        scenario,
        file,
        madeAt,
        resolutionMinutes,
        complete = true,
        dayTotalMwh,
        affectedComplete = complete,
        affectedDayTotalMwh,
    }: {
        scenario: ScenarioStatus | null;
        file: string;
        madeAt?: string;
        resolutionMinutes?: number | null;
        complete?: boolean;
        dayTotalMwh?: number | null;
        affectedComplete?: boolean;
        affectedDayTotalMwh?: number | null;
    },
): ExportFile {
    const { displayUnits } = plant;
    const facts: ExportFact[] = [["plant", plant.name]];
    if (date) facts.push(["date", { kind: "day", day: date }]);
    const baseSum = sumComplete(
        rows.map((row) => row.energy_mwh),
        complete,
    );
    const baseTotal = baseSum === null ? null : (dayTotalMwh ?? baseSum);
    if (!scenario) {
        if (baseTotal !== null)
            facts.push([
                "day_total",
                measuredCell(
                    baseTotal,
                    displayUnits.scale,
                    displayUnits.summary_decimals,
                ),
            ]);
    } else {
        const outage = scenario === "unknown_impact" ? "outage" : "full_outage";
        if (baseTotal !== null)
            facts.push([
                `day_total_without_${outage}`,
                measuredCell(
                    baseTotal,
                    displayUnits.scale,
                    displayUnits.summary_decimals,
                ),
            ]);
        const affectedSum = sumComplete(
            rows.map((row) => row.affected_energy_mwh),
            affectedComplete,
        );
        const affectedTotal =
            affectedSum === null ? null : (affectedDayTotalMwh ?? affectedSum);
        if (affectedTotal !== null)
            facts.push([
                `day_total_with_${outage}`,
                measuredCell(
                    affectedTotal,
                    displayUnits.scale,
                    displayUnits.summary_decimals,
                ),
            ]);
    }
    facts.push(["time_zone", plant.timezone]);
    const made = plantMoment(madeAt, plant.timezone);
    if (made)
        facts.push([
            "made_at",
            { kind: "moment", wall: made.wall, offset: null },
        ]);

    return table<ForecastRow>(
        workspacePlantFilename(
            plant,
            file,
            date ?? "",
            fileTime(madeAt, plant.timezone),
        ),
        "forecast",
        [
            ...dayTimeColumns<ForecastRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            ...forecastValues(scenario, displayUnits, resolutionMinutes),
        ],
        rows,
        displayUnits,
        facts,
    );
}

export type HourEnergy = {
    start: string;
    end: string;
    energy_mwh: number | null;
    without_outage_mwh: number | null;
    sunlit: boolean;
};

export type PlantHours = {
    name: string;
    displayUnits: DisplayUnits;
    hours: readonly HourEnergy[] | "no_forecast" | "unreadable_forecast";
    provisional?: boolean;
};

type EnergyCell = { kind: "number"; value: number; decimals: number };

// Each figure keeps the rounding of its own plant's page, also when the file's unit is another.
function energyCell(
    value: number,
    { scale, hourly_decimals: decimals }: DisplayUnits,
    file: DisplayUnits,
): EnergyCell {
    const rounded = roundedEnergy(value, scale, decimals);
    return scale === file.scale
        ? { kind: "number", value: rounded, decimals }
        : {
              kind: "number",
              value: unscaleDecimal(rounded, scale),
              decimals: decimals + 3,
          };
}

// One plant left out would make the sum pass for the whole, so it is then missing too.
function summedCell(cells: readonly (EnergyCell | ExportText)[]): ExportCell {
    const energies = cells.filter((cell) => cell.kind === "number");
    if (energies.length < cells.length) return null;
    const decimals = Math.max(...energies.map((cell) => cell.decimals));
    const sum = energies.reduce((total, { value }) => total + value, 0);
    return { kind: "number", value: roundedEnergy(sum, 1, decimals), decimals };
}

/**
 * The hours in which any of the plants has sun, with a column for each plant and one for their sum. As in the forecast
 * email, no first or last hour reads 0 at every plant; one that an outage brings to 0 stays.
 */
export function plantsForecastExport(
    workspace: Pick<PlantRef, "tenantId" | "workspaceName" | "timezone">,
    date: string,
    plants: readonly PlantHours[],
    file: string,
): ExportFile {
    type Row = Pick<HourEnergy, "start" | "end"> & {
        cells: (EnergyCell | ExportText)[];
    };
    const units = (
        plants.find(({ displayUnits }) => displayUnits.scale === 1) ??
        plants[0]!
    ).displayUnits;
    const forecasts = plants.map(({ hours }) =>
        typeof hours === "string"
            ? new Map<string, HourEnergy>()
            : new Map(hours.map((hour) => [hour.start, hour])),
    );
    const sunlit = new Map(
        forecasts
            .flatMap((hours) => [...hours.values()])
            .filter((hour) => hour.sunlit)
            .map((hour) => [hour.start, hour]),
    );
    const isListed = ({ start }: HourEnergy) =>
        plants.some(({ hours, displayUnits }, index) => {
            if (typeof hours === "string") return false;
            const energy = forecasts[index]!.get(start)?.without_outage_mwh;
            return (
                energy == null ||
                energyCell(energy, displayUnits, units).value !== 0
            );
        });
    const byTime = [...sunlit.values()].sort(
        (a, b) => Date.parse(a.start) - Date.parse(b.start),
    );
    const first = Math.max(0, byTime.findIndex(isListed));
    const last = byTime.findLastIndex(isListed);
    const listed = byTime.slice(first, last < 0 ? undefined : last + 1);
    const rows = listed.map(({ start, end }): Row => ({
        start,
        end,
        cells: plants.map(({ hours, displayUnits }, index) => {
            const energy = forecasts[index]!.get(start)?.energy_mwh;
            return energy == null
                ? word(typeof hours === "string" ? hours : "no_forecast")
                : energyCell(energy, displayUnits, units);
        }),
    }));
    const provisional = plants.some((item) => item.provisional);
    const facts: ExportFact[] = [
        ["workspace", workspace.workspaceName],
        ["date", { kind: "day", day: date }],
        ["time_zone", workspace.timezone],
    ];
    let combinedMwh = 0;
    let allComplete = plants.length > 0 && listed.length > 0;
    for (const [index, item] of plants.entries()) {
        if (typeof item.hours === "string" || listed.length === 0) {
            allComplete = false;
            continue;
        }
        const plantSum = sumComplete(
            listed.map(({ start }) => forecasts[index]!.get(start)?.energy_mwh),
        );
        if (plantSum === null) {
            allComplete = false;
            continue;
        }
        combinedMwh += plantSum;
        const decimals =
            item.displayUnits.scale === units.scale
                ? item.displayUnits.summary_decimals
                : item.displayUnits.summary_decimals + 3;
        facts.push([
            { plant: item.name },
            measuredCell(plantSum, units.scale, decimals),
        ]);
    }
    if (allComplete)
        facts.push([
            provisional ? "all_plants_provisional_total" : "all_plants_total",
            measuredCell(combinedMwh, units.scale, units.summary_decimals),
        ]);

    return table<Row>(
        exportFilename(workspaceStem(workspace), date, file),
        "all_plants",
        [
            ...dayTimeColumns<Row>(
                workspace,
                (row) => row.start,
                (row) => row.end,
            ),
            ...plants.map(({ name }, index): Column<Row> => [
                { plant: name },
                "number",
                (row) => row.cells[index]!,
            ]),
            [
                provisional ? "all_plants_provisional_mwh" : "all_plants_mwh",
                "number",
                (row) => summedCell(row.cells),
            ],
        ],
        rows,
        units,
        facts,
    );
}

export function retrospectiveExport(
    plant: PlantRef,
    date: string,
    rows: readonly RetrospectiveRow[],
    file: string,
    resolutionMinutes?: number | null,
    {
        complete = true,
        dayTotalMwh,
    }: { complete?: boolean; dayTotalMwh?: number | null } = {},
): ExportFile {
    const { displayUnits } = plant;
    const rawSum = sumComplete(
        rows.map((row) => row.energy_mwh),
        complete,
    );
    const totalMwh = rawSum === null ? null : (dayTotalMwh ?? rawSum);
    const facts: ExportFact[] = [
        ["plant", plant.name],
        ["date", { kind: "day", day: date }],
    ];
    if (totalMwh !== null)
        facts.push([
            "day_total",
            measuredCell(
                totalMwh,
                displayUnits.scale,
                displayUnits.summary_decimals,
            ),
        ]);
    facts.push(
        ["time_zone", plant.timezone],
        ["note", word("retrospective_note")],
    );

    return table<RetrospectiveRow>(
        workspacePlantFilename(plant, file, date),
        "model_forecast",
        [
            ...dayTimeColumns<RetrospectiveRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            energyColumn(
                "model_forecast_mwh",
                (row) => row.energy_mwh,
                displayUnits,
            ),
            ...powerColumn(
                "power_mw",
                (row: RetrospectiveRow) => row.mean_power_mw,
                displayUnits,
                resolutionMinutes,
            ),
        ],
        rows,
        displayUnits,
        facts,
    );
}

function mountingWord(
    settings: Schemas["PlantParametersOutput"] | null,
    current: Schemas["CapacityRowOutput"] | undefined,
): ExportCell {
    if (settings?.mounting_type) return word(settings.mounting_type);
    const arrays = current?.arrays;
    if (!arrays || arrays.length === 0) return null;
    if (arrays.length > 1) return word("multiple_arrays");
    const mount = arrays[0]!.mount;
    if (mount === "single_axis") return word("tracking");
    if (mount === "fixed") return word("fixed");
    if (mount === "dual_axis") return word("dual_axis");
    return word("other");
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
    type SettingRow = readonly [field: ExportColumn, value: ExportCell];
    const settingsRows: SettingRow[] = [
        ["plant", plant.name],
        ["latitude", recordedCell(location.latitude)],
        ["longitude", recordedCell(location.longitude)],
        ["time_zone", plant.timezone],
        [
            "panel_capacity_mwp",
            recordedCell(current?.dc_capacity_mw, displayUnits.scale),
        ],
        [
            "inverter_capacity_mw",
            recordedCell(
                current?.inverter_capacity_mw ?? settings?.inverter_capacity_mw,
                displayUnits.scale,
            ),
        ],
        [
            "export_limit_mw",
            recordedCell(current?.export_limit_mw, displayUnits.scale),
        ],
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
