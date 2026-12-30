import { daysInMonth } from "@/lib/market-month";
import { isIsoDay } from "@/lib/market-rules";

export type Cell = string | number | Date | boolean | null;
export type Grid = Cell[][];
export type Energy = [string | null, string | null, string | null];
const byteLimit = 1_048_576;
export const rowLimit = 745;
export const fields = {
    en: ["Hour", "Sale", "KGÜP", "Output"],
    tr: ["Saat", "Satış", "KGÜP", "Üretim"],
} as const;
const headerAliases: Record<"tr" | "en", readonly (readonly string[])[]> = {
    tr: [["saat"], ["satış"], ["kgüp", "düzeltilmiş kgüp"], ["üretim"]],
    en: [
        ["hour"],
        ["sale", "sold"],
        ["kgüp", "corrected kgüp", "kgup", "corrected kgup"],
        ["output"],
    ],
};
export const netOutput = (period: string) => period.slice(0, 7) >= "2026-11";
export const expected = (period: string) =>
    period.length === 10 ? 24 : daysInMonth(period) * 24;
export type Issue =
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
    | "months"
    | "unavailable"
    | "empty"
    | "formula"
    | "file";
export class InputError extends Error {
    constructor(
        readonly issue: Issue,
        readonly row?: number,
        readonly column?: number,
        readonly detail?: string,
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
        .replace(/\n+$/, "")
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

function parseTimestamp(cell: Cell | undefined, row: number) {
    if (cell instanceof Date) {
        const ms = Math.round(cell.getTime() / 1000) * 1000;
        const date = new Date(ms);
        if (
            !Number.isFinite(ms) ||
            date.getUTCMinutes() !== 0 ||
            date.getUTCSeconds() !== 0
        )
            throw new InputError("timestamp", row, 1, cell.toISOString());
        const day = date.toISOString().slice(0, 10);
        return { day, month: day.slice(0, 7), hour: date.getUTCHours() };
    }
    const raw = String(cell ?? "").trim();
    const iso =
        /^(\d{4}-\d\d-\d\d)[ T]([01]\d|2[0-3]):00(?::00)?(?:\+03:00)?$/.exec(
            raw,
        );
    if (iso) {
        const day = iso[1]!;
        if (!isIsoDay(day)) throw new InputError("timestamp", row, 1, raw);
        return { day, month: day.slice(0, 7), hour: Number(iso[2]) };
    }
    const tr =
        /^(\d{1,2})[./](\d{1,2})[./](\d{4})[ T]([01]?\d|2[0-3]):00(?::00)?$/.exec(
            raw,
        );
    if (tr) {
        const day = `${tr[3]}-${tr[2]!.padStart(2, "0")}-${tr[1]!.padStart(2, "0")}`;
        if (!isIsoDay(day)) throw new InputError("timestamp", row, 1, raw);
        return { day, month: day.slice(0, 7), hour: Number(tr[4]) };
    }
    throw new InputError("timestamp", row, 1, raw);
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
        String(cell ?? "")
            .trim()
            .replace(/\s*\(MWh\)\s*$/i, "")
            .trimEnd()
            .toLocaleLowerCase("tr");
    const candidates = Object.values(headerAliases).map((columns) =>
        columns.slice(4 - width).map((aliases) => [...aliases]),
    );
    for (let i = 0; i < width; i++) {
        const value = normalize(first[i] ?? "");
        for (const columns of candidates)
            if (!columns[i]?.includes(value)) columns.length = 0;
        if (!candidates.some((columns) => columns.length))
            throw new InputError("header", 1, i + 1);
    }
    return 1;
}

const isBlankRow = (line: Cell[]) =>
    line.every((cell) => cell === null || String(cell).trim() === "");

type IndexedRow = { row: number; line: Cell[]; index: number };

function collectKeyedRows(
    grid: Grid,
    header: number,
    period: string,
    availableMonths?: readonly string[],
) {
    const rows: IndexedRow[] = [];
    const seen = new Set<number>();
    let detected: string | undefined;
    for (let i = header; i < grid.length; i++) {
        const line = grid[i]!;
        const row = i + 1;
        if (isBlankRow(line)) continue;
        if (line.length > 4) throw new InputError("width", row, 5);
        const stamp = parseTimestamp(line[0], row);
        if (period.length === 10) {
            if (stamp.day !== period)
                throw new InputError(
                    "timestamp",
                    row,
                    1,
                    String(line[0] ?? "").trim(),
                );
        } else {
            detected ??= stamp.month;
            if (stamp.month !== detected)
                throw new InputError("months", row, 1);
        }
        const index =
            (period.length === 7 ? (Number(stamp.day.slice(8)) - 1) * 24 : 0) +
            stamp.hour;
        if (seen.has(index))
            throw new InputError(
                "duplicate",
                row,
                1,
                `${stamp.day} ${String(stamp.hour).padStart(2, "0")}:00`,
            );
        seen.add(index);
        rows.push({ row, line, index });
    }
    if (!rows.length) throw new InputError("empty");
    const targetMonth = detected ?? period.slice(0, 7);
    if (availableMonths && !availableMonths.includes(targetMonth))
        throw new InputError("unavailable", undefined, undefined, targetMonth);
    return { rows, targetMonth };
}

function collectPositionalRows(grid: Grid, header: number) {
    const rows: IndexedRow[] = [];
    for (let i = header; i < grid.length; i++) {
        const line = grid[i]!;
        const row = i + 1;
        if (line.length !== 3 && line.length !== 0)
            throw new InputError("width", row, Math.min(3, line.length) + 1);
        rows.push({ row, line, index: i - header });
    }
    return rows;
}

function parseCellNumber(
    cell: Cell | undefined,
    row: number,
    column: number,
    field: number,
    allowNegativeOutput: boolean,
    state: { separator?: string; ambiguous?: string },
) {
    const raw = String(cell ?? "")
        .trim()
        .replace("−", "-");
    if (!raw) return null;
    if (!/^-?\d{1,7}(?:[.,]\d{1,6})?$/.test(raw))
        throw new InputError("number", row, column, raw);
    const mark = raw.match(/[.,]/)?.[0];
    if (mark && typeof cell === "string") {
        if (state.separator && mark !== state.separator)
            throw new InputError("mixed", row, column);
        state.separator = mark;
        if (/^-?[1-9]\d{0,2}[.,]\d{3}$/.test(raw)) state.ambiguous = mark;
    }
    const value = raw.replace(",", ".");
    if (value.startsWith("-") && /[1-9]/.test(value)) {
        if (field === 1) throw new InputError("negative", row, column);
        if (field === 2 && !allowNegativeOutput)
            throw new InputError("injection", row, column);
    }
    return value;
}

export function parseGrid(
    grid: Grid,
    period: string,
    availableMonths?: readonly string[],
) {
    const width = Math.max(0, ...grid.map((row) => row.length));
    if (width === 0) throw new InputError("empty");
    if (width !== 3 && width !== 4)
        throw new InputError("width", 1, Math.min(width + 1, 5));
    const header = headerLength(grid[0] ?? [], width);
    const keyed = width === 4;
    const { rows, targetMonth } = keyed
        ? collectKeyedRows(grid, header, period, availableMonths)
        : {
              rows: collectPositionalRows(grid, header),
              targetMonth: period.slice(0, 7),
          };
    const values = new Map<number, Energy>();
    const state: { separator?: string; ambiguous?: string } = {};
    const allowNeg = netOutput(targetMonth);
    let readCount = 0;

    for (const { row, line, index } of rows) {
        const energy: Energy = [null, null, null];
        let anyValue = false;
        for (let field = 0; field < 3; field++) {
            const column = field + width - 2;
            const parsed = parseCellNumber(
                line[column - 1],
                row,
                column,
                field,
                allowNeg,
                state,
            );
            if (parsed !== null) {
                energy[field] = parsed;
                anyValue = true;
            }
        }
        if (anyValue) readCount++;
        values.set(index, energy);
    }

    const count = expected(period.length === 10 ? period : targetMonth);
    if (!keyed && values.size !== count)
        throw new InputError(
            "length",
            undefined,
            undefined,
            String(values.size),
        );
    if (!readCount) throw new InputError("empty");
    return {
        month: targetMonth,
        values,
        readCount,
        ambiguous: state.ambiguous,
    };
}
