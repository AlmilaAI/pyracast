import { dayTotal, forecastHours } from "@/features/forecast/day-forecast";
import type { Forecast, Plant, Site, Tenant } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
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
                const measurementBasis =
                    (hasFigures
                        ? read?.data?.forecast_basis?.measurement_basis
                        : null) ??
                    site.plant.current_configuration?.measurement_basis ??
                    site.plant.parameters?.measurement_basis ??
                    null;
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
