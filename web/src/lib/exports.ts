import {
    exportFilename,
    plantFilename,
    type ExportCell,
    type ExportColumn,
    type ExportFile,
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
import { plantMoment, plantTimestamp } from "./format/time";
import { productionSource, qualityOf, storedSource } from "./production";
import type { components } from "./schema";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type Column<Row> = readonly [
    name: ExportColumn,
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
    columns: readonly Column<Row>[],
    rows: readonly Row[],
    units: ExportUnits,
): ExportFile {
    return {
        filename,
        header: columns.map(([name]) => name),
        rows: rows.map((row) => columns.map(([, value]) => value(row))),
        units,
    };
}

const word = (word: ExportWord): ExportText => ({ kind: "word", word });

// A time names its offset where the clock alone is unclear: in a repeated hour or across a clock change.
function timeColumns<Row>(
    plant: PlantRef,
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
        ["start", (row) => moment(start(row), end(row))],
        ["end", (row) => moment(end(row), start(row))],
    ];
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
        [
            ...timeColumns<Row>(
                plant,
                (row) => row.interval.starts_at,
                (row) => row.interval.ends_at,
            ),
            [
                displayUnits.energy === "kWh" ? "actual_kwh" : "actual_mwh",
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
                ({ interval }) => {
                    const stored = storedSource(interval);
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
        [
            ["title", (row) => row.title],
            [
                "type",
                (row) => ({
                    kind: "label",
                    group: "IncidentKind",
                    value: row.kind,
                }),
            ],
            [
                "status",
                (row) => ({
                    kind: "label",
                    group: "IncidentStatus",
                    value: row.status,
                }),
            ],
            ...timeColumns<Row>(
                plant,
                (row) => row.starts_at,
                (row) => row.ends_at,
            ),
            [
                "effect",
                (row) => ({
                    kind: "label",
                    group: "OutageEffect",
                    value: row.effect,
                }),
            ],
            ["stations_out", (row) => row.stations_out.join(", ") || null],
            [
                "panels_in_service_mw",
                (row) => recordedCell(row.available_dc_mw, displayUnits.scale),
            ],
            ["notes", (row) => row.notes],
        ],
        outages,
        displayUnits,
    );
}

function energyColumn<Row>(
    name: ExportColumn,
    energy: (row: Row) => number | null | undefined,
    { scale, hourly_decimals }: DisplayUnits,
): Column<Row> {
    return [name, (row) => measuredCell(energy(row), scale, hourly_decimals)];
}

// Over a whole hour the average power is the same figure as the energy.
function powerColumn<Row>(
    name: ExportColumn,
    power: (row: Row) => number | null | undefined,
    { scale, summary_decimals }: DisplayUnits,
    resolutionMinutes: number | null | undefined,
): Column<Row>[] {
    return resolutionMinutes === 15
        ? [[name, (row) => measuredCell(power(row), scale, summary_decimals)]]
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
        fetchedAt,
        updatedAt,
        resolutionMinutes,
    }: {
        scenario: ScenarioStatus | null;
        file: string;
        fetchedAt?: string;
        updatedAt?: string;
        resolutionMinutes?: number | null;
    },
): ExportFile {
    const { displayUnits } = plant;
    return table<ForecastRow>(
        workspacePlantFilename(
            plant,
            file,
            date ?? "",
            fileTime(fetchedAt, plant.timezone),
            fileTime(updatedAt, plant.timezone),
        ),
        [
            ...timeColumns<ForecastRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            ...forecastValues(scenario, displayUnits, resolutionMinutes),
        ],
        rows,
        displayUnits,
    );
}

export function retrospectiveExport(
    plant: PlantRef,
    date: string,
    rows: readonly RetrospectiveRow[],
    file: string,
    resolutionMinutes?: number | null,
): ExportFile {
    const { displayUnits } = plant;
    return table<RetrospectiveRow>(
        workspacePlantFilename(plant, file, date),
        [
            ...timeColumns<RetrospectiveRow>(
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
    return table<null>(
        plantFilename(plant.name, kind),
        [
            ["plant", () => plant.name],
            ["latitude", () => recordedCell(location.latitude)],
            ["longitude", () => recordedCell(location.longitude)],
            ["time_zone", () => plant.timezone],
            [
                "panel_capacity_mwp",
                () => recordedCell(current?.dc_capacity_mw, displayUnits.scale),
            ],
            [
                "inverter_capacity_mw",
                () =>
                    recordedCell(
                        current?.inverter_capacity_mw ??
                            settings?.inverter_capacity_mw,
                        displayUnits.scale,
                    ),
            ],
            [
                "export_limit_mw",
                () =>
                    recordedCell(current?.export_limit_mw, displayUnits.scale),
            ],
            ["meter_point", () => settings && word(settings.measurement_basis)],
            ["mounting", () => mountingWord(settings, current)],
            [
                "production_start",
                () =>
                    settings?.production_start
                        ? { kind: "day", day: settings.production_start }
                        : null,
            ],
            ["eic", () => plant.market_code?.code || null],
        ],
        [null],
        displayUnits,
    );
}
