import type { components } from "./schema";

export type Effect = components["schemas"]["OutageEffectEnum"];

// A partial effect covers whole plant days and changes the forecast itself; a stop or an unknown effect keeps times.
export const isPartial = (effect: Effect | "" | undefined) =>
    effect === "stations_out" || effect === "reduced_capacity";

// While it stays open, a loss that changes the forecast is checked with the plant.
export const isCheckedLoss = (effect: Effect | "" | undefined) =>
    effect === "plant_stopped" || isPartial(effect);

// The link of the zero-price email and of the Forecast page, which opens the plan form with those hours.
export const STOP_HOURS_FRAGMENT = "#stop-hours";
