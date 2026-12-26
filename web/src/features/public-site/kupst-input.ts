import type { Hour, PlantKind } from "@/lib/kupst";
import {
    readNumber,
    type NumberProblem,
    type NumberRead,
} from "./number-input";

const hoursOfDay = 24;
const fields = [
    "planMwh",
    "producedMwh",
    "dayAheadPrice",
    "systemMarginalPrice",
] as const satisfies readonly (keyof Hour)[];
export type HourField = (typeof fields)[number];
export type HourText = Record<HourField, string>;

export type InputProblem =
    | NumberProblem
    | "negativePlan"
    | "negativeProduction"
    | "fourColumns"
    | "tooManyRows";
type Read = NumberRead<InputProblem>;

// Decision 14907, article 1(3): an unlicensed plant is measured by its production alone.
export const countsConsumption = (kind: PlantKind) =>
    kind === "licensed" || kind === "storage";

function readField(field: HourField, text: string, kind: PlantKind): Read {
    const read = readNumber(text);
    if ("problem" in read || read.value >= 0) return read;
    if (field === "planMwh") return { problem: "negativePlan" };
    if (field === "producedMwh" && !countsConsumption(kind))
        return { problem: "negativeProduction" };
    return read;
}

export function readHour(
    text: HourText,
    kind: PlantKind,
): { hour: Hour } | { problems: Partial<Record<HourField, InputProblem>> } {
    const problems: Partial<Record<HourField, InputProblem>> = {};
    const hour = {} as Hour;
    for (const field of fields) {
        const read = readField(field, text[field], kind);
        if ("problem" in read) problems[field] = read.problem;
        else hour[field] = read.value;
    }
    return Object.keys(problems).length ? { problems } : { hour };
}

const cellsOf = (line: string) =>
    line.includes("\t") || line.includes(";")
        ? line.split(/[\t;]/).map((cell) => cell.trim())
        : line.trim().split(/\s+/);

const headerTerm = /plan|üretim|kgüp|beklenen|net|ptf|smf|fiyat|mwh|tl|saat/i;

function isHeaderRow(line: string): boolean {
    if (/\d/.test(line)) return false;
    const cells = cellsOf(line);
    return (
        cells.length === fields.length &&
        cells.every((cell) => /\p{L}/u.test(cell)) &&
        cells.filter((cell) => headerTerm.test(cell)).length >= 2
    );
}

export function readDay(
    text: string,
    kind: PlantKind,
): { hours: Hour[] } | { problem: InputProblem; row?: number } {
    const lines = text
        .replace(/(?:\r?\n)+$/, "")
        .split(/\r?\n/)
        .filter(
            (line) =>
                line.trim() !== "" || line.includes("\t") || line.includes(";"),
        );
    const titled = lines[0] !== undefined && isHeaderRow(lines[0]);
    const rows = titled ? lines.slice(1) : lines;
    if (!rows.length) return { problem: "missing" };
    if (rows.length > hoursOfDay) return { problem: "tooManyRows" };
    const hours: Hour[] = [];
    for (const [index, row] of rows.entries()) {
        const cells = cellsOf(row);
        if (cells.length !== fields.length)
            return { problem: "fourColumns", row: index + 1 };
        const [planMwh, producedMwh, dayAheadPrice, systemMarginalPrice] =
            cells as [string, string, string, string];
        const read = readHour(
            { planMwh, producedMwh, dayAheadPrice, systemMarginalPrice },
            kind,
        );
        if ("problems" in read)
            return {
                problem: Object.values(read.problems)[0]!,
                row: index + 1,
            };
        hours.push(read.hour);
    }
    return { hours };
}

export function hourName(index: number, hours: number): string {
    if (hours !== hoursOfDay) return `${index + 1}. satır`;
    const clock = (hour: number) => `${String(hour).padStart(2, "0")}:00`;
    return `${clock(index)}–${clock((index + 1) % hoursOfDay)}`;
}
