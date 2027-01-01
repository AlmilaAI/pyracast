import {
    type DayTotal,
    dayTotal,
    forecastCoverage,
} from "@/features/forecast/day-forecast";

import {
    forecastGroups,
    keepForecastEdge,
    listedForecastHours,
} from "@/lib/forecast-groups";
import { localDayBoundsMs } from "@/lib/intervals";
import type { ExportBasis } from "@/lib/export-file";
import type { Forecast, Site, Plant } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";

const isRecomputing = (
    { data, error }: TurnRead<Forecast>,
    stalled: boolean,
): boolean =>
    !stalled &&
    !error &&
    data?.forecast_update?.state === "updating" &&
    !data.forecast_update.late;

/**
 * Whether a plant's figures are still waited for or known to be superseded. `stalled`: nothing is read
 * again, offline or while the plant list cannot be read, so nothing is worth waiting for.
 */
function tomorrowReadState(
    read: TurnRead<Forecast>,
    stalled: boolean,
): "waiting" | "superseded" | "settled" {
    const { data, error, outdated } = read;
    if (!data) return error ? "settled" : "waiting";
    if (!error && !stalled && (outdated || isRecomputing(read, stalled)))
        return "waiting";
    const update = data.forecast_update?.state;
    return error || outdated || update === "updating" || update === "failed"
        ? "superseded"
        : "settled";
}

type RunningSite = Site & { plant: Plant };

function validBasis(value: string | null | undefined): ExportBasis | null {
    return value === "net_export" || value === "ac_generation" ? value : null;
}

function plantFallbackBasis(site: RunningSite): ExportBasis | null {
    return (
        validBasis(site.plant.current_configuration?.measurement_basis) ??
        validBasis(site.plant.parameters?.measurement_basis) ??
        null
    );
}

function resultConfigBasis(data: Forecast): {
    basis: ExportBasis | null;
    conflict: boolean;
    configId: number | null;
} {
    const scenarioConfig = data.outage_scenario?.result?.configuration;
    const resultConfig = data.result?.configuration;
    const scenarioBasis = validBasis(scenarioConfig?.measurement_basis);
    const resultBasis = validBasis(resultConfig?.measurement_basis);
    const configIds = new Set(
        [scenarioConfig?.id, resultConfig?.id, data.configuration_id].filter(
            (id): id is number => id != null,
        ),
    );
    if (
        configIds.size > 1 ||
        (scenarioBasis && resultBasis && scenarioBasis !== resultBasis)
    ) {
        return { basis: null, conflict: true, configId: null };
    }
    const [configId = null] = configIds;
    return {
        basis: scenarioBasis ?? resultBasis,
        conflict: false,
        configId,
    };
}

function hasPreviousConfigFlag(data: Forecast): boolean {
    return (
        Boolean(
            data.result?.quality_flags?.includes("previous_configuration"),
        ) ||
        Boolean(
            data.outage_scenario?.result?.quality_flags?.includes(
                "previous_configuration",
            ),
        )
    );
}

// A forecast carrying figures keeps the measurement basis it was calculated on; never adopt a newer configuration's basis.
function measurementBasisOf(
    site: RunningSite,
    read: TurnRead<Forecast> | undefined,
    hasFigures: boolean,
): ExportBasis | null {
    const data = read?.data;
    if (!hasFigures || !data) return plantFallbackBasis(site);
    const fromForecastBasis = validBasis(
        data.forecast_basis?.measurement_basis,
    );
    if (fromForecastBasis) return fromForecastBasis;

    const { basis, conflict, configId } = resultConfigBasis(data);
    if (conflict) return null;
    if (basis) return basis;
    if (hasPreviousConfigFlag(data)) return null;
    if (configId !== null) {
        const current = site.plant.current_configuration;
        return current && current.id === configId
            ? validBasis(current.measurement_basis)
            : null;
    }
    return plantFallbackBasis(site);
}

