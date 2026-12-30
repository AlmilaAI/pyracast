import { useForecastsInTurn } from "@/features/forecast/forecasts-in-turn";
import type { Site } from "@/lib/api";
import { tomorrowSnapshot, type TomorrowSnapshot } from "./tomorrow-state";
import { plantDay } from "@/lib/format/time";

/** Tomorrow's forecast of each approved plant, by site; a plant that needs attention has its own line instead. */
export function useTomorrow(
    tenant: number,
    sites: readonly Site[],
    listedAt: number,
    locale: string,
    stalled: boolean,
): TomorrowSnapshot {
    const now = new Date();
    const dates = new Map<string, string>();
    function dateOf(zone: string) {
        if (!dates.has(zone)) dates.set(zone, plantDay(zone, 1, now));
        return dates.get(zone)!;
    }
    const forecast = sites.flatMap(
        ({ id, status, attention, plant, timezone }) =>
            status === "approved" && !attention && plant
                ? [
                      {
                          scope: {
                              tenant_id: tenant,
                              region_id: id,
                              plant_id: plant.id,
                          },
                          date: dateOf(timezone),
                          forecastInterval: plant.forecast_interval_minutes,
                      },
                  ]
                : [],
    );
    const reads = useForecastsInTurn(forecast, listedAt);
    return tomorrowSnapshot(
        sites,
        new Map(
            forecast.map(({ scope }, index) => [
                scope.region_id,
                reads[index]!,
            ]),
        ),
        dateOf,
        locale,
        stalled,
    );
}
