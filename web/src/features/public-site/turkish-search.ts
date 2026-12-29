const TURKISH_ASCII_MAP: Record<string, string> = {
    ç: "c",
    ğ: "g",
    ı: "i",
    ö: "o",
    ş: "s",
    ü: "u",
};

export function normalizeTurkishSearch(text: string): string {
    return text
        .normalize("NFC")
        .toLocaleLowerCase("tr-TR")
        .replaceAll(/[çğıöşü]/g, (char) => TURKISH_ASCII_MAP[char] ?? char)
        .normalize("NFD")
        .replaceAll(/\p{M}/gu, "")
        .replaceAll(/\s+/g, " ")
        .trim();
}
