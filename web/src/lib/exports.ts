import {
    plantFilename,
    type CsvCell,
    type CsvColumn,
    type CsvExport,
    type CsvText,
    type CsvUnits,
    type CsvWord,
} from "./csv";
import { scaleDecimal, type UnitScale } from "./format/number";
import { plantTimestamp } from "./format/time";
import { productionSource, qualityOf } from "./production";
import type { components } from "./schema";

export type { CsvExport } from "./csv";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type Column<Row> = readonly [name: CsvColumn, value: (row: Row) => CsvCell];

// Times are written on the plant's wall clock with their offset.
export type PlantRef = {
    id: number;
    name: string;
    timezone: string;
    displayUnits: DisplayUnits;
};

function scaleOpt(
    value: number | null | undefined,
    scale: UnitScale,
): number | null {
    return value == null ? null : scaleDecimal(value, scale);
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

function plantColumn<Row>(plant: PlantRef): Column<Row> {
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
                (row) => scaleDecimal(row.value.energy_mwh, displayUnits.scale),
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
    scale: UnitScale,
): Column<ForecastRow>[] {
    if (!scenario)
        return [
            ["forecast_mwh", (row) => scaleOpt(row.energy_mwh, scale)],
            ["power_mw", (row) => scaleOpt(row.mean_power_mw, scale)],
        ];
    const outage = scenario === "estimated" ? "full_outage" : "outage";
    return [
        [`without_${outage}_mwh`, (row) => scaleOpt(row.energy_mwh, scale)],
        [
            `with_${outage}_mwh`,
            (row) => scaleOpt(row.affected_energy_mwh, scale),
        ],
        [
            `power_without_${outage}_mw`,
            (row) => scaleOpt(row.mean_power_mw, scale),
        ],
        [
            `power_with_${outage}_mw`,
            (row) => scaleOpt(row.affected_mean_power_mw, scale),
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

export function forecastExport(
    plant: PlantRef,
    forecast: { date?: string },
    rows: readonly ForecastRow[],
    {
        scenario,
        file,
        fetchedAt,
    }: { scenario: ScenarioStatus | null; file: string; fetchedAt?: string },
): CsvExport {
    const { displayUnits } = plant;
    return table<ForecastRow>(
        plantFilename(
            plant.name,
            file,
            forecast.date ?? "",
            fileTime(fetchedAt, plant.timezone),
        ),
        [
            plantColumn(plant),
            ...timeColumns<ForecastRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            ...forecastValues(scenario, displayUnits.scale),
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
): CsvExport {
    const { displayUnits } = plant;
    return table<RetrospectiveRow>(
        plantFilename(plant.name, file, date),
        [
            plantColumn(plant),
            ...timeColumns<RetrospectiveRow>(
                plant,
                (row) => row.start,
                (row) => row.end,
            ),
            [
                "model_forecast_mwh",
                (row) => scaleOpt(row.energy_mwh, displayUnits.scale),
            ],
            [
                "power_mw",
                (row) => scaleOpt(row.mean_power_mw, displayUnits.scale),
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
    plant: PlantRef & {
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
