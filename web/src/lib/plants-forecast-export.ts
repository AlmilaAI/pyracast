import {
    exportFilename,
    type ExportBasis,
    type ExportCell,
    type ExportFact,
    type ExportFile,
    type ExportText,
} from "./export-file";
import {
    dayTimeColumns,
    dayTotalOf,
    measuredCell,
    table,
    timeZoneCell,
    word,
    type Column,
    type DisplayUnits,
    type HourEnergy,
    type PlantRef,
} from "./exports";
import { roundedEnergy, unscaleDecimal } from "./format/number";
import { workspaceStem } from "./identity";

export type PlantHours = {
    name: string;
    displayUnits: DisplayUnits;
    measurementBasis: ExportBasis | null;
    hours: readonly HourEnergy[] | "no_forecast" | "unreadable_forecast";
    dayTotalMwh?: number | null;
    provisional?: boolean;
    previous?: boolean;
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

const MEASUREMENT_BASES: readonly ExportBasis[] = [
    "net_export",
    "ac_generation",
];

type PlantSummaryEntry = {
    index: number;
    item: PlantHours;
    total: number | null;
    decimals: number;
};

function totalMarks(plants: readonly PlantHours[]) {
    const provisional = plants.some((item) => item.provisional);
    const previous = plants.some((item) => item.previous);
    // The sum says what any of its columns says.
    return `${provisional ? "provisional_" : ""}${previous ? "previous_" : ""}` as const;
}

function summarizePlantGroup(entries: readonly PlantSummaryEntry[]) {
    let combinedMwh = 0;
    let totalDecimals = 0;
    let complete = entries.length > 0;
    for (const entry of entries) {
        if (entry.total === null) {
            complete = false;
            continue;
        }
        combinedMwh += entry.total;
        totalDecimals = Math.max(totalDecimals, entry.decimals);
    }
    return { complete, combinedMwh, totalDecimals };
}

/**
 * The hours in which any of the plants has sun, with a column for each plant and total column(s)
 * kept separate whenever measurement bases differ. As in the forecast email, no first or last hour
 * reads 0 at every plant; one that an outage brings to 0 stays.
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
            const hour = forecasts[index]!.get(start);
            return (
                hour?.energy_mwh == null ||
                hour.without_outage_mwh == null ||
                energyCell(hour.without_outage_mwh, displayUnits, units)
                    .value !== 0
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
    const entries: PlantSummaryEntry[] = plants.map((item, index) => {
        const total =
            typeof item.hours === "string"
                ? null
                : item.dayTotalMwh !== undefined
                  ? item.dayTotalMwh
                  : dayTotalOf(
                        listed.map(
                            ({ start }) =>
                                forecasts[index]!.get(start)?.energy_mwh,
                        ),
                        listed.length > 0,
                    );
        const decimals =
            item.displayUnits.scale === units.scale
                ? item.displayUnits.summary_decimals
                : item.displayUnits.summary_decimals + 3;
        return { index, item, total, decimals };
    });
    const knownBases = MEASUREMENT_BASES.filter((basis) =>
        plants.some((item) => item.measurementBasis === basis),
    );
    const hasUnknownBasis = plants.some(
        (item) =>
            item.measurementBasis !== "net_export" &&
            item.measurementBasis !== "ac_generation",
    );
    const mixedBasis = knownBases.length > 1;
    const uncertainBasis = hasUnknownBasis;
    const showPlantBasis =
        mixedBasis || (knownBases.length > 0 && hasUnknownBasis);
    const plantLabel = (item: PlantHours) =>
        showPlantBasis && item.measurementBasis
            ? { plant: item.name, basis: item.measurementBasis }
            : { plant: item.name };

    const facts: ExportFact[] = [
        ["workspace", workspace.workspaceName],
        ["date", { kind: "day", day: date }],
        ["time_zone", timeZoneCell(workspace.timezone, { date })],
    ];
    for (const { item, total, decimals } of entries) {
        if (total === null) continue;
        facts.push([
            plantLabel(item),
            measuredCell(total, units.scale, decimals),
        ]);
    }

    const totalColumns: Column<Row>[] = [];
    if (mixedBasis) {
        for (const basis of knownBases) {
            const subset = entries.filter(
                ({ item }) => item.measurementBasis === basis,
            );
            const columnKey =
                `all_plants_${totalMarks(subset.map(({ item }) => item))}mwh` as const;
            const header = { basis, column: columnKey };
            totalColumns.push([
                header,
                "number",
                (row) =>
                    uncertainBasis
                        ? null
                        : summedCell(
                              subset.map(({ index }) => row.cells[index]!),
                          ),
            ]);
            if (!uncertainBasis) {
                const { complete, combinedMwh, totalDecimals } =
                    summarizePlantGroup(subset);
                if (complete)
                    facts.push([
                        header,
                        measuredCell(combinedMwh, units.scale, totalDecimals),
                    ]);
            }
        }
    } else {
        const marks = totalMarks(plants);
        const totalColumn = `all_plants_${marks}mwh` as const;
        const totalFact = `all_plants_${marks}total` as const;
        totalColumns.push([
            totalColumn,
            "number",
            (row) => (uncertainBasis ? null : summedCell(row.cells)),
        ]);
        if (!uncertainBasis) {
            const { complete, combinedMwh, totalDecimals } =
                summarizePlantGroup(entries);
            if (complete)
                facts.push([
                    totalFact,
                    measuredCell(combinedMwh, units.scale, totalDecimals),
                ]);
        }
    }

    return table<Row>(
        exportFilename(workspaceStem(workspace), date, file),
        "all_plants",
        [
            ...dayTimeColumns<Row>(
                workspace,
                (r) => r.start,
                (r) => r.end,
            ),
            ...plants.map((item, index): Column<Row> => [
                plantLabel(item),
                "number",
                (row) => row.cells[index]!,
            ]),
            ...totalColumns,
        ],
        rows,
        units,
        facts,
    );
}
