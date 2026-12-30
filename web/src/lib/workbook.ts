import writeExcelFile, {
    type CellObject,
    type FileContent,
    type Sheet as XlsxSheet,
} from "write-excel-file/universal-single-thread";
import { workbookColours } from "@/styles/tokens";
import type { ColumnKind, Sheet, SheetCell } from "./export-file";
import { conformance } from "./workbook-conformance";

const DAY_FORMAT = "dd mmm yyyy";
const TIME_FORMAT = "hh:mm";
const MOMENT_FORMAT = "dd mmm yyyy hh:mm";
const HEADER_WRAP = 20;
const MIN_WIDTH = 8;
const MAX_WIDTH = 40;
// Excel rejects cell strings over 32,767 chars, sheet names over 31 chars, and row heights over 409 pt.
const MAX_CELL_CHARS = 32_767;
const MAX_SHEET_NAME = 31;
const MAX_ROW_HEIGHT = 409;
const INVALID_SHEET_CHARS = /[\\/?*[\]:]/;
// Widest short month ("Sept") and room for substitute fonts on Linux/Android.
const LONGEST_DAY_CHARS = "28 Sept 2026".length;
const LONGEST_TIME_CHARS = "23:45".length;
const LONGEST_MOMENT_CHARS = "28 Sept 2026 23:45".length;
const OFFSET_CHARS = " (UTC+02:00)".length;
const LANDSCAPE_WIDTH = 78;

const numberFormat = (decimals: number) =>
    decimals === 0 ? "#,##0" : `#,##0.${"0".repeat(decimals)}`;

const cellAlign = (kind: ColumnKind): "left" | "right" =>
    kind === "number" ? "right" : "left";

function assertSheetName(name: string): void {
    if (
        !name ||
        name.length > MAX_SHEET_NAME ||
        INVALID_SHEET_CHARS.test(name) ||
        name.startsWith("'") ||
        name.endsWith("'")
    )
        throw new Error(`Invalid sheet name: ${JSON.stringify(name)}`);
}

function assertText(value: string): string {
    if (value.length > MAX_CELL_CHARS)
        throw new Error(
            `Cell text exceeds ${MAX_CELL_CHARS} characters (${value.length}).`,
        );
    return value;
}

function utcDate(wall: string): Date {
    const full = wall.length === 16 ? `${wall}:00` : wall;
    const parsed = new Date(`${full}Z`);
    if (
        !Number.isFinite(parsed.getTime()) ||
        parsed.toISOString().slice(0, 19) !== full
    )
        throw new Error(`Invalid date or time: ${wall}`);
    return parsed;
}

function written(
    cell: SheetCell,
    kind: ColumnKind,
    indent?: number,
): CellObject | null {
    if (cell === null || cell === "") return null;
    const base = {
        align: cellAlign(kind),
        alignVertical: "top" as const,
        ...(indent ? { indent } : {}),
    };
    if (typeof cell === "string")
        // Text stays text when edited, even if it begins like a formula.
        return {
            ...base,
            value: assertText(cell),
            type: String,
            format: "@",
            wrap: true,
        };
    if (cell.kind === "number") {
        if (!Number.isFinite(cell.value))
            throw new Error(`Invalid number: ${cell.value}`);
        return {
            ...base,
            value: cell.value,
            type: Number,
            format:
                cell.decimals === undefined
                    ? undefined
                    : numberFormat(cell.decimals),
        };
    }
    if (cell.kind === "day")
        return {
            ...base,
            value: utcDate(`${cell.day}T00:00:00`),
            type: Date,
            format: DAY_FORMAT,
        };
    if (cell.kind === "time")
        return {
            ...base,
            value: utcDate(`1970-01-01T${cell.clock}`).getTime() / 86_400_000,
            type: Number,
            format: cell.offset
                ? `${TIME_FORMAT}" (UTC${cell.offset})"`
                : TIME_FORMAT,
        };
    return {
        ...base,
        value: utcDate(cell.wall),
        type: Date,
        // The upload reads the offset back from this format.
        format: cell.offset
            ? `${MOMENT_FORMAT}" (UTC${cell.offset})"`
            : MOMENT_FORMAT,
    };
}

function maxPartLength(text: string, sep: string | RegExp): number {
    let max = 0;
    for (const part of text.split(sep))
        if (part.length > max) max = part.length;
    return max;
}

