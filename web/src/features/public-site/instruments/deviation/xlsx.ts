import { readSheet } from "read-excel-file/browser";
import { InputError, rowLimit, type Grid } from "./input";

export async function excelGrid(file: File): Promise<Grid> {
    const bytes = await file.arrayBuffer();
    const { unzipSync, strFromU8 } = await import("fflate");
    let size = 0;
    let entries = 0;
    const parts = unzipSync(new Uint8Array(bytes), {
        filter(part) {
            size += part.originalSize;
            if (++entries > 128 || size > 8_388_608)
                throw new InputError("size");
            return /^xl\/worksheets\/[^/]+\.xml$/.test(part.name);
        },
    });
    const sheets = Object.values(parts);
    if (sheets.length !== 1) throw new InputError("file");
    const xml = new DOMParser().parseFromString(
        strFromU8(sheets[0]!),
        "application/xml",
    );
    const nodes = (name: string) =>
        Array.from(xml.getElementsByTagNameNS("*", name));
    const cells = nodes("c");
    const rows = nodes("row");
    if (nodes("parsererror").length || nodes("mergeCell").length)
        throw new InputError("file");
    if (rows.length > rowLimit || cells.length > rowLimit * 4)
        throw new InputError("size");
    let height = 0;
    let width = 0;
    for (const row of rows) {
        const index = Number(row.getAttribute("r"));
        if (!Number.isInteger(index) || index <= height || index > rowLimit)
            throw new InputError("size");
        height = index;
    }
    const seen = new Set<string>();
    for (const cell of cells) {
        const ref = /^([A-D])([1-9]\d{0,2})$/.exec(
            cell.getAttribute("r") ?? "",
        );
        if (!ref || Number(ref[2]) > height) throw new InputError("size");
        if (
            ref[2] !== cell.parentElement?.getAttribute("r") ||
            seen.has(ref[0])
        )
            throw new InputError("file");
        seen.add(ref[0]);
        const column = ref[1]!.charCodeAt(0) - 64;
        if (cell.getElementsByTagNameNS("*", "f").length)
            throw new InputError("formula", Number(ref[2]), column);
        if (cell.getAttribute("t") === "e")
            throw new InputError("number", Number(ref[2]), column);
        width = Math.max(width, column);
    }
    const range = nodes("dimension")[0]?.getAttribute("ref")?.split(":").at(-1);
    if (
        range &&
        (!/^[A-D]\d{1,3}$/.test(range) || Number(range.slice(1)) > rowLimit)
    )
        throw new InputError("size");
    const data = await readSheet(bytes);
    // Worksheet readers trim trailing empty cells. The declared row positions still count.
    return Array.from({ length: height }, (_, i) =>
        Array.from({ length: width }, (_, j) => data[i]?.[j] ?? null),
    );
}
