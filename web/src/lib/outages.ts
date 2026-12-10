import type { components } from "./schema";

export type Effect = components["schemas"]["OutageEffectEnum"];

// A partial effect covers whole plant days and changes the forecast itself; a stop or an unknown effect keeps times.
export const isPartial = (effect: Effect | "" | undefined) =>
    effect === "stations_out" || effect === "reduced_capacity";
