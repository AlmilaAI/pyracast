const ones = ["ı", "i", "si", "ü", "ü", "i", "sı", "si", "i", "u"];
const tens = ["ü", "u", "si", "u", "ı", "si", "ı", "i", "i", "ı"];

/** A number below 1,000 as a part of a whole: 48'i, 49'u. */
export function partOf(count: number): string {
    const ending =
        count % 10 > 0 || count === 0
            ? ones[count % 10]
            : tens[(count / 10) % 10];
    return `${count}'${ending}`;
}

/** The same, for where something holds: 48'inde, 49'unda. */
export function inPartOf(count: number): string {
    const part = partOf(count);
    return `${part}nd${/[iü]$/.test(part) ? "e" : "a"}`;
}
