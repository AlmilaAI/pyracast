import { dayTotal, forecastHours } from "@/features/forecast/day-forecast";
import type { Forecast, Plant, Site, Tenant } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
import { plantsForecastExport, type PlantHours } from "@/lib/exports";
import { plantDay } from "@/lib/format/time";
import { disambiguatedLabel } from "@/lib/identity";
import { siteName } from "./portfolio-search";
import type { TomorrowReads } from "./tomorrow";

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
    { locale, file }: { locale: string; file: string },
) {
    const [{ timezone }] = plants;
    const byName = new Intl.Collator(locale, { numeric: true });
    return plantsForecastExport(
        { tenantId: tenant.id, workspaceName: tenant.name, timezone },
        plantDay(timezone, 1),
        plants
            .map((site) => ({
                name: disambiguatedLabel(plants, site, siteName, ""),
                displayUnits: site.plant.display_units,
                hours: hoursOf(tomorrow.get(site.id)),
            }))
            .sort((a, b) => byName.compare(a.name, b.name)),
        file,
    );
}
