import { dayTotal, forecastHours } from "@/features/forecast/day-forecast";
import type { Forecast, Plant, Site, Tenant } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
import type { ExportBasis } from "@/lib/export-file";
import {
    plantsForecastExport,
    type PlantHours,
} from "@/lib/plants-forecast-export";
import { disambiguatedLabel } from "@/lib/identity";
import { siteName } from "./portfolio-search";
import type { TomorrowReads } from "./tomorrow";
import { hasPreviousForecast } from "./tomorrow-state";

export type RunningSite = Site & { plant: Plant };

function hoursOf(read: TurnRead<Forecast> | undefined): PlantHours["hours"] {
    if (!read) return "no_forecast";
    if (!read.data) return "unreadable_forecast";
    return dayTotal(read.data).kind === "none"
        ? "no_forecast"
        : forecastHours(read.data);
}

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

/** Tomorrow's hours of all plants in the order of their names, which no plant in trouble changes. */
export function tomorrowSheet(
    tenant: Pick<Tenant, "id" | "name">,
    plants: readonly [RunningSite, ...RunningSite[]],
    tomorrow: TomorrowReads,
    {
        date,
        locale,
        file,
        provisional,
        previous,
        stalled,
    }: {
        date: string;
        locale: string;
        file: string;
        provisional: string;
        previous: string;
        stalled: boolean;
    },
) {
    const [{ timezone }] = plants;
    const byName = new Intl.Collator(locale, { numeric: true });
    return plantsForecastExport(
        { tenantId: tenant.id, workspaceName: tenant.name, timezone },
        date,
        plants
            .map((site) => ({
                site,
                name: disambiguatedLabel(plants, site, siteName, ""),
            }))
            .sort((a, b) => byName.compare(a.name, b.name))
            .map(({ site, name }) => {
                const read = tomorrow.get(site.id);
                const total = read?.data ? dayTotal(read.data) : null;
                const hours = hoursOf(read);
                const hasFigures = typeof hours !== "string";
                const isProvisional =
                    hasFigures && read?.data?.provisional_record_days != null;
                const isPrevious = hasPreviousForecast(read, stalled);
                const measurementBasis = measurementBasisOf(
                    site,
                    read,
                    hasFigures,
                );
                return {
                    name: [
                        name,
                        ...(isProvisional ? [provisional] : []),
                        ...(isPrevious ? [previous] : []),
                    ].join(" · "),
                    displayUnits: site.plant.display_units,
                    measurementBasis,
                    hours,
                    dayTotalMwh: total?.kind === "total" ? total.energy : null,
                    provisional: isProvisional,
                    previous: isPrevious,
                };
            }),
        file,
    );
}
