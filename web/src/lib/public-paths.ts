import type { Language } from "@/i18n/language";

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
    const prefix = language === "tr" ? "/tr" : "";
    return `${prefix}${page === "home" ? "" : `/${page}`}/`;
}
