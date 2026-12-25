export type ReportIdentity = {
    tenantId: number;
    workspaceName: string;
    regionId: number;
    name: string;
};

export function cleanLabel(name: string, fallback = "") {
    return (
        name
            .replace(/\p{White_Space}+/gu, " ")
            // Python also treats the four information separators as whitespace.
            .replace(/[\p{Cc}\p{Bidi_Control}\p{Cs}\ufffe\uffff]/gu, (ch) =>
                ch >= "\u001c" && ch <= "\u001f" ? " " : "",
            )
            .replace(/ +/g, " ")
            .trim() || fallback
    );
}

export function namedWithId(name: string, id: number, fallback: string) {
    return `${cleanLabel(name, fallback)} (#${id})`;
}

export type Binned = { id: number; plant_name: string };

export function disambiguatedLabel<T extends { id: number }>(
    rows: readonly T[],
    row: T,
    nameOf: (item: T) => string,
    fallback: string,
) {
    const name = cleanLabel(nameOf(row), fallback);
    const key = name.normalize().toLowerCase();
    const duplicate = rows.some(
        (other) =>
            other.id !== row.id &&
            cleanLabel(nameOf(other), fallback).normalize().toLowerCase() ===
                key,
    );
    return duplicate ? namedWithId(name, row.id, fallback) : name;
}

export function binLabel(
    rows: readonly Binned[],
    row: Binned,
    fallback: string,
) {
    return disambiguatedLabel(rows, row, (item) => item.plant_name, fallback);
}

export function workspaceLabel(
    rows: readonly { id: number; name: string }[],
    row: { id: number; name: string },
    fallback: string,
) {
    return disambiguatedLabel(rows, row, (item) => item.name, fallback);
}

// Keep the browser fallback and the server's Content-Disposition identical.
function slugPart(value: string, fallback: string) {
    return (
        cleanLabel(value.replaceAll("\r\n", ""))
            .normalize("NFC")
            .replace(/[ıİ]/g, "i")
            .toLowerCase()
            .normalize("NFKD")
            .replace(/\p{M}/gu, "")
            .replace(/[^a-z0-9]+/g, "-")
            .replace(/^-|-$/g, "")
            .slice(0, 24)
            .replace(/-$/, "") || fallback
    );
}

export function workspaceStem({
    tenantId,
    workspaceName,
}: Pick<ReportIdentity, "tenantId" | "workspaceName">) {
    return `pyracast-w${tenantId}-${slugPart(workspaceName, "workspace")}`;
}

export function exportStem({ regionId, name, ...workspace }: ReportIdentity) {
    return `${workspaceStem(workspace)}-p${regionId}-${slugPart(name, "plant")}`;
}