function shownLength(cell: SheetCell): number {
    if (cell === null) return 0;
    if (typeof cell === "string") return maxPartLength(cell, "\n");
    if (cell.kind === "number")
        return cell.decimals === undefined
            ? String(cell.value).length
            : cell.value.toLocaleString("en", {
                  minimumFractionDigits: cell.decimals,
                  maximumFractionDigits: cell.decimals,
              }).length;
    if (cell.kind === "day") return LONGEST_DAY_CHARS;
    const base =
        cell.kind === "time" ? LONGEST_TIME_CHARS : LONGEST_MOMENT_CHARS;
    return base + (cell.offset ? OFFSET_CHARS : 0);
}

function wrappedLines(text: string, width: number): number {
    const usable = Math.max(1, width - 2);
    let lines = 0;
    for (const paragraph of text.split("\n")) {
        let col = 0;
        let count = 1;
        for (const word of paragraph.split(/\s+/)) {
            if (!word) continue;
            if (col === 0) col = word.length;
            else if (col + 1 + word.length <= usable) col += 1 + word.length;
            else {
                count += 1;
                col = word.length;
            }
            if (col > usable) {
                const extra = Math.ceil((col - usable) / usable);
                count += extra;
                col -= extra * usable;
            }
        }
        lines += count;
    }
    return Math.max(1, lines);
}

function columnWidth(
    title: string,
    rows: readonly (readonly SheetCell[])[],
    index: number,
): number {
    const headerChars = Math.min(
        title.length,
        Math.max(HEADER_WRAP, maxPartLength(title, /\s+/)),
    );
    const dataTarget = rows.reduce(
        (max, row) =>
            Math.max(max, Math.ceil(shownLength(row[index] ?? null) * 1.12)),
        0,
    );
    const target = Math.max(Math.ceil(headerChars * 1.15), dataTarget) + 2;
    return Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, target));
}

function buildSheet(
    name: string,
    kinds: readonly ColumnKind[],
    header: readonly string[],
    rows: readonly (readonly SheetCell[])[],
    notice?: string,
): XlsxSheet<FileContent> {
    assertSheetName(name);
    for (const title of header) assertText(title);
    const indentOf = (i: number) =>
        i > 0 && kinds[i - 1] === "number" && kinds[i] !== "number"
            ? 1
            : undefined;
    const widths = header.map((title, i) =>
        Math.min(
            MAX_WIDTH,
            columnWidth(title, rows, i) + (indentOf(i) ? 2 : 0),
        ),
    );
    const headerLines = Math.max(
        1,
        ...header.map((title, i) => wrappedLines(title, widths[i]!)),
    );
    const height = Math.min(MAX_ROW_HEIGHT, Math.max(24, headerLines * 16 + 8));
    const titles: CellObject[] = header.map((value, i) => ({
        value,
        type: String,
        fontWeight: "bold",
        textColor: workbookColours.headerText,
        backgroundColor: workbookColours.headerFill,
        wrap: true,
        align: cellAlign(kinds[i]!),
        alignVertical: "center",
        ...(indentOf(i) ? { indent: 1 } : {}),
        height,
    }));
    const columnSpan = Math.min(4, widths.length);
    const noticeWidth = widths.slice(0, columnSpan).reduce((a, b) => a + b, 0);
    const leading: CellObject[][] = notice
        ? [
              [
                  {
                      type: String,
                      value: assertText(notice),
                      format: "@",
                      wrap: true,
                      columnSpan,
                      height: Math.min(
                          MAX_ROW_HEIGHT,
                          wrappedLines(notice, Math.floor(noticeWidth * 0.8)) *
                              18 +
                              10,
                      ),
                      alignVertical: "center",
                      backgroundColor: workbookColours.noticeFill,
                  },
              ],
          ]
        : [];
    const totalWidth = widths.reduce((sum, width) => sum + width, 0);
    return {
        sheet: name,
        columns: widths.map((width) => ({ width })),
        stickyRowsCount: 1,
        ...(totalWidth > LANDSCAPE_WIDTH ? { orientation: "landscape" } : {}),
        data: [
            titles,
            ...leading,
            ...rows.map((row) =>
                row.map((cell, i) => written(cell, kinds[i]!, indentOf(i))),
            ),
        ],
    };
}

export function workbookBlob(sheet: Sheet): Promise<Blob> {
    const sheets = [
        buildSheet(
            sheet.name,
            sheet.columns,
            sheet.header,
            sheet.rows,
            sheet.notice,
        ),
    ];
    if (sheet.facts) {
        const { name, header, rows } = sheet.facts;
        if (name.toLocaleLowerCase("en") === sheet.name.toLocaleLowerCase("en"))
            throw new Error(`Duplicate sheet name: ${name}`);
        sheets.push(
            buildSheet(name, ["text", "value"], header, rows, sheet.notice),
        );
    }
    return writeExcelFile(sheets, {
        fontFamily: "Arial",
        fontSize: 11,
        features: [conformance],
    }).toBlob();
}
