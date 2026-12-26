import type { ImbalanceRules } from "@/lib/imbalance";
import {
    readNumber,
    type NumberProblem,
    type NumberRead,
} from "./number-input";

const fields = [
    "soldMwh",
    "producedMwh",
    "dayAheadPrice",
    "systemMarginalPrice",
] as const;

export type ImbalanceField = (typeof fields)[number];
export type ImbalanceText = Record<ImbalanceField, string>;
export type ImbalanceProblem =
    NumberProblem | "negativeSold" | "priceOutOfRange";

type ImbalanceNumbers = Record<ImbalanceField, number>;

function readField(
    field: ImbalanceField,
    text: string,
    bounds?: { min: number; max: number },
): NumberRead<ImbalanceProblem> {
    const read = readNumber(text);
    if ("problem" in read) return read;
    if (field === "soldMwh" && read.value < 0)
        return { problem: "negativeSold" };
    if (
        (field === "dayAheadPrice" || field === "systemMarginalPrice") &&
        bounds &&
        (read.value < bounds.min || read.value > bounds.max)
    )
        return { problem: "priceOutOfRange" };
    return read;
}

export function readImbalanceHour(
    text: ImbalanceText,
    rules?: Pick<ImbalanceRules, "priceFloor" | "priceCeiling">,
):
    | { values: ImbalanceNumbers }
    | { problems: Partial<Record<ImbalanceField, ImbalanceProblem>> } {
    const bounds = rules
        ? { min: rules.priceFloor.value, max: rules.priceCeiling.value }
        : undefined;
    const problems: Partial<Record<ImbalanceField, ImbalanceProblem>> = {};
    const values = {} as ImbalanceNumbers;
    for (const field of fields) {
        const read = readField(field, text[field], bounds);
        if ("problem" in read) problems[field] = read.problem;
        else values[field] = read.value;
    }
    return Object.keys(problems).length ? { problems } : { values };
}
