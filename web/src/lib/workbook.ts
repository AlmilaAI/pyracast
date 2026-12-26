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
const TEXT_FORMAT = "@";
const HEADER_WRAP = 20;
const MIN_WIDTH = 8;
const MAX_WIDTH = 40;
// Excel rejects cell strings longer than 32,767 characters and sheet names longer than 31 characters.
const MAX_CELL_CHARS = 32_767;
const MAX_SHEET_NAME = 31;
const INVALID_SHEET_CHARS = /[\\/?*[\]:]/;
const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;
const CLOCK_TIME = /^(\d{2}):(\d{2})(?::(\d{2}))?$/;
const WALL_MOMENT = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?$/;
const UTC_OFFSET = /^[+-]\d{2}:\d{2}$/;
// Widest short month ("Sept") and room for substitute fonts on Linux/Android.
const LONGEST_DAY_CHARS = "28 Sept 2026".length;
const LONGEST_TIME_CHARS = "23:45".length;
const LONGEST_MOMENT_CHARS = "28 Sept 2026 23:45".length;
const OFFSET_CHARS = " (UTC+02:00)".length;
const LANDSCAPE_WIDTH = 78;

const numberFormat = (decimals: number) =>
    decimals === 0 ? "#,##0" : `#,##0.${"0".repeat(decimals)}`;

function assertSheetName(name: string): void {
    if (
        name.length === 0 ||
        name.length > MAX_SHEET_NAME ||
        INVALID_SHEET_CHARS.test(name) ||
        name.startsWith("'") ||
        name.endsWith("'")
    )
        throw new Error(`Invalid sheet name: ${JSON.stringify(name)}`);
}

function assertText(value: string): void {
    if (value.length > MAX_CELL_CHARS)
        throw new Error(
            `Cell text exceeds ${MAX_CELL_CHARS} characters (${value.length}).`,
        );
}

function assertOffset(offset: string | null): void {
    if (offset !== null && !UTC_OFFSET.test(offset))
        throw new Error(`Invalid UTC offset: ${offset}`);
}

function parseDay(day: string): Date {
    if (!ISO_DAY.test(day)) throw new Error(`Invalid day: ${day}`);
    const parsed = new Date(`${day}T00:00:00Z`);
    if (
        !Number.isFinite(parsed.getTime()) ||
        parsed.toISOString().slice(0, 10) !== day
    )
        throw new Error(`Invalid day: ${day}`);
    return parsed;
}

function parseTimeSerial(clock: string): number {
    const match = CLOCK_TIME.exec(clock);
    if (!match) throw new Error(`Invalid time: ${clock}`);
    const hours = Number(match[1]);
    const minutes = Number(match[2]);
    const seconds = Number(match[3] ?? "0");
    if (hours > 23 || minutes > 59 || seconds > 59)
        throw new Error(`Invalid time: ${clock}`);
    return (hours * 3600 + minutes * 60 + seconds) / 86_400;
}

function parseMoment(wall: string): Date {
    if (!WALL_MOMENT.test(wall)) throw new Error(`Invalid moment: ${wall}`);
    const normalized = wall.length === 16 ? `${wall}:00` : wall;
    const parsed = new Date(`${normalized}Z`);
    if (
        !Number.isFinite(parsed.getTime()) ||
        parsed.toISOString().slice(0, 19) !== normalized
    )
        throw new Error(`Invalid moment: ${wall}`);
    return parsed;
}

function validateCell(cell: SheetCell): void {
    if (cell === null) return;
    if (typeof cell === "string") {
        assertText(cell);
        return;
    }
    switch (cell.kind) {
        case "number":
            if (!Number.isFinite(cell.value))
                throw new Error(`Invalid number: ${cell.value}`);
            if (
                cell.decimals !== undefined &&
                (!Number.isInteger(cell.decimals) ||
                    cell.decimals < 0 ||
                    cell.decimals > 15)
            )
                throw new Error(`Invalid decimals: ${cell.decimals}`);
            return;
        case "day":
            parseDay(cell.day);
            return;
        case "time":
            parseTimeSerial(cell.clock);
            assertOffset(cell.offset);
            return;
        case "moment":
            parseMoment(cell.wall);
            assertOffset(cell.offset);
            return;
    }
}

function validateTable(
    name: string,
    columns: readonly ColumnKind[],
    header: readonly string[],
    rows: readonly (readonly SheetCell[])[],
): void {
    assertSheetName(name);
    if (header.length !== columns.length)
        throw new Error("Header and column kinds must have the same length.");
    for (const title of header) assertText(title);
    for (const row of rows) {
        if (row.length !== header.length)
            throw new Error("Every row must match the header width.");
        for (const cell of row) validateCell(cell);
    }
}

function cellAlign(kind: ColumnKind): "left" | "right" {
    return kind === "number" ? "right" : "left";
}