type TomorrowPlant = {
    site: RunningSite;
    date: string;
    timezone: string;
    period: readonly [number, number];
    total: DayTotal;
    read?: TurnRead<Forecast>;
    kind: DayTotal["kind"] | "waiting" | "unreadable";
    dayTotalMwh: number | null;
    previous: boolean;
    provisionalRecordDays: number | null;
    measurementBasis: ExportBasis | null;
};

export type TomorrowSnapshot = {
    locale: string;
    plants: TomorrowPlant[];
    bySite: ReadonlyMap<number, TomorrowPlant>;
    waiting: boolean;
    recomputing: boolean;
    stalled: boolean;
};

export function totalLimits(plants: TomorrowPlant[]) {
    const { groups, mixed, unknown } = forecastGroups(plants);
    if (unknown) return ["noPortfolioTotal"] as const;
    const sun = new Set<number>();
    const covered = plants.map(({ read, period, kind }) => {
        if (!read?.data || (kind !== "total" && kind !== "incomplete"))
            return null;
        const complete = new Map<number, number | null>();
        for (const hour of forecastCoverage(read.data, period)) {
            if (hour.sunlit) sun.add(hour.start);
            if (hour.energy_mwh != null)
                complete.set(hour.start, hour.without_outage_mwh);
        }
        return complete;
    });
    const listed = listedForecastHours(
        [...sun],
        (at) => at,
        (at) =>
            covered.some(
                (hours, index) =>
                    hours &&
                    keepForecastEdge(
                        hours.get(at),
                        plants[index]!.site.plant.display_units,
                    ),
            ),
    );
    const limits: (
        | "separateTotals"
        | "noPortfolioTotal"
        | "missingDaily"
        | "missingHourly"
        | "noHourly"
    )[] = [];

    const daily = groups.filter((group) => group.daily).length;
    let supported = 0;
    for (const { entries } of groups)
        for (const start of listed) {
            if (entries.every(({ index }) => covered[index]?.has(start)))
                supported++;
        }
    if (!daily && !supported) return ["noPortfolioTotal"] as const;
    if (mixed) limits.push("separateTotals");
    if (daily < groups.length) limits.push("missingDaily");
    if (supported < listed.length * groups.length)
        limits.push(supported ? "missingHourly" : "noHourly");
    return limits;
}

export function tomorrowSnapshot(
    sites: readonly Site[],
    reads: ReadonlyMap<number, TurnRead<Forecast>>,
    dateOf: (zone: string) => string,
    locale: string,
    stalled: boolean,
): TomorrowSnapshot {
    const periods = new Map<string, readonly [number, number]>();
    const plants: TomorrowPlant[] = [];
    let recomputing = false;
    for (const site of sites) {
        if (!isRunning(site)) continue;
        const read = reads.get(site.id);
        const data = read?.data;
        const date = data?.date ?? dateOf(site.timezone);
        const zone = data?.timezone ?? site.timezone;
        const key = date + zone;
        if (!periods.has(key)) periods.set(key, localDayBoundsMs(date, zone));
        const state = read && tomorrowReadState(read, stalled);
        if (read && isRecomputing(read, stalled)) recomputing = true;
        const total: DayTotal = data ? dayTotal(data) : { kind: "none" };
        const included = data !== undefined && total.kind !== "none";
        plants.push({
            site,
            read,
            date,
            timezone: zone,
            total,
            period: periods.get(key)!,
            kind:
                state === "waiting" || (!included && read?.fetching)
                    ? "waiting"
                    : !included && read?.error
                      ? "unreadable"
                      : total.kind,
            dayTotalMwh: total.kind === "total" ? total.energy : null,
            previous:
                included &&
                (state === "superseded" || data.freshness === "stale"),
            provisionalRecordDays: included
                ? (data.provisional_record_days ?? null)
                : null,
            measurementBasis: measurementBasisOf(site, read, included),
        });
    }
    return {
        locale,
        plants,
        bySite: new Map(plants.map((item) => [item.site.id, item])),
        waiting: plants.some((item) => item.kind === "waiting"),
        recomputing,
        stalled,
    };
}

function isRunning(site: Site): site is RunningSite {
    return (
        !!site.plant &&
        (site.status === "approved" || site.status === "suspended")
    );
}
