import {
    csvFilename,
    plantFilename,
    type CsvCell,
    type CsvColumn,
    type CsvExport,
    type CsvText,
    type CsvUnits,
    type CsvWord,
} from "./csv";
import {
    formatFileEnergy,
    scaleDecimal,
    storageEnergyDecimals,
    type UnitScale,
} from "./format/number";
import { exportStem, type ReportIdentity } from "./identity";
import { plantTimestamp } from "./format/time";
import { productionSource, qualityOf } from "./production";
import type { components } from "./schema";

export type { CsvExport } from "./csv";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type Column<Row> = readonly [name: CsvColumn, value: (row: Row) => CsvCell];

// Times are written on the plant's wall clock with their offset.
export type PlantRef = ReportIdentity & {
    id: number;
    timezone: string;
    displayUnits: DisplayUnits;
};

function scaleOpt(
    value: number | null | undefined,
    scale: UnitScale,
): number | null {
    return value == null ? null : scaleDecimal(value, scale);
}

function energyCell(
    value: number | null | undefined,
    scale: UnitScale,
    decimals: number,
): CsvCell {
    if (value == null) return null;
    const text = formatFileEnergy(value, scale, decimals);
    return text === "" ? null : { kind: "number", text };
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
    units: CsvUnits,
): CsvExport {
    return {
        filename,
        header: columns.map(([name]) => name),
        rows: rows.map((row) => columns.map(([, value]) => value(row))),
        units,
    };
}

const word = (word: CsvWord): CsvText => ({ kind: "word", word });

function plantColumn<Row>(plant: Pick<PlantRef, "name">): Column<Row> {
    return ["plant", () => plant.name];
}