function written(
    cell: SheetCell,
    kind: ColumnKind,
    indent?: number,
): CellObject | null {
    if (cell === null || cell === "") return null;
    const align = cellAlign(kind);
    const placed = {
        align,
        alignVertical: "top" as const,
        ...(indent ? { indent } : {}),
    };
    if (typeof cell === "string")
        return {
            ...placed,
            value: cell,
            type: String,
            // Text stays text when the reader edits the cell, even if it begins like a formula.
            format: TEXT_FORMAT,
            wrap: true,
        };
    switch (cell.kind) {
        case "number":
            return {
                ...placed,
                value: cell.value,
                type: Number,
                format:
                    cell.decimals === undefined
                        ? undefined
                        : numberFormat(cell.decimals),
            };
        case "day":
            return {
                ...placed,
                value: parseDay(cell.day),
                type: Date,
                format: DAY_FORMAT,
            };
        case "time":
            return {
                ...placed,
                value: parseTimeSerial(cell.clock),
                type: Number,
                format: cell.offset
                    ? `${TIME_FORMAT}" (UTC${cell.offset})"`
                    : TIME_FORMAT,
            };
        case "moment":
            return {
                ...placed,
                value: parseMoment(cell.wall),
                type: Date,
                // The upload reads the offset back from this format.
                format: cell.offset
                    ? `${MOMENT_FORMAT}" (UTC${cell.offset})"`
                    : MOMENT_FORMAT,
            };
    }
}

function shownLength(cell: SheetCell): number {
    if (cell === null) return 0;
    if (typeof cell === "string")
        return Math.max(...cell.split("\n").map((line) => line.length));
    switch (cell.kind) {
        case "number":
            return cell.decimals === undefined
                ? String(cell.value).length
                : cell.value.toLocaleString("en", {
                      minimumFractionDigits: cell.decimals,
                      maximumFractionDigits: cell.decimals,
                  }).length;
        case "day":
            return LONGEST_DAY_CHARS;
        case "time":
            return LONGEST_TIME_CHARS + (cell.offset ? OFFSET_CHARS : 0);
        case "moment":
            return LONGEST_MOMENT_CHARS + (cell.offset ? OFFSET_CHARS : 0);
    }
}

function wrappedLines(text: string, width: number): number {
    const usable = Math.max(1, width - 2);
    let lines = 0;
    for (const paragraph of text.split("\n")) {
        let current = 0;
        let paragraphLines = 1;
        for (const word of paragraph.split(/\s+/)) {
            if (!word) continue;
            if (current === 0) {
                current = word.length;
            } else if (current + 1 + word.length <= usable) {
                current += 1 + word.length;
            } else {
                paragraphLines += 1;
                current = word.length;
            }
            while (current > usable) {
                paragraphLines += 1;
                current -= usable;
            }
        }
        lines += paragraphLines;
    }
    return Math.max(1, lines);
}

function columnWidth(
    title: string,
    rows: readonly (readonly SheetCell[])[],
    index: number,
): number {
    const longestWord = Math.max(
        ...title.split(/\s+/).map((word) => word.length),
    );
    const headerChars = Math.min(
        title.length,
        Math.max(HEADER_WRAP, longestWord),
    );
    const headerTarget = Math.ceil(headerChars * 1.15);
    const dataTarget = rows.reduce(
        (max, row) =>
            Math.max(max, Math.ceil(shownLength(row[index] ?? null) * 1.12)),
        0,
    );
    return Math.min(
        MAX_WIDTH,
        Math.max(MIN_WIDTH, Math.max(headerTarget, dataTarget) + 2),
    );
}

function buildSheet(
    name: string,
    columnKinds: readonly ColumnKind[],
    header: readonly string[],
    rows: readonly (readonly SheetCell[])[],
): XlsxSheet<FileContent> {
    const columnIndent = (index: number) =>
        index > 0 &&
        columnKinds[index - 1] === "number" &&
        columnKinds[index] !== "number"
            ? 1
            : undefined;
    const widths = header.map((title, index) =>
        Math.min(
            MAX_WIDTH,
            columnWidth(title, rows, index) + (columnIndent(index) ? 2 : 0),
        ),
    );
    const headerLines = Math.max(
        1,
        ...header.map((title, index) => wrappedLines(title, widths[index]!)),
    );
    const headerHeight = Math.max(24, headerLines * 16 + 8);
    const titles: CellObject[] = header.map((title, index) => {
        const indent = columnIndent(index);
        return {
            value: title,
            type: String,
            fontWeight: "bold",
            textColor: workbookColours.headerText,
            backgroundColor: workbookColours.headerFill,
            wrap: true,
            align: cellAlign(columnKinds[index]!),
            alignVertical: "center",
            ...(indent ? { indent } : {}),
            height: headerHeight,
        };
    });
    const totalWidth = widths.reduce((sum, width) => sum + width, 0);
    return {
        sheet: name,
        columns: widths.map((width) => ({ width })),
        stickyRowsCount: 1,
        ...(totalWidth > LANDSCAPE_WIDTH ? { orientation: "landscape" } : {}),
        data: [
            titles,
            ...rows.map((row) =>
                row.map((cell, index) =>
                    written(cell, columnKinds[index]!, columnIndent(index)),
                ),
            ),
        ],
    };
}

export function workbookBlob(sheet: Sheet): Promise<Blob> {
    validateTable(sheet.name, sheet.columns, sheet.header, sheet.rows);
    const sheets: XlsxSheet<FileContent>[] = [
        buildSheet(sheet.name, sheet.columns, sheet.header, sheet.rows),
    ];
    if (sheet.facts) {
        const { name, header, rows } = sheet.facts;
        if (name.toLocaleLowerCase("en") === sheet.name.toLocaleLowerCase("en"))
            throw new Error(`Duplicate sheet name: ${name}`);
        const kinds: readonly ColumnKind[] = ["text", "value"];
        validateTable(name, kinds, header, rows);
        sheets.push(buildSheet(name, kinds, header, rows));
    }
    return writeExcelFile(sheets, {
        fontFamily: "Arial",
        fontSize: 11,
        features: [conformance],
    }).toBlob();
}
