import { useForecastsInTurn } from "@/features/forecast/forecasts-in-turn";
import type { Forecast, Site } from "@/lib/api";
import type { TurnRead } from "@/lib/api/reads-in-turn";
import { defaultForecastDay } from "@/lib/format/time";

export type PortfolioRead = TurnRead<Forecast> & { today: boolean };
export type TomorrowReads = ReadonlyMap<Site["id"], PortfolioRead>;

export function useTomorrow(
    tenant: number,
    sites: readonly Site[],
    listedAt: number,
    at: Date,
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
                          ...defaultForecastDay(timezone, at),
                          forecastInterval: plant.forecast_interval_minutes,
                      },
                  ]
                : [],
    );
    const reads = useForecastsInTurn(forecast, listedAt);
    return new Map(
        forecast.map(({ scope, today }, index) => [
            scope.region_id,
            { ...reads[index]!, today },
        ]),
    );
}
