import type { Language } from "@/i18n/language";

export const legacyTurkishContactPath = "/tr/contact/";

export const publicPages = [
    "home",
    "privacy",
    "terms",
    "data-processing",
    "contact",
] as const;

export type TranslatedPublicPage = (typeof publicPages)[number];

export function publicPagePath(
    language: Language,
    page: TranslatedPublicPage,
): string {
    if (language === "tr" && page === "contact") return "/tr/iletisim/";
    const prefix = language === "tr" ? "/tr" : "";
    return `${prefix}${page === "home" ? "" : `/${page}`}/`;
}
