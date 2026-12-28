import { toPlantInput } from "./format/time";
import { routes } from "./routes";
import type { components } from "./schema";

export type Effect = components["schemas"]["OutageEffectEnum"];
type Period = components["schemas"]["PeriodInput"];

// A partial effect leaves part of the plant in service and changes the forecast itself.
export const isPartial = (effect: Effect | "" | undefined) =>
    effect === "grid_limit" ||
    effect === "stations_out" ||
    effect === "reduced_capacity";

// While it stays open, a loss that changes the forecast is checked with the plant.
export const isCheckedLoss = (effect: Effect | "" | undefined) =>
    effect === "plant_stopped" || isPartial(effect);

// The link of the zero-price email and of the Forecast page, which opens the plan form with those hours.
// It names their day, so that an old email never opens another day's hours.
export const stopHoursFragment = (periods: Period[], timezone: string) =>
    `#stop-hours-${toPlantInput(periods[0]?.starts_at, timezone).slice(0, 10)}`;

export const clockPeriods = (
    periods: Period[],
    clock: (at: string) => string,
) =>
    periods
        .map(
            ({ starts_at, ends_at }) =>
                `${clock(starts_at)}\u2013${clock(ends_at)}`,
        )
        .join(", ");

type Question = Pick<
    components["schemas"]["SiteQuestionOutput"],
    "id" | "kind"
>;

export function questionId({ kind, id }: Question) {
    return kind === "candidate" ? `candidate-${id}` : `question-${id}-${kind}`;
}

export function questionLink(tenant: number, site: number, question: Question) {
    return `${routes.plant(tenant, site, "outages")}#${questionId(question)}`;
}
