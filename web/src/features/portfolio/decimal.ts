const GROUPED_BY_DOTS = /^[1-9]\d{0,2}(?:\.\d{3})+,\d+$/;
const GROUPED_BY_COMMAS = /^[1-9]\d{0,2}(?:,\d{3})+\.\d+$/;
const GROUPED_BY_SPACES = /^[1-9]\d{0,2}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?$/;

function withoutGrouping(value: string): string {
    if (GROUPED_BY_DOTS.test(value)) return value.replaceAll(".", "");
    if (GROUPED_BY_COMMAS.test(value)) return value.replaceAll(",", "");
    if (GROUPED_BY_SPACES.test(value)) return value.replaceAll(/\s/g, "");
    return value;
}

export function decimalValue(text: string): number | undefined {
    const value = withoutGrouping(text.trim());
    if (!value) return undefined;
    if (!/^-?(?:\d+(?:[.,]\d+)?|[.,]\d+)$/.test(value)) return Number.NaN;
    const number = Number(value.replace(",", "."));
    return Number.isFinite(number) ? number : Number.NaN;
}
