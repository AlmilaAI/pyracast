import type { Download } from "@playwright/test";
import { readSheet } from "read-excel-file/node";
import { readFile } from "node:fs/promises";

type Value = string | number | null;

const DAY_HEADERS = new Set(["Date", "Tarih", "Value", "Değer"]);

function formatDate(value: Date, header: unknown): string {
    if (value.getUTCFullYear() < 1900) return value.toISOString().slice(11, 16);
    if (
        DAY_HEADERS.has(String(header)) &&
        value.getUTCHours() === 0 &&
        value.getUTCMinutes() === 0 &&
        value.getUTCSeconds() === 0
    )
        return value.toISOString().slice(0, 10);
    return value.toISOString().slice(0, 16).replace("T", " ");
}

// Dates read as the wall clock the cell shows; an empty cell reads as null.
export async function sheetRows(
    bytes: Buffer,
    sheet?: number | string,
): Promise<Value[][]> {
    const rows =
        sheet === undefined
            ? await readSheet(bytes, { trim: false })
            : await readSheet(bytes, sheet, { trim: false });
    const headers = rows[0] ?? [];
    return rows.map((row, rowIndex) =>
        row.map((value, colIndex) =>
            rowIndex > 0 && value instanceof Date
                ? formatDate(value, headers[colIndex])
                : (value as Value),
        ),
    );
}

export async function downloadedRows(
    download: Download,
    sheet?: number | string,
): Promise<Value[][]> {
    return sheetRows(await readFile(await download.path()), sheet);
}

export async function downloadedRecords(
    download: Download,
): Promise<Record<string, Value>[]> {
    const [header = [], ...rows] = await downloadedRows(download);
    return rows.map((row) =>
        Object.fromEntries(
            header.map((title, index) => [String(title), row[index] ?? null]),
        ),
    );
}

export async function downloadedPairs(
    download: Download,
    sheet?: number | string,
): Promise<Record<string, Value>> {
    const [, ...rows] = await downloadedRows(download, sheet);
    return Object.fromEntries(
        rows.map(([label, value]) => [String(label), value ?? null]),
    );
}
