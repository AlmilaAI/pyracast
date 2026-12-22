const GROUPED = /^[1-9]\d{0,2}([.,\s])\d{3}(?:\1\d{3})*(?!\1)([.,]\d+)?$/;

function withoutGrouping(value: string): string {
    const [, separator, fraction] = GROUPED.exec(value) ?? [];
    return separator && (fraction || !separator.trim())
        ? value.replaceAll(separator, "")
        : value;
}

export function decimalValue(text: string): number | undefined {
    const value = withoutGrouping(text.trim());
    if (!value) return undefined;
    if (!/^-?(?:\d+(?:[.,]\d+)?|[.,]\d+)$/.test(value)) return Number.NaN;
    const number = Number(value.replace(",", "."));
    return Number.isFinite(number) ? number : Number.NaN;
}
