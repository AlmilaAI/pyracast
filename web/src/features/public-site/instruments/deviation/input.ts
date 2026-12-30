import { daysInMonth } from "@/lib/market-month";
import { isIsoDay } from "@/lib/market-rules";

export type Cell = string | number | Date | boolean | null;
export type Grid = Cell[][];
export type Energy = [string | null, string | null, string | null];
const byteLimit = 1_048_576;
export const rowLimit = 745;
export const fields = {
    en: ["Hour", "Sold", "Corrected KGÜP", "Output"],
    tr: ["Saat", "Satış", "Düzeltilmiş KGÜP", "Üretim"],
} as const;
export const netOutput = (period: string) => period.slice(0, 7) >= "2026-11";
export const expected = (period: string) =>
    period.length === 10 ? 24 : daysInMonth(period) * 24;
type Issue =
    | "size"
    | "quotes"
    | "width"
    | "header"
    | "number"
    | "mixed"
    | "negative"
    | "injection"
    | "length"
    | "timestamp"
    | "duplicate"
    | "formula"
    | "file";
export class InputError extends Error {
    constructor(
        readonly issue: Issue,
        readonly row?: number,
        readonly column?: number,
    ) {
        super(issue);
    }
}

function split(line: string, sep: string, row: number) {
    if (!line.trim() && !line.includes(sep)) return [];
    const cells: string[] = [];
    let position = 0;
    while (position <= line.length) {
        if (cells.length === 4) throw new InputError("width", row, 5);
        let value = "";
        if (line[position] === '"') {
            position++;
            for (;;) {
                const end = line.indexOf('"', position);
                if (end < 0)
                    throw new InputError("quotes", row, cells.length + 1);
                value += line.slice(position, end);
                position = end + 1;
                if (line[position] !== '"') break;
                value += '"';
                position++;
            }
            if (position < line.length && line[position] !== sep)
                throw new InputError("quotes", row, cells.length + 1);
        } else {
            let end = line.indexOf(sep, position);
            if (end === -1) end = line.length;
            value = line.slice(position, end);
            if (value.includes('"'))
                throw new InputError("quotes", row, cells.length + 1);
            position = end;
        }
        cells.push(value.trim());
        position++;
    }
    return cells;
}

export function textGrid(text: string): Grid {
    if (
        text.length > byteLimit ||
        new TextEncoder().encode(text).length > byteLimit
    )
        throw new InputError("size");
    const lines = text
        .replace(/^\uFEFF/, "")
        .replace(/\r\n?/g, "\n")
        .replace(/\n$/, "")
        .split("\n", rowLimit + 1);
    if (lines.length > rowLimit) throw new InputError("size");
    const sample =
        lines.find(
            (line) =>
                line.includes("\t") || line.includes(";") || line.includes(","),
        ) ?? "";
    const sep = sample.includes("\t") ? "\t" : sample.includes(";") ? ";" : ",";
    return lines.map((line, i) => split(line, sep, i + 1));
}

export async function fileGrid(file: File): Promise<Grid> {
    if (file.size > byteLimit) throw new InputError("size");
    if (/\.xlsx$/i.test(file.name))
        return (await import("./xlsx")).excelGrid(file);
    if (!/\.(csv|tsv|txt)$/i.test(file.name)) throw new InputError("file");
    return textGrid(
        new TextDecoder("utf-8", { fatal: true }).decode(
            await file.arrayBuffer(),
        ),
    );
}

function slot(cell: Cell | undefined, period: string, row: number) {
    const stamp =
        cell instanceof Date
            ? cell.toISOString().replace(".000Z", "")
            : String(cell).trim();
    const match =
        /^(\d{4}-\d\d-\d\d)[ T]([01]\d|2[0-3]):00(?::00)?(?:\+03:00)?$/.exec(
            stamp,
        );
    if (!match || !isIsoDay(match[1]!) || !match[1]!.startsWith(period))
        throw new InputError("timestamp", row, 1);
    return (
        (period.length === 7 ? (Number(match[1]!.slice(8)) - 1) * 24 : 0) +
        Number(match[2])
    );
}

function headerLength(first: Cell[], width: number) {
    if (
        !first.some(
            (value) =>
                typeof value === "string" && /^\p{L}/u.test(value.trim()),
        )
    )
        return 0;
    const normalize = (cell: Cell) =>
        String(cell)
            .trim()
            .replace(/\(MWh\)$/i, "")
            .trimEnd()
            .toLocaleLowerCase("tr");
    const candidates = Object.values(fields).map((labels) =>
        labels.slice(4 - width).map(normalize),
    );
    for (let i = 0; i < width; i++) {
        for (const labels of candidates)
            if (labels[i] !== normalize(first[i] ?? "")) labels.length = 0;
        if (!candidates.some((labels) => labels.length))
            throw new InputError("header", 1, i + 1);
    }
    return 1;
}

export function parseGrid(grid: Grid, period: string) {
    const count = expected(period);
    const width = grid.find((row) => row.length)?.length ?? 3;
    if (width !== 3 && width !== 4)
        throw new InputError("width", 1, Math.min(width + 1, 5));
    const header = headerLength(grid[0] ?? [], width);
    const keyed = width === 4;
    const values = new Map<number, Energy>();
    let separator: string | undefined;
    let ambiguous: string | undefined;
    for (let i = header; i < grid.length; i++) {
        const line = grid[i]!;
        const row = i + 1;
        if (line.length !== width && (keyed || line.length))
            throw new InputError(
                "width",
                row,
                Math.min(width, line.length) + 1,
            );
        const index = keyed ? slot(line[0], period, row) : i - header;
        if (values.has(index)) throw new InputError("duplicate", row, 1);
        const energy: Energy = [null, null, null];
        for (let field = 0; field < 3; field++) {
            const column = field + width - 2;
            const cell = line[column - 1];
            const raw = String(cell ?? "")
                .trim()
                .replace("−", "-");
            if (!raw) continue;
            if (!/^-?\d{1,7}(?:[.,]\d{1,6})?$/.test(raw))
                throw new InputError("number", row, column);
            const mark = raw.match(/[.,]/)?.[0];
            if (mark && typeof cell === "string") {
                if (separator && mark !== separator)
                    throw new InputError("mixed", row, column);
                separator = mark;
                if (/^-?[1-9]\d{0,2}[.,]\d{3}$/.test(raw)) ambiguous = mark;
            }
            const value = raw.replace(",", ".");
            if (value.startsWith("-") && /[1-9]/.test(value)) {
                if (field === 1) throw new InputError("negative", row, column);
                if (field === 2 && !netOutput(period))
                    throw new InputError("injection", row, column);
            }
            energy[field] = value;
        }
        values.set(index, energy);
    }
    if (!values.size || (!keyed && values.size !== count))
        throw new InputError("length");
    return { values, ambiguous };
}
