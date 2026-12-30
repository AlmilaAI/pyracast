import { routes } from "./routes";
import type { components } from "./schema";

export type Effect = components["schemas"]["OutageEffectEnum"];

// A partial effect leaves part of the plant in service and changes the forecast itself.
export const isPartial = (effect: Effect | "" | undefined) =>
    effect === "grid_limit" ||
    effect === "stations_out" ||
    effect === "reduced_capacity";

// While it stays open, a loss that changes the forecast is checked with the plant.
export const isCheckedLoss = (effect: Effect | "" | undefined) =>
    effect === "plant_stopped" || isPartial(effect);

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