function timeColumns<Row>(
    plant: PlantRef,
    start: (row: Row) => string | null,
    end: (row: Row) => string | null,
): Column<Row>[] {
    return [
        ["start", (row) => plantTimestamp(start(row), plant.timezone)],
        ["end", (row) => plantTimestamp(end(row), plant.timezone)],
    ];
}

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
): CsvExport {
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
                (row) =>
                    energyCell(
                        row.value.energy_mwh,
                        displayUnits.scale,
                        storageEnergyDecimals(displayUnits.scale),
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
                ({ interval }) =>
                    interval.observation
                        ? interval.observation.source
                        : word(productionSource(interval)),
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
): CsvExport {
    type Row = Schemas["IncidentOutput"];
    const { displayUnits } = plant;
    return table<Row>(
        plantFilename(plant.name, kind),
        [
            plantColumn(plant),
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
            ["stations_out", (row) => row.stations_out.join(" ") || null],
            [
                "panels_in_service_mw",
                (row) => scaleOpt(row.available_dc_mw, displayUnits.scale),
            ],
            ["notes", (row) => row.notes],
        ],
        outages,
        displayUnits,
    );
}

type ScenarioStatus = Schemas["OutageScenarioStatusEnum"];

// An estimated scenario holds only declared full outages, so its columns name the full outage.
function forecastValues(
    scenario: ScenarioStatus | null,
    displayUnits: DisplayUnits,
    resolutionMinutes?: number | null,
): Column<ForecastRow>[] {
    const {
        scale,
        hourly_decimals: decimals,
        summary_decimals: powerDecimals,
    } = displayUnits;
    const powerCell = (value: number | null | undefined): CsvCell =>
        resolutionMinutes === 15
            ? energyCell(value, scale, powerDecimals)
            : scaleOpt(value, scale);
    if (!scenario)
        return [
            [
                "forecast_mwh",
                (row) => energyCell(row.energy_mwh, scale, decimals),
            ],
            ["power_mw", (row) => powerCell(row.mean_power_mw)],
        ];
    const outage = scenario === "unknown_impact" ? "outage" : "full_outage";
    return [
        [
            `without_${outage}_mwh`,
            (row) => energyCell(row.energy_mwh, scale, decimals),
        ],
        [
            `with_${outage}_mwh`,
            (row) => energyCell(row.affected_energy_mwh, scale, decimals),
        ],
        [`power_without_${outage}_mw`, (row) => powerCell(row.mean_power_mw)],
        [
            `power_with_${outage}_mw`,
            (row) => powerCell(row.affected_mean_power_mw),
        ],
    ];
}

// ISO 8601 basic form on the plant's wall clock, such as 20261110T1700.
function fileTime(value: string | undefined, timeZone: string): string {
    return (
        plantTimestamp(value, timeZone)?.slice(0, 16).replaceAll(/[-:]/g, "") ??
        ""
    );
}

type Basis = Schemas["ForecastDayBasisOutput"];

function workspacePlantFilename(
    plant: PlantRef,
    kind: string,
    ...dates: string[]
) {
    return csvFilename(exportStem(plant), ...dates, kind);
}

function identityColumns(plant: PlantRef): Column<unknown>[] {
    return [
        [
            "workspace",
            () => ({
                kind: "identity",
                column: "workspace",
                name: plant.workspaceName,
                id: plant.tenantId,
            }),
        ],
        [
            "plant",
            () => ({
                kind: "identity",
                column: "plant",
                name: plant.name,
                id: plant.regionId,
            }),
        ],
    ];
}

function basisColumns(
    plant: PlantRef,
    basis?: Basis | null,
): Column<unknown>[] {
    const { scale } = plant.displayUnits;
    return [
        [
            "panel_capacity_mwp",
            () => scaleOpt(basis?.panel_capacity_mwp, scale),
        ],
        ["power_limit_mw", () => scaleOpt(basis?.limit_mw, scale)],
        [
            "limit_basis",
            () => (basis?.limit_kind ? word(basis.limit_kind) : null),
        ],
        ["meter_point", () => (basis ? word(basis.measurement_basis) : null)],
        ["history_from", () => basis?.history_from ?? null],
        ["history_through", () => basis?.history_through ?? null],
        ["measured_history_days", () => basis?.meter_days ?? null],
    ];
}

export function forecastExport(
    plant: PlantRef,
    forecast: { date?: string; forecast_basis?: Basis | null },
    rows: readonly ForecastRow[],
    {
        scenario,
        file,
        fetchedAt,
        resolutionMinutes,
    }: {
        scenario: ScenarioStatus | null;
        file: string;
        fetchedAt?: string;
        resolutionMinutes?: number | null;
    },
): CsvExport {
    const { displayUnits } = plant;
    return table<ForecastRow>(
        workspacePlantFilename(
            plant,
            file,
            forecast.date ?? "",
            fileTime(fetchedAt, plant.timezone),
        ),
        [
            ...identityColumns(plant),
            ...timeColumns<ForecastRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            ...forecastValues(scenario, displayUnits, resolutionMinutes),
            ...basisColumns(plant, forecast.forecast_basis),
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
    basis: Basis | null,
    resolutionMinutes?: number | null,
): CsvExport {
    const { displayUnits } = plant;
    return table<RetrospectiveRow>(
        workspacePlantFilename(plant, file, date),
        [
            ...identityColumns(plant),
            ...timeColumns<RetrospectiveRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            [
                "model_forecast_mwh",
                (row) =>
                    energyCell(
                        row.energy_mwh,
                        displayUnits.scale,
                        displayUnits.hourly_decimals,
                    ),
            ],
            [
                "power_mw",
                (row) =>
                    resolutionMinutes === 15
                        ? energyCell(
                              row.mean_power_mw,
                              displayUnits.scale,
                              displayUnits.summary_decimals,
                          )
                        : scaleOpt(row.mean_power_mw, displayUnits.scale),
            ],
            ...basisColumns(plant, basis),
            [
                "settings_assumed",
                () =>
                    basis?.configuration_assumed == null
                        ? null
                        : word(basis.configuration_assumed ? "yes" : "no"),
            ],
        ],
        rows,
        displayUnits,
    );
}

function mountingWord(
    settings: Schemas["PlantParametersOutput"] | null,
    current: Schemas["CapacityRowOutput"] | undefined,
): CsvCell {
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
): CsvExport {
    const current = capacity.rows.find((row) => row.state === "current");
    const { displayUnits } = plant;
    return table<null>(
        plantFilename(plant.name, kind),
        [
            plantColumn(plant),
            ["latitude", () => location.latitude],
            ["longitude", () => location.longitude],
            ["time_zone", () => plant.timezone],
            [
                "panel_capacity_mwp",
                () => scaleOpt(current?.dc_capacity_mw, displayUnits.scale),
            ],
            [
                "inverter_capacity_mw",
                () =>
                    scaleOpt(
                        current?.inverter_capacity_mw ??
                            settings?.inverter_capacity_mw,
                        displayUnits.scale,
                    ),
            ],
            [
                "export_limit_mw",
                () => scaleOpt(current?.export_limit_mw, displayUnits.scale),
            ],
            ["meter_point", () => settings && word(settings.measurement_basis)],
            ["mounting", () => mountingWord(settings, current)],
            ["production_start", () => settings?.production_start ?? null],
            ["eic", () => plant.market_code?.code || null],
        ],
        [null],
        displayUnits,
    );
}
