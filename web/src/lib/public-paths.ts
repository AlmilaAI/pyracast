import type { Language } from "@/i18n/language";

export const legacyTurkishContactPath = "/tr/contact/";

export const publicPages = [
    "home",
    "privacy",
    "terms",
    "data-processing",
    "contact",
    "data-sources",
] as const;

export type TranslatedPublicPage = (typeof publicPages)[number];

export function publicPagePath(
    language: Language,
    page: TranslatedPublicPage,
): string {
    if (language === "tr" && page === "contact") return "/tr/iletisim/";
    if (language === "tr" && page === "data-sources")
        return "/tr/veri-kaynaklari/";
    const prefix = language === "tr" ? "/tr" : "";
    return `${prefix}${page === "home" ? "" : `/${page}`}/`;
}
