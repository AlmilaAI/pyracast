import type { Download } from "@playwright/test";
import { readSheet } from "read-excel-file/node";
import { readFile } from "node:fs/promises";

type Value = string | number | null;

// Dates read as the wall clock the cell shows; an empty cell reads as null.
export async function sheetRows(bytes: Buffer): Promise<Value[][]> {
    const rows = await readSheet(bytes, { trim: false });
    return rows.map((row) =>
        row.map((value) =>
            value instanceof Date
                ? value.toISOString().slice(0, 16).replace("T", " ")
                : (value as Value),
        ),
    );
}

export async function downloadedRows(download: Download): Promise<Value[][]> {
    return sheetRows(await readFile(await download.path()));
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
