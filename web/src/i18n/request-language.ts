import { isLanguage, type Language } from "./language";

// The rule of pyracast.languages.negotiated_language: both answer the cases of web/tests/support/language-negotiation.json.
export const defaultLanguage: Language = "en";
export const languageCookie = "pyracast_language";
export const languageHeader = "x-pyracast-language";
export const notFoundLocaleHeader = "x-pyracast-not-found-locale";
// Counts characters of the header as received, which Fetch gives as one character per octet.
const longestAcceptLanguage = 8192;
const ows = " \t";
const rangePattern = /^(?:[a-z]{1,8}(?:-[a-z0-9]{1,8})*|\*)$/i;
const qvaluePattern = /^(?:0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)$/;

export function languageCookieOptions(secure: boolean) {
    return {
        maxAge: 365 * 24 * 60 * 60,
        path: "/",
        httpOnly: true,
        sameSite: "lax",
        secure,
    } as const;
}

function trimOws(text: string): string {
    let start = 0;
    let end = text.length;
    while (start < end && ows.includes(text.charAt(start))) start++;
    while (end > start && ows.includes(text.charAt(end - 1))) end--;
    return text.slice(start, end);
}

function languageRange(
    item: string,
): { primary: string; weight: number } | undefined {
    const separator = item.indexOf(";");
    const tag = trimOws(separator === -1 ? item : item.slice(0, separator));
    if (!rangePattern.test(tag)) return undefined;
    const primary = tag.toLowerCase().replace(/-.*/, "");
    if (separator === -1) return { primary, weight: 1 };
    const parameter = trimOws(item.slice(separator + 1));
    const quality = parameter.slice(2);
    if (
        !["q=", "Q="].includes(parameter.slice(0, 2)) ||
        !qvaluePattern.test(quality)
    )
        return undefined;
    return { primary, weight: Number(quality) };
}

function browserLanguage(header: string): {
    language?: Language;
    rejected: Set<string>;
} {
    if (header.length > longestAcceptLanguage)
        return { rejected: new Set(["*"]) };
    let best: { language: Language; weight: number } | undefined;
    const rejected = new Set<string>();
    for (const item of header.split(",")) {
        const found = languageRange(item);
        if (!found) continue;
        const { primary, weight } = found;
        if (weight === 0) rejected.add(primary);
        else if (isLanguage(primary) && (!best || weight > best.weight))
            best = { language: primary, weight };
    }
    return { language: best?.language, rejected };
}

export function negotiatedLanguage(
    cookie: string | undefined,
    acceptLanguage: string,
    country: string | null | undefined,
): Language {
    if (isLanguage(cookie)) return cookie;
    const browser = browserLanguage(acceptLanguage);
    if (browser.language) return browser.language;
    const fallback: Language = country === "TR" ? "tr" : defaultLanguage;
    return browser.rejected.has(fallback) || browser.rejected.has("*")
        ? defaultLanguage
        : fallback;
}
