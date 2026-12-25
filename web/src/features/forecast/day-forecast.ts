import type { Forecast } from "@/lib/api";
import type { HourEnergy } from "@/lib/exports";
import {
    groupByElapsedHour,
    localDayBoundsMs,
    sumCompleteHour,
} from "@/lib/intervals";
import {
    dayFigure,
    daylightIntervals,
    displayedForecastVersion,
    scenarioIntervals,
    shownDay,
    singleSeriesScenarioRows,
} from "./panel/model";

export type DayTotal =
    | { kind: "none" }
    | { kind: "incomplete" }
    | { kind: "total"; energy: number };

/** The figure that stands first on the Forecast page, recorded outages included. */
export function dayTotal(forecast: Forecast): DayTotal {
    const day = shownDay(forecast);
    if (day.kind !== "issued") return { kind: "none" };
    const { energy } = dayFigure(
        forecast.outage_scenario?.result ?? day.result,
    );
    return energy == null ? { kind: "incomplete" } : { kind: "total", energy };
}

/** When the forecast of a day to come was made, and whether it is being updated. */
export const comingVersion = (forecast: Forecast, retrying: boolean) =>
    displayedForecastVersion(forecast, {
        isPast: false,
        retrying,
        canToggleAsIssued: false,
    });

/** The day by the hour, recorded outages included, also for a plant forecast by the quarter-hour. */
export function forecastHours(forecast: Forecast): HourEnergy[] {
    const { result, outage_scenario: scenario } = forecast;
    if (!result) return [];
    const issued = result.intervals ?? [];
    const rows = scenario
        ? singleSeriesScenarioRows(
              scenarioIntervals(issued, scenario.result.intervals ?? []),
          )
        : issued;
    const sunlit = new Set(daylightIntervals(rows, result.daylight));
    const startOf = (row: (typeof rows)[number]) => Date.parse(row.start);
    const [dayStartMs, dayEndMs] = localDayBoundsMs(
        forecast.date,
        forecast.timezone,
    );
    return groupByElapsedHour(rows, { dayStartMs, dayEndMs, startOf }).map(
        (hour) => ({
            start: new Date(hour.startMs).toISOString(),
            end: new Date(hour.endMs).toISOString(),
            energy_mwh: sumCompleteHour(hour.rows, hour.startMs, hour.endMs, {
                startOf,
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => row.energy_mwh ?? null,
                sum: (values) => values.reduce((all, value) => all + value, 0),
            }).total,
            sunlit: hour.rows.some((row) => sunlit.has(row)),
        }),
    );
}
