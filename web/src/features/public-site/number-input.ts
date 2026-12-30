export type NumberProblem = "missing" | "notANumber" | "dotUnclear";

export type NumberRead<P extends string = NumberProblem> =
    { value: number } | { problem: P };

const plain = /^[-−]?\d+(?:[.,]\d+)?$/;
const groupedByDots = /^[-−]?\d{1,3}(?:\.\d{3})+,\d+$/;
const wholeGroupedByDots = /^[-−]?\d{1,3}(?:\.\d{3}){2,}$/;
// "2.500" is two and a half to one spreadsheet and two thousand five hundred to another.
const unclearDot = /^[-−]?[1-9]\d{0,2}\.\d{3}$/;

export function readNumber(text: string): NumberRead {
    const typed = text.trim();
    if (!typed) return { problem: "missing" };
    if (unclearDot.test(typed)) return { problem: "dotUnclear" };
    const grouped = groupedByDots.test(typed) || wholeGroupedByDots.test(typed);
    if (!grouped && !plain.test(typed)) return { problem: "notANumber" };
    const digits = grouped ? typed.replaceAll(".", "") : typed;
    const value = Number(digits.replace(",", ".").replace("−", "-"));
    // Larger values lose digits, and their product can overflow to infinity.
    return Math.abs(value) <= Number.MAX_SAFE_INTEGER
        ? { value }
        : { problem: "notANumber" };
}

export const formatInputNumber = (value: number) =>
    String(value).replace(".", ",");

export const dotUnclearText =
    "Nokta binlik mi ondalık mı belli değil. Binlik ayırıcı koymadan, ondalığı virgülle yazın.";
