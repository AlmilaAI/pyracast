export function decimalValue(text: string): number | undefined {
    const value = text.trim();
    if (!value) return undefined;
    if (!/^-?(?:\d+(?:[.,]\d+)?|[.,]\d+)$/.test(value)) return Number.NaN;
    const number = Number(value.replace(",", "."));
    return Number.isFinite(number) ? number : Number.NaN;
}
