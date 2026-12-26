import writeExcelFile, {
    type CellObject,
} from "write-excel-file/universal-single-thread";
import { brand } from "@/styles/tokens";
import type { Sheet, SheetCell } from "./export-file";
import { conformance } from "./workbook-conformance";

const DAY_FORMAT = "yyyy-mm-dd";
const MOMENT_FORMAT = "yyyy-mm-dd hh:mm";
const TEXT_FORMAT = "@";
const HEADER_WRAP = 18;
const WIDEST = 50;

const numberFormat = (decimals: number) =>
    decimals === 0 ? "#,##0" : `#,##0.${"0".repeat(decimals)}`;

const wallDate = (wall: string) => new Date(`${wall}Z`);

function written(cell: SheetCell): CellObject | null {
    if (cell === null || cell === "") return null;
    if (typeof cell === "string")
        return {
            value: cell,
            type: String,
            // Text stays text when the reader edits the cell, even if it begins like a formula.
            format: TEXT_FORMAT,
            wrap: true,
            alignVertical: "top",
        };
    const placed = { alignVertical: "top" } as const;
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
                value: wallDate(`${cell.day}T00:00:00`),
                type: Date,
                format: DAY_FORMAT,
            };
        case "moment":
            return {
                ...placed,
                value: wallDate(cell.wall),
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
            return DAY_FORMAT.length;
        case "moment":
            return MOMENT_FORMAT.length + (cell.offset ? 12 : 0);
    }
}

export function workbookBlob({ header, rows }: Sheet): Promise<Blob> {
    const columns = header.map((title, index) => ({
        width:
            2 +
            rows.reduce(
                (width, row) =>
                    Math.min(
                        Math.max(width, shownLength(row[index] ?? null)),
                        WIDEST,
                    ),
                Math.min(title.length, HEADER_WRAP),
            ),
    }));
    const titles = header.map((title) => ({
        value: title,
        type: String,
        fontWeight: "bold" as const,
        textColor: brand.cream,
        backgroundColor: brand.forest,
        wrap: true,
        alignVertical: "center" as const,
    }));
    return writeExcelFile(
        [titles, ...rows.map((row) => row.map(written))],
        { sheet: "Pyracast", columns, stickyRowsCount: 1 },
        { fontFamily: "Arial", fontSize: 11, features: [conformance] },
    ).toBlob();
}
