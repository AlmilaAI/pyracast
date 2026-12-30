import { invalidPrices, type PriceLimits } from "@/lib/market-rules";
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
): NumberRead<ImbalanceProblem> {
    const read = readNumber(text);
    if ("problem" in read) return read;
    if (field === "soldMwh" && read.value < 0)
        return { problem: "negativeSold" };
    return read;
}

export function readImbalanceHour(
    text: ImbalanceText,
    rules?: PriceLimits,
    balanced = false,
):
    | { values: ImbalanceNumbers }
    | { problems: Partial<Record<ImbalanceField, ImbalanceProblem>> } {
    const problems: Partial<Record<ImbalanceField, ImbalanceProblem>> = {};
    const values = {} as ImbalanceNumbers;
    for (const field of fields) {
        const read = readField(field, text[field]);
        if ("problem" in read) problems[field] = read.problem;
        else values[field] = read.value;
    }
    if (rules && !problems.dayAheadPrice && !problems.systemMarginalPrice) {
        for (const invalid of invalidPrices(values, rules, balanced))
            problems[invalid] = "priceOutOfRange";
    }
    return Object.keys(problems).length ? { problems } : { values };
}
