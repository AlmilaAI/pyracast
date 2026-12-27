import { useForecastsInTurn } from "@/features/forecast/forecasts-in-turn";
import type { Forecast, Site } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
import { plantDay } from "@/lib/format/time";

export type TomorrowReads = ReadonlyMap<Site["id"], TurnRead<Forecast>>;

/** Tomorrow's forecast of each approved plant, by site; a plant that needs attention has its own line instead. */
export function useTomorrow(
    tenant: number,
    sites: readonly Site[],
    listedAt: number,
): TomorrowReads {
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
                          date: plantDay(timezone, 1),
                          forecastInterval: plant.forecast_interval_minutes,
                      },
                  ]
                : [],
    );
    const reads = useForecastsInTurn(forecast, listedAt);
    return new Map(
        forecast.map(({ scope }, index) => [scope.region_id, reads[index]!]),
    );
}
